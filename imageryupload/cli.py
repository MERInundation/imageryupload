"""Command-line interface for imageryupload."""

from __future__ import annotations

import argparse
import collections
import datetime as dt
import getpass
import pathlib as pl
import re
import sys
from collections.abc import Sequence
from typing import Any, Literal

from .config import Config, default_config_path, load_config, save_config
from .destinations import Destination, LocalDestination, SFTPDestination
from .discovery import Mission, find_flights, group_flights
from .errors import (
    AlreadyCataloguedError,
    ConfigError,
    ImageryUploadError,
    MetadataError,
    MissionExistsError,
    UploadError,
    VerificationError,
)
from .metadata import (
    FIELD_LABELS,
    PURPOSES,
    REQUIRED_FIELDS,
    UPLOAD_SECTION,
    build_mission_metadata,
    dump_metadata,
    load_metadata_template,
)
from .upload import VERIFY_MODES, format_size, upload_mission

# Command-line options that set mission.yaml fields.
FIELD_OPTIONS = ("mission_name", "site", "project", "purpose", "operator", "recipe")
# Mission IDs are folder names, made of the characters discovery.safe_name keeps.
MISSION_ID_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]*")


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except (ImageryUploadError, NotADirectoryError, ValueError) as error:
        print(f"Error: {error}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("\nStopped. Run the same command again to resume.", file=sys.stderr)
        return 130


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="imageryupload",
        description="Package drone imagery missions and upload them to the cluster.",
    )
    parser.add_argument(
        "--config", type=pl.Path, help=f"Settings file (default: {default_config_path()})"
    )
    commands = parser.add_subparsers(dest="command", required=True)

    scan = commands.add_parser("scan", help="Show the missions found in a folder")
    scan.add_argument("source", type=pl.Path, help="Folder, SD card or flight folder")
    _add_grouping_options(scan)
    scan.set_defaults(func=_scan)

    upload = commands.add_parser("upload", help="Package and upload missions")
    upload.add_argument("source", type=pl.Path, help="Folder, SD card or flight folder")
    _add_grouping_options(upload)
    upload.add_argument(
        "--mission",
        action="append",
        metavar="NAME_OR_ID",
        help="Upload only this mission (by mission name or ID); repeat for several",
    )
    fields = upload.add_argument_group("mission details (asked for if not given)")
    fields.add_argument("--mission-name", help="Descriptive name (default: DJI mission name)")
    fields.add_argument("--site", help="Monitoring site, e.g. 'Lake X'")
    fields.add_argument("--project", help="Project, e.g. 'Wetland monitoring 2026'")
    fields.add_argument("--purpose", choices=PURPOSES)
    fields.add_argument("--operator", help="Drone pilot (default: from settings)")
    fields.add_argument("--recipe", help="Processing recipe, overriding the sensor default")
    fields.add_argument(
        "--add-to-mission",
        metavar="MISSION_ID",
        help="Add these flights to a mission that was uploaded earlier",
    )
    fields.add_argument(
        "--metadata",
        type=pl.Path,
        metavar="YAML_FILE",
        help="YAML file of field values, e.g. a team template; options override it",
    )
    fields.add_argument(
        "--timezone",
        metavar="ZONE",
        help="Time zone of the flights, e.g. Australia/Brisbane (default: found from "
        "the GPS position in the images)",
    )
    upload.add_argument(
        "--verify",
        choices=VERIFY_MODES,
        default="size",
        help="How to check uploaded files (default: size; checksums are "
        "always included in the manifest for the cluster to check)",
    )
    upload.add_argument(
        "--dry-run",
        action="store_true",
        help="Show what would be uploaded, and the mission.yaml, without uploading",
    )
    upload.add_argument(
        "--no-input", action="store_true", help="Never prompt; fail if details are missing"
    )
    upload.add_argument("--no-progress", action="store_true", help="Hide progress bars")
    upload.add_argument(
        "--skip-catalogue-check",
        action="store_true",
        help="Upload even if the flights are already in the cluster catalogue",
    )
    target = upload.add_mutually_exclusive_group()
    target.add_argument("--remote-root", help="Override the cluster folder from settings")
    target.add_argument(
        "--to-folder",
        type=pl.Path,
        help="Upload to a local or mapped-drive folder instead of the cluster",
    )
    upload.set_defaults(func=_upload)

    config = commands.add_parser(
        "config", help="Show settings, or change them with the options below"
    )
    config.add_argument("--host", help="Cluster login host name")
    config.add_argument("--port", type=int, help="SSH port (default 22)")
    config.add_argument("--username", help="Cluster user name")
    config.add_argument("--remote-root", help="Incoming folder on the cluster")
    config.add_argument("--key-filename", help="SSH private key file, if not in ~/.ssh")
    config.add_argument("--operator", help="Default drone operator name")
    config.add_argument(
        "--catalogue-command",
        help="Command run on the cluster to check for earlier uploads "
        "(see docs/catalogue-check.md); use '' to turn the check off",
    )
    config.set_defaults(func=_config)

    check = commands.add_parser(
        "check", help="Check that you can log in to the cluster and the upload folder exists"
    )
    check.add_argument("--remote-root", help="Check this cluster folder instead of the setting")
    check.add_argument(
        "--no-input", action="store_true", help="Never ask for a password; fail instead"
    )
    check.set_defaults(func=_check, to_folder=None)

    gui = commands.add_parser(
        "gui", help="Open the graphical interface in your web browser"
    )
    gui.add_argument("source", nargs="?", type=pl.Path, help="Folder to scan on opening")
    gui.set_defaults(func=_gui)
    return parser


def _add_grouping_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--max-gap-hours",
        type=float,
        default=12,
        help="Flights with the same name further apart than this become separate "
        "missions (default: 12)",
    )


# --- scan -----------------------------------------------------------------------


def _scan(args: argparse.Namespace) -> int:
    missions, unnamed = _discover(args)
    _print_missions(args.source, missions, unnamed)
    return 0


def _discover(args: argparse.Namespace) -> tuple[list[Mission], list]:
    flights = find_flights(args.source)
    return group_flights(flights, max_gap=dt.timedelta(hours=args.max_gap_hours))


def _print_missions(source: pl.Path, missions: list[Mission], unnamed: list) -> None:
    if missions:
        print(f"Found {len(missions)} mission(s) in {source}:")
        for mission in missions:
            print(
                f"\n  {mission.mission_id}: {len(mission.flights)} flight(s), "
                f"{mission.file_count} files, {format_size(mission.size)}"
            )
            for flight in mission.flights:
                print(
                    f"    {flight.folder_name}  {flight.start_time:%Y-%m-%d %H:%M}  "
                    f"{len(flight.files)} files  {format_size(flight.size)}"
                )
    else:
        print(f"No named missions found in {source}.")
    if unnamed:
        print(
            f"\nSkipped {len(unnamed)} flight folder(s) with no mission name. Add a name "
            "to the end of the folder name (e.g. DJI_202611201030_001_LakeX) to include them:"
        )
        for flight in unnamed:
            print(f"    {flight.path}")


# --- upload ---------------------------------------------------------------------


def _upload(args: argparse.Namespace) -> int:
    config = load_config(args.config)
    missions, unnamed = _discover(args)
    missions = _select_missions(missions, args.mission)
    _print_missions(args.source, missions, unnamed)
    if not missions:
        return 1
    if args.add_to_mission is not None:
        if len(missions) > 1:
            raise MetadataError(
                "--add-to-mission can only be used with one mission; choose it with --mission."
            )
        # The ID becomes a folder name at the destination, so it must not contain
        # path separators or "..".
        if not MISSION_ID_PATTERN.fullmatch(args.add_to_mission):
            raise MetadataError(
                f"--add-to-mission {args.add_to_mission!r} is not a valid mission ID; "
                "use the ID shown by 'imageryupload scan', e.g. 2026-11-20_LakeX."
            )

    base_fields: dict[str, Any] = {}
    if config.operator:
        base_fields["operator"] = config.operator
    if args.metadata:
        template = load_metadata_template(args.metadata)
        base_fields.update({k: v for k, v in template.items() if v is not None})
    for name in FIELD_OPTIONS:
        if (value := getattr(args, name)) is not None:
            base_fields[name] = value
    if args.add_to_mission is not None:
        base_fields["add_to_mission"] = args.add_to_mission

    interactive = sys.stdin.isatty() and not args.no_input
    prepared: list[tuple[Mission, dict[str, Any]]] = []
    for mission in missions:
        fields = _complete_fields(mission, base_fields, interactive)
        mission_id = mission.mission_id
        if args.add_to_mission is not None:
            # Based on the flights rather than the clock, so running the same
            # command again resumes the same upload instead of starting a new one.
            mission_id = f"{args.add_to_mission}_add_{mission.start_time:%Y%m%d%H%M}"
        metadata = build_mission_metadata(
            mission, fields, mission_id=mission_id, timezone=args.timezone
        )
        if metadata[UPLOAD_SECTION]["timezone"] is None:
            print(
                f"Warning: no GPS position was found in the images of {mission_id}, so "
                "its flight times are recorded without a time zone. Use --timezone "
                "(e.g. --timezone Australia/Sydney) to set it.",
                file=sys.stderr,
            )
        prepared.append((mission, metadata))

    if args.dry_run:
        for mission, metadata in prepared:
            print(f"\n--- mission.yaml for {metadata['upload']['mission_id']} ---")
            print(dump_metadata(metadata), end="")
        print(
            "\nDry run: nothing was uploaded. mission_uid and the flight fingerprints "
            "are filled in during the upload, once the files have been checksummed."
        )
        return 0

    import paramiko

    not_uploaded: list[str] = []
    queue = collections.deque(prepared)
    with _open_destination(args, config) as destination:
        while queue:
            mission, metadata = queue.popleft()
            mission_id = metadata[UPLOAD_SECTION]["mission_id"]
            print()
            try:
                upload_mission(
                    mission,
                    metadata,
                    destination,
                    verify=args.verify,
                    show_progress=not args.no_progress,
                    check_catalogue=not args.skip_catalogue_check,
                )
            except AlreadyCataloguedError as error:
                if not error.new_folders:
                    print(f"{error}\nSkipping {mission_id}.")
                    continue
                print(error)
                addition = _addition_for_new_flights(mission, metadata, error, interactive)
                if addition == "declined":
                    print(f"Skipping {mission_id}.")
                elif addition is None:
                    not_uploaded.append(mission_id)
                else:
                    queue.appendleft(addition)
            except MissionExistsError as error:
                # Re-running after an interruption must get past missions that
                # finished last time, so these are skipped rather than fatal.
                if error.same_files:
                    print(f"{error} Skipping it.")
                else:
                    print(f"Error: {error}", file=sys.stderr)
                    not_uploaded.append(mission_id)
            except VerificationError as error:
                print(f"Error: {error}", file=sys.stderr)
                not_uploaded.append(mission_id)
            except (OSError, EOFError, paramiko.SSHException) as error:
                # The connection or destination is unusable, so stop here.
                raise UploadError(
                    f"The upload of {mission_id} stopped: {error or type(error).__name__}. "
                    "Run the same command again to resume."
                ) from None
    if not_uploaded:
        print(
            f"\n{len(not_uploaded)} mission(s) were not uploaded: {', '.join(not_uploaded)}",
            file=sys.stderr,
        )
        return 1
    return 0


def _addition_for_new_flights(
    mission: Mission,
    metadata: dict[str, Any],
    error: AlreadyCataloguedError,
    interactive: bool,
) -> tuple[Mission, dict[str, Any]] | Literal["declined"] | None:
    """Offer to upload only a mission's new flights, as an addition to the
    catalogued mission holding the rest.

    Returns the addition to upload, ``"declined"`` if the user said no, or None
    if the addition cannot be offered (the reason has been printed).
    """
    new = ", ".join(error.new_folders)
    codes = sorted({code for code, _ in error.known.values()})
    if len(codes) > 1 or not MISSION_ID_PATTERN.fullmatch(codes[0]):
        print(
            f"Error: the known flights belong to more than one mission ({', '.join(codes)}). "
            f"Move the new flights ({new}) to their own folder and upload them with "
            "--add-to-mission.",
            file=sys.stderr,
        )
        return None
    code = codes[0]
    if not interactive:
        print(
            f"Error: to upload only the new flights ({new}) as an addition to {code}, "
            "run the same command without --no-input, or move them to their own folder "
            f"and upload them with --add-to-mission {code}.",
            file=sys.stderr,
        )
        return None

    answer = input(f"Upload only the new flights ({new}) as an addition to {code}? [y/N]: ")
    if answer.strip().lower() not in ("y", "yes"):
        return "declined"
    addition = Mission(
        mission.name, [f for f in mission.flights if f.folder_name in error.new_folders]
    )
    addition_id = f"{code}_add_{addition.start_time:%Y%m%d%H%M}"
    fields = {k: v for k, v in metadata.items() if k != UPLOAD_SECTION}
    fields["add_to_mission"] = code
    return addition, build_mission_metadata(
        addition, fields, mission_id=addition_id,
        timezone=metadata[UPLOAD_SECTION].get("timezone"),
    )


def _select_missions(missions: list[Mission], selectors: list[str] | None) -> list[Mission]:
    if not selectors:
        return missions
    unmatched = [
        s for s in selectors if not any(s in (m.name, m.mission_id) for m in missions)
    ]
    if unmatched:
        available = ", ".join(m.mission_id for m in missions) or "none"
        raise MetadataError(
            f"No mission matches {', '.join(unmatched)}. Available missions: {available}."
        )
    return [m for m in missions if m.name in selectors or m.mission_id in selectors]


def _complete_fields(
    mission: Mission, base_fields: dict[str, Any], interactive: bool
) -> dict[str, Any]:
    fields = {"mission_name": mission.name, **base_fields}
    missing = [name for name in REQUIRED_FIELDS if not fields.get(name)]
    if not missing:
        return fields
    if not interactive:
        options = ", ".join(f"--{name.replace('_', '-')}" for name in missing)
        raise MetadataError(
            f"Mission {mission.mission_id} is missing {options}. "
            "Pass them as options or in a --metadata file."
        )

    print(f"\nDetails for mission {mission.mission_id}:")
    for name in missing:
        fields[name] = _prompt(
            FIELD_LABELS[name], choices=PURPOSES if name == "purpose" else None
        )
    if "project" not in fields:
        fields["project"] = _prompt(FIELD_LABELS["project"], required=False)
    return fields


def _prompt(label: str, *, choices: Sequence[str] | None = None, required: bool = True):
    hint = f" ({' / '.join(choices)})" if choices else ""
    hint += "" if required else " (optional, Enter to skip)"
    while True:
        value = input(f"  {label}{hint}: ").strip()
        if not value:
            if not required:
                return None
            print("    A value is required.")
        elif choices and value not in choices:
            print(f"    Choose one of: {', '.join(choices)}")
        else:
            return value


def _open_destination(args: argparse.Namespace, config: Config) -> Destination:
    if args.to_folder:
        return LocalDestination(args.to_folder)
    if not config.host:
        raise ConfigError(
            "No cluster host is set. Run: imageryupload config --host HOST --username USER"
        )
    import paramiko

    options = dict(
        host=config.host,
        root=args.remote_root or config.remote_root,
        username=config.username or getpass.getuser(),
        port=config.port,
        key_filename=config.key_filename,
        catalogue_command=config.catalogue_command,
    )
    print(f"\nConnecting to {options['username']}@{config.host}")
    try:
        try:
            return SFTPDestination(**options)
        except paramiko.SSHException as error:
            if not _needs_password(error):
                raise
            if not sys.stdin.isatty() or args.no_input:
                raise paramiko.AuthenticationException() from None
            password = getpass.getpass(f"Password for {options['username']}@{config.host}: ")
            return SFTPDestination(**options, password=password)
    except paramiko.AuthenticationException:
        raise ConfigError(
            f"Could not log in to {config.host} as {options['username']}. Set up an SSH "
            "key, or run without --no-input to be asked for your password."
            if args.no_input or not sys.stdin.isatty()
            else f"Could not log in to {config.host} as {options['username']}."
        ) from None
    except paramiko.SSHException as error:
        if "known_hosts" in str(error) or "not found in" in str(error):
            raise ConfigError(
                f"{config.host} is not a known host. Connect once with "
                f"'ssh {options['username']}@{config.host}' to check and accept its key, "
                "then try again."
            ) from None
        raise ConfigError(f"Could not connect to {config.host}: {error}") from None
    except OSError as error:
        raise ConfigError(f"Could not connect to {config.host}: {error}") from None


def _needs_password(error: Exception) -> bool:
    """Whether a failed login might work with a password.

    paramiko raises AuthenticationException when keys were tried and refused, but
    a plain SSHException when it found no keys or agent to try at all.
    """
    import paramiko

    return isinstance(error, paramiko.AuthenticationException) or (
        "No authentication methods available" in str(error)
    )


# --- config ---------------------------------------------------------------------


def _config(args: argparse.Namespace) -> int:
    path = args.config or default_config_path()
    config = load_config(path)
    changes = {
        name: getattr(args, name)
        for name in (
            "host", "port", "username", "remote_root", "key_filename", "operator",
            "catalogue_command",
        )
        if getattr(args, name) is not None
    }
    if changes:
        for name, value in changes.items():
            # An empty value clears the setting.
            setattr(config, name, value if value != "" else None)
        save_config(config, path)
        print(f"Saved settings to {path}")
    else:
        print(f"Settings file: {path}{'' if path.exists() else ' (not created yet)'}")
    for name, value in vars(config).items():
        print(f"  {name} = {value if value is not None else '(not set)'}")
    return 0


# --- check ----------------------------------------------------------------------


def _check(args: argparse.Namespace) -> int:
    """Log in to the cluster and confirm the upload folder exists.

    Failures are raised as ConfigError or UploadError, which main() reports.
    """
    config = load_config(args.config)
    with _open_destination(args, config) as destination:
        print(f"Logged in. Upload folder found: {destination.describe()}")
    return 0


# --- gui ------------------------------------------------------------------------


def _gui(args: argparse.Namespace) -> int:
    import subprocess

    app = pl.Path(__file__).parent / "gui" / "app.py"
    command = [
        sys.executable, "-m", "streamlit", "run", str(app),
        # Hide Streamlit's deploy button and don't send it usage statistics.
        "--client.toolbarMode", "minimal",
        "--browser.gatherUsageStats", "false",
        "--",
    ]
    if args.config:
        command += ["--config", str(args.config)]
    if args.source:
        command += ["--source", str(args.source)]
    return subprocess.call(command)
