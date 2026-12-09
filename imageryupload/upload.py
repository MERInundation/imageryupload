"""Upload a packaged mission so the cluster's ingest watcher can pick it up.

The order of steps guarantees the watcher never sees a half-finished mission:

1. checksum every local file and build the manifest;
   then, if the destination has a catalogue, check that the flights have not
   been uploaded before;
2. upload into ``<mission_id>.partial``, skipping files already uploaded by an
   earlier, interrupted attempt;
3. write ``manifest.sha256`` and ``mission.yaml``;
4. verify the uploaded files;
5. rename the folder to ``<mission_id>``;
6. write the empty ``READY`` file last.

If anything fails, running the same upload again resumes where it stopped.
"""

from __future__ import annotations

import dataclasses
import posixpath
from collections.abc import Callable, Mapping
from typing import Any

import tqdm

from .destinations import Destination
from .discovery import Mission
from .errors import (
    AlreadyCataloguedError,
    CatalogueUnavailableError,
    MissionExistsError,
    VerificationError,
)
from .manifest import (
    MANIFEST_FILE_NAME,
    ManifestEntry,
    build_manifest,
    flight_fingerprints,
    format_manifest,
    mission_uid,
)
from .metadata import METADATA_FILE_NAME, UPLOAD_SECTION, dump_metadata

READY_FILE_NAME = "READY"
PARTIAL_SUFFIX = ".partial"
VERIFY_MODES = ("size", "checksum", "none")
CATALOGUE_PROTOCOL_VERSION = 1
# Flights in missions with these catalogue statuses may be uploaded again.
REUPLOADABLE_STATUSES = frozenset({"rejected"})


@dataclasses.dataclass
class UploadResult:
    mission_id: str
    location: str
    uploaded_files: int
    skipped_files: int
    uploaded_bytes: int


def upload_mission(
    mission: Mission,
    metadata: Mapping[str, Any],
    destination: Destination,
    *,
    verify: str = "size",
    show_progress: bool = True,
    check_catalogue: bool = True,
    log: Callable[[str], object] = print,
    on_progress: Callable[[str, int, int], object] | None = None,
) -> UploadResult:
    """Upload one mission to ``destination`` and mark it READY.

    ``verify`` is ``"size"`` (compare file sizes), ``"checksum"`` (recompute
    checksums at the destination; slower, and runs ``sha256sum`` on the server)
    or ``"none"``.

    If ``check_catalogue`` is true and the destination has a catalogue, raises
    :class:`AlreadyCataloguedError` before uploading anything if any of the
    mission's flights are already in it. If the catalogue cannot be reached, a
    warning is logged and the upload goes ahead.

    ``on_progress``, if given, is called as ``on_progress(stage, done, total)``
    while checksumming (stage ``"Checksumming"``) and uploading (``"Uploading"``),
    with ``done`` and ``total`` in bytes. It is independent of ``show_progress``.
    """
    if verify not in VERIFY_MODES:
        raise ValueError(f"verify must be one of {VERIFY_MODES}; got {verify!r}")

    mission_id = metadata[UPLOAD_SECTION]["mission_id"]
    final_dir = mission_id
    if destination.exists(final_dir):
        if destination.exists(f"{final_dir}/{READY_FILE_NAME}"):
            raise _mission_exists_error(mission, mission_id, destination, final_dir)
        # A previous attempt renamed the folder but stopped before writing READY.
        work_dir = final_dir
    else:
        work_dir = mission_id + PARTIAL_SUFFIX

    log(
        f"Checksumming {mission.file_count} files ({format_size(mission.size)}) "
        f"for {mission_id}"
    )
    with _progress_bar(mission.size, "Checksumming", show_progress, on_progress) as bar:
        entries = build_manifest(mission, progress=bar.update)
    fingerprints = flight_fingerprints(mission, entries)
    # The catalogue check sends the mission UID, so it is added first.
    metadata = _with_checksum_ids(metadata, entries, fingerprints)
    if check_catalogue:
        _check_catalogue(destination, mission, metadata, fingerprints, log)

    destination.makedirs(work_dir)
    existing_sizes = destination.file_sizes(work_dir)
    # Files from an earlier attempt that are not part of this mission (for
    # example after regrouping flights) would otherwise end up in the final
    # folder without being listed in the manifest.
    expected = {entry.path for entry in entries} | {MANIFEST_FILE_NAME, METADATA_FILE_NAME}
    stale = sorted(set(existing_sizes) - expected)
    if stale:
        log(f"Removing {len(stale)} file(s) left by an earlier attempt that are not "
            f"part of this mission: {', '.join(stale[:5])}{' ...' if len(stale) > 5 else ''}")
        for path in stale:
            destination.remove(f"{work_dir}/{path}")
    pending = [entry for entry in entries if existing_sizes.get(entry.path) != entry.size]
    skipped = len(entries) - len(pending)
    if skipped:
        log(f"Resuming: {skipped} of {len(entries)} files are already uploaded")

    pending_bytes = sum(entry.size for entry in pending)
    log(f"Uploading {len(pending)} files ({format_size(pending_bytes)}) to "
        f"{destination.describe(work_dir)}")
    created_dirs = {work_dir}
    with _progress_bar(pending_bytes, "Uploading", show_progress, on_progress) as bar:
        for entry in pending:
            remote_path = f"{work_dir}/{entry.path}"
            parent = posixpath.dirname(remote_path)
            if parent not in created_dirs:
                destination.makedirs(parent)
                created_dirs.add(parent)
            destination.upload(entry.source, remote_path, progress=bar.update)

    destination.write_bytes(
        f"{work_dir}/{MANIFEST_FILE_NAME}", format_manifest(entries).encode("utf-8")
    )
    destination.write_bytes(
        f"{work_dir}/{METADATA_FILE_NAME}", dump_metadata(metadata).encode("utf-8")
    )

    _verify(destination, work_dir, entries, verify, log)

    if work_dir != final_dir:
        destination.rename(work_dir, final_dir)
    destination.write_bytes(f"{final_dir}/{READY_FILE_NAME}", b"")
    location = destination.describe(final_dir)
    log(f"Mission {mission_id} uploaded and marked READY at {location}")
    return UploadResult(mission_id, location, len(pending), skipped, pending_bytes)


def _check_catalogue(
    destination: Destination,
    mission: Mission,
    metadata: Mapping[str, Any],
    fingerprints: dict[str, str],
    log: Callable[[str], object],
) -> None:
    upload = metadata[UPLOAD_SECTION]
    # Empty folders all share one fingerprint, so they cannot be matched.
    flights = [
        {"folder": flight.folder_name, "fingerprint": fingerprints[flight.folder_name]}
        for flight in mission.flights
        if flight.files
    ]
    if not flights:
        return
    request = {
        "version": CATALOGUE_PROTOCOL_VERSION,
        "mission_uid": upload.get("mission_uid"),
        "flights": flights,
    }
    try:
        response = destination.query_catalogue(request)
    except CatalogueUnavailableError as error:
        log(f"Warning: could not check the cluster catalogue for earlier uploads "
            f"({error}). Uploading anyway.")
        return
    if response is None:
        return

    found = {item["fingerprint"]: (item["mission_code"], item["status"])
             for item in response["flights"]}
    known: dict[str, tuple[str, str]] = {}
    for flight in flights:
        match = found.get(flight["fingerprint"])
        if match is None:
            continue
        code, status = match
        if status in REUPLOADABLE_STATUSES:
            log(f"{flight['folder']} was uploaded before as part of {code}, which was "
                f"{status}; uploading it again.")
        else:
            known[flight["folder"]] = match
    if not known:
        return

    new_folders = [f.folder_name for f in mission.flights if f.folder_name not in known]
    details = "\n  ".join(
        f"{folder} is in {code} ({status})" for folder, (code, status) in known.items()
    )
    mission_id = upload["mission_id"]
    if new_folders:
        summary = (f"{len(known)} of {len(mission.flights)} flights in {mission_id} are "
                   "already in the cluster catalogue")
    else:
        summary = f"All flights in {mission_id} are already in the cluster catalogue"
    raise AlreadyCataloguedError(f"{summary}:\n  {details}", known, new_folders)


def _with_checksum_ids(
    metadata: Mapping[str, Any], entries: list[ManifestEntry], fingerprints: dict[str, str]
) -> dict[str, Any]:
    """Copy of ``metadata`` with the identifiers that need the files' checksums:
    the mission UID and each flight's fingerprint."""
    upload = dict(metadata[UPLOAD_SECTION])
    upload["mission_uid"] = mission_uid(entries)
    upload["flights"] = [
        {**flight, "fingerprint": fingerprints.get(flight["folder"])}
        for flight in upload.get("flights", [])
    ]
    return {**metadata, UPLOAD_SECTION: upload}


def _mission_exists_error(
    mission: Mission, mission_id: str, destination: Destination, final_dir: str
) -> MissionExistsError:
    location = destination.describe(final_dir)
    remote_sizes = destination.file_sizes(final_dir)
    if all(remote_sizes.get(path) == local.stat().st_size for path, local in mission.files):
        return MissionExistsError(
            f"Mission {mission_id} is already uploaded at {location}.", same_files=True
        )
    return MissionExistsError(
        f"A different mission with ID {mission_id} has already been uploaded to "
        f"{location}. If this is a separate survey, rename its flight folders so they "
        "end in a different mission name (for example DJI_..._LakeX_b) and try again."
    )


def _verify(
    destination: Destination,
    work_dir: str,
    entries: list[ManifestEntry],
    mode: str,
    log: Callable[[str], object],
) -> None:
    if mode == "none":
        return
    if mode == "checksum":
        log("Verifying checksums at the destination (this can take a while)")
        failed = destination.verify_checksums(work_dir, MANIFEST_FILE_NAME)
    else:
        sizes = destination.file_sizes(work_dir)
        failed = [entry.path for entry in entries if sizes.get(entry.path) != entry.size]

    if failed:
        # Remove bad copies so the next attempt uploads them again.
        for path in failed:
            destination.remove(f"{work_dir}/{path}")
        shown = "\n  ".join(failed[:20])
        more = f"\n  ... and {len(failed) - 20} more" if len(failed) > 20 else ""
        raise VerificationError(
            f"{len(failed)} uploaded file(s) did not match the originals and have "
            f"been removed:\n  {shown}{more}\nRun the same upload again to re-send them.",
            failed,
        )


def _progress_bar(
    total: int,
    description: str,
    enabled: bool,
    on_progress: Callable[[str, int, int], object] | None = None,
) -> tqdm.tqdm:
    bar = tqdm.tqdm(
        total=total,
        desc=description,
        unit="B",
        unit_scale=True,
        unit_divisor=1024,
        disable=not enabled,
    )
    if on_progress is not None:
        done = 0
        update = bar.update

        def update_and_report(n: int = 1) -> None:
            nonlocal done
            done += n
            update(n)
            on_progress(description, done, total)

        bar.update = update_and_report
        on_progress(description, 0, total)
    return bar


def format_size(size_bytes: int) -> str:
    size = float(size_bytes)
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1000:
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1000
    return f"{size:.2f} TB"
