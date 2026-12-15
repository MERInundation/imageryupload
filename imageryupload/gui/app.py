"""Streamlit interface for imageryupload.

Start it with ``imageryupload gui [FOLDER]``, or
``streamlit run imageryupload/gui/app.py -- [--source FOLDER] [--config FILE]``.

The page has four parts:

1. choose a folder of flight folders and scan it (sidebar);
2. a table of the missions found, and a map of every image;
3. mission details (mission.yaml fields), shared by all missions or set per
   mission, and the list of each mission's images;
4. upload, to the cluster or to a local folder.

Images can be excluded from the upload, by clicking them on the map or by
unticking them in a mission's image list. A flight left without images is not
uploaded at all.

Details and excluded images are kept for the browser session only. Use "Save
details" in the sidebar to keep them as a YAML file that can be loaded here
again. A team template for ``imageryupload upload --metadata`` (plain
``field: value`` lines) can be loaded too; its values become the shared details.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import dataclasses
import datetime as dt
import getpass
import pathlib as pl
import sys
import time
from collections.abc import Iterator, Mapping
from typing import Any

import streamlit as st
import yaml

from imageryupload.cli import MISSION_ID_PATTERN
from imageryupload.config import Config, load_config
from imageryupload.destinations import Destination, LocalDestination, SFTPDestination
from imageryupload.discovery import DEFAULT_MAX_GAP, Flight, Mission, find_flights, group_flights
from imageryupload.errors import (
    AlreadyCataloguedError,
    ImageryUploadError,
    MissionExistsError,
    VerificationError,
)
from imageryupload.gui.image_map import image_map, map_data
from imageryupload.location import IMAGE_SUFFIXES, ImageInfo, get_zone, read_image_info
from imageryupload.metadata import (
    FIELD_LABELS,
    PURPOSES,
    UPLOAD_SECTION,
    USER_FIELDS,
    build_mission_metadata,
    dump_metadata,
    validate_fields,
)
from imageryupload.upload import VERIFY_MODES, format_size, upload_mission

# Fields that are usually the same for every mission in a batch; each can be
# overridden per mission.
SHARED_FIELDS = ("site", "project", "purpose", "operator", "recipe")
# Fields that only make sense per mission.
MISSION_FIELDS = ("mission_name", "add_to_mission")
FIELD_HELP = {
    "mission_name": "Descriptive name. Defaults to the name in the flight folder names.",
    "site": "Monitoring site, e.g. Lake X.",
    "project": "Optional, e.g. Wetland monitoring 2026.",
    "operator": "Drone pilot.",
    "recipe": "Processing recipe. Leave empty to use the sensor default.",
    "add_to_mission": (
        "Only for flights forgotten from an earlier upload: the ID of that mission, "
        "e.g. 2026-11-20_LakeX. Uploaded as <ID>_add_<first flight start time>."
    ),
}

# Categorical colours, in fixed order, one per mission (validated reference
# palette; the first three are distinguishable for all colour vision types).
# Missions beyond eight are drawn in grey and told apart by their labels.
MISSION_COLOURS = [
    ("blue", "#257de0"),
    ("orange", "#f47230"),
    ("aqua", "#00b894"),
    ("yellow", "#f2a600"),
    ("magenta", "#ee7fac"),
    ("green", "#008a17"),
    ("violet", "#6a4ce2"),
    ("red", "#ec4647"),
]
OTHER_COLOUR = ("grey", "#8c8c8c")
# DJI writes an image's metadata near its start (see location.py); other images
# are read up to this far.
IMAGE_READ_SIZE = 256 * 1024
# Images are read in parallel, which is faster on SSDs and network drives.
IMAGE_READ_THREADS = 8
RTK_STATUS = {0: "None", 16: "Single", 34: "Float", 50: "Fixed"}


# --- Helpers that do not use Streamlit (tested directly) ------------------------


def is_blank(value: Any) -> bool:
    return value is None or (isinstance(value, str) and not value.strip())


def effective_fields(
    mission: Mission, shared: Mapping[str, Any], own: Mapping[str, Any]
) -> dict[str, Any]:
    """The mission.yaml fields for a mission: the DJI mission name, then the
    shared details, then the mission's own details. Empty values are ignored,
    so an empty mission field falls back to the shared value."""
    fields: dict[str, Any] = {"mission_name": mission.name}
    for source in (shared, own):
        fields.update(
            {k: v.strip() if isinstance(v, str) else v
             for k, v in source.items() if not is_blank(v)}
        )
    return fields


def field_problems(fields: Mapping[str, Any], timezone: str | None = None) -> list[str]:
    problems = validate_fields(fields)
    add_to = fields.get("add_to_mission")
    if add_to and not MISSION_ID_PATTERN.fullmatch(str(add_to)):
        problems.append(
            f"{FIELD_LABELS['add_to_mission']} {add_to!r} is not a valid mission ID, "
            "e.g. 2026-11-20_LakeX."
        )
    if timezone:
        try:
            get_zone(timezone)
        except ValueError as error:
            problems.append(str(error))
    return problems


def upload_id(mission: Mission, fields: Mapping[str, Any]) -> str:
    """The folder name the mission is uploaded as (as in the command line tool)."""
    if fields.get("add_to_mission"):
        return f"{fields['add_to_mission']}_add_{mission.start_time:%Y%m%d%H%M}"
    return mission.mission_id


def mission_colour(index: int) -> tuple[str, str]:
    return MISSION_COLOURS[index] if index < len(MISSION_COLOURS) else OTHER_COLOUR


def image_key(flight: Flight, path: pl.Path) -> str:
    """How an image is identified: its path relative to the mission folder, as
    in Mission.files, e.g. ``DJI_202611201030_001_LakeX/DJI_0001.JPG``."""
    return f"{flight.folder_name}/{path.relative_to(flight.path).as_posix()}"


def mission_images(mission: Mission) -> Iterator[tuple[str, Flight, pl.Path]]:
    """``(key, flight, path)`` for every image in a mission."""
    for flight in mission.flights:
        for path in flight.files:
            if path.suffix.lower() in IMAGE_SUFFIXES:
                yield image_key(flight, path), flight, path


def image_problems(mission: Mission, excluded: set[str]) -> list[str]:
    keys = [key for key, _, _ in mission_images(mission)]
    if keys and all(key in excluded for key in keys):
        return ["Every image is excluded, so there is nothing to upload."]
    return []


def load_details_file(data: bytes) -> dict[str, Any]:
    """Field values from a YAML details file (a template, or one saved here).

    A file saved by this page has ``shared``, ``missions`` and ``excluded``
    (image keys) sections; any other file is treated as shared field values,
    like ``--metadata``.
    """
    try:
        content = yaml.safe_load(data.decode("utf-8"))
    except (UnicodeDecodeError, yaml.YAMLError) as error:
        raise ValueError(f"Not a valid YAML file: {error}") from None
    if content is None:
        return {"shared": {}, "missions": {}, "excluded": []}
    if not isinstance(content, dict):
        raise ValueError("The file must contain 'field: value' lines.")
    if set(content) <= {"shared", "missions", "excluded"} and content:
        shared, missions = content.get("shared") or {}, content.get("missions") or {}
        excluded = content.get("excluded") or []
    else:
        shared, missions, excluded = content, {}, []
    if not isinstance(shared, dict) or not isinstance(missions, dict):
        raise ValueError("'shared' and 'missions' must contain 'field: value' lines.")
    if not isinstance(excluded, list) or not all(isinstance(k, str) for k in excluded):
        raise ValueError("'excluded' must be a list of image paths.")
    if UPLOAD_SECTION in shared:
        raise ValueError(f"'{UPLOAD_SECTION}' is filled in automatically and cannot be set.")
    return {"shared": shared, "missions": missions, "excluded": excluded}


# --- Page state -----------------------------------------------------------------


@dataclasses.dataclass
class Scan:
    source: pl.Path
    missions: list[Mission]
    unnamed: list[Flight]
    error: str | None = None


def _state() -> Any:
    state = st.session_state
    if "initialised" not in state:
        args = _command_line()
        state.config_path = args.config
        try:
            state.config = load_config(args.config)
            state.config_error = None
        except ImageryUploadError as error:
            state.config, state.config_error = Config(), str(error)
        state.source_input = str(args.source) if args.source else ""
        state.shared = {"operator": state.config.operator}
        # Per mission ID: field values, and an optional time zone override.
        state.own = {}
        state.timezones = {}
        # Per image path: (metadata, size in bytes).
        state.images = {}
        # Keys (see image_key) of images left out of the upload.
        state.excluded = set()
        # Changed when images are excluded or included other than in the image
        # list, so that the list is drawn again from state.excluded.
        state.image_list_version = 0
        state.results = {}
        state.scan = None
        state.initialised = True
        if args.source:
            _scan(state)
    return state


def _command_line() -> argparse.Namespace:
    parser = argparse.ArgumentParser()
    parser.add_argument("--source", type=pl.Path)
    parser.add_argument("--config", type=pl.Path)
    return parser.parse_known_args(sys.argv[1:])[0]


def _scan(state: Any) -> None:
    source = pl.Path(state.source_input.strip().strip('"'))
    max_gap = dt.timedelta(hours=state.get("max_gap_hours", DEFAULT_MAX_GAP / dt.timedelta(hours=1)))
    if state.scan is None or state.scan.source != source:
        state.images = {}
    try:
        missions, unnamed = group_flights(find_flights(source), max_gap=max_gap)
        state.scan = Scan(source, missions, unnamed)
    except (OSError, ValueError) as error:
        state.scan = Scan(source, [], [], error=str(error))
    state.results = {}


def _browse(state: Any) -> None:
    """Choose a folder with the system's folder dialog (works when the page is
    served from this computer, which is how ``imageryupload gui`` runs it)."""
    try:
        import tkinter
        from tkinter import filedialog

        root = tkinter.Tk()
        root.withdraw()
        root.wm_attributes("-topmost", True)
        folder = filedialog.askdirectory(
            master=root, initialdir=state.source_input or None, title="Folder of flight folders"
        )
        root.destroy()
    except Exception as error:  # no display, or tkinter not installed
        state.browse_error = f"Could not open a folder dialog ({error}). Type the path instead."
        return
    if folder:
        state.source_input = str(pl.Path(folder))
        _scan(state)


def _read_image(path: pl.Path) -> tuple[ImageInfo, int]:
    try:
        size = path.stat().st_size
    except OSError:
        size = 0
    return read_image_info(path, IMAGE_READ_SIZE), size


def _read_images(state: Any, scan: Scan) -> None:
    """Read the metadata of every image not read yet, showing progress."""
    paths = [path for mission in scan.missions for _, _, path in mission_images(mission)
             if str(path) not in state.images]
    if not paths:
        return
    bar = st.progress(0.0, text=f"Reading the metadata of {len(paths):,} images")
    with concurrent.futures.ThreadPoolExecutor(IMAGE_READ_THREADS) as pool:
        for done, (path, result) in enumerate(zip(paths, pool.map(_read_image, paths)), 1):
            state.images[str(path)] = result
            if done % 200 == 0:
                bar.progress(done / len(paths),
                             text=f"Reading image metadata: {done:,} of {len(paths):,}")
    bar.empty()


def _info(state: Any, path: pl.Path) -> ImageInfo:
    return state.images.get(str(path), (ImageInfo(), 0))[0]


def _location(state: Any, flight: Flight) -> tuple[float, float] | None:
    """Position of the flight's first image that has one."""
    for path in flight.files:
        if path.suffix.lower() in IMAGE_SUFFIXES:
            info = _info(state, path)
            if info.latitude is not None:
                return info.latitude, info.longitude
    return None


def _excluded_count(state: Any, mission: Mission) -> tuple[int, int]:
    """``(excluded images, all images)`` in a mission."""
    keys = [key for key, _, _ in mission_images(mission)]
    return sum(key in state.excluded for key in keys), len(keys)


def _set_included(state: Any, keys: list[str], include: bool, *, from_list: bool = False) -> None:
    if include:
        state.excluded.difference_update(keys)
    else:
        state.excluded.update(keys)
    if not from_list:
        state.image_list_version += 1


def _fields(state: Any, mission: Mission) -> dict[str, Any]:
    return effective_fields(mission, state.shared, state.own.get(mission.mission_id, {}))


def _problems(state: Any, mission: Mission) -> list[str]:
    return (field_problems(_fields(state, mission), state.timezones.get(mission.mission_id))
            + image_problems(mission, state.excluded))


# --- Widgets bound to stored values ----------------------------------------------
# Streamlit forgets the value of a widget that is not drawn (for example the
# fields of a mission that is not selected), so values live in state.shared and
# state.own and are copied in and out of the widgets.


def _bound_input(store: dict, name: str, key: str, label: str, *, placeholder: str = "",
                 help: str | None = None, choices: tuple[str, ...] | None = None) -> None:
    if key not in st.session_state:
        value = store.get(name)
        if choices:
            st.session_state[key] = value if value in choices else None
        else:
            st.session_state[key] = "" if value is None else str(value)

    def save() -> None:
        store[name] = st.session_state[key]

    if choices:
        st.selectbox(label, choices, key=key, on_change=save, help=help,
                     placeholder=placeholder or "Choose")
    else:
        st.text_input(label, key=key, on_change=save, help=help, placeholder=placeholder)


def _forget_widgets(prefix: str) -> None:
    """Drop widget values so they are reloaded from the store (after loading a file)."""
    for key in [k for k in st.session_state if isinstance(k, str) and k.startswith(prefix)]:
        del st.session_state[key]


# --- Page sections ---------------------------------------------------------------


def _sidebar(state: Any) -> None:
    with st.sidebar:
        st.header("Source")
        st.text_input(
            "Folder of flight folders",
            key="source_input",
            help="A download folder, an SD card (e.g. E:\\DCIM) or a single flight folder.",
            on_change=_scan,
            args=(state,),
        )
        left, right = st.columns(2)
        left.button("Browse…", on_click=_browse, args=(state,), width="stretch")
        right.button("Scan", on_click=_scan, args=(state,), type="primary",
                     width="stretch")
        if error := state.pop("browse_error", None):
            st.warning(error)
        st.number_input(
            "Split same-named flights more than this many hours apart",
            min_value=0.5, value=12.0, step=1.0, key="max_gap_hours",
            on_change=_scan, args=(state,),
        )

        st.header("Details file")
        uploaded = st.file_uploader(
            "Load details (YAML)", type=["yaml", "yml"],
            help="A team template of field values, or a file saved below (which also "
            "lists the excluded images).",
        )
        if uploaded is not None and state.get("loaded_file") != uploaded.file_id:
            state.loaded_file = uploaded.file_id
            try:
                details = load_details_file(uploaded.getvalue())
            except ValueError as error:
                st.error(str(error))
            else:
                state.shared.update(details["shared"])
                for mission_id, fields in details["missions"].items():
                    state.own.setdefault(mission_id, {}).update(fields or {})
                if details["excluded"]:
                    _set_included(state, details["excluded"], False)
                _forget_widgets("field:")
                st.success(f"Loaded {uploaded.name}")
        saved = {
            "shared": {k: v for k, v in state.shared.items() if not is_blank(v)},
            "missions": {
                mission_id: cleaned
                for mission_id, fields in state.own.items()
                if (cleaned := {k: v for k, v in fields.items() if not is_blank(v)})
            },
            "excluded": sorted(state.excluded),
        }
        st.download_button(
            "Save details", data=yaml.safe_dump(saved, sort_keys=False, allow_unicode=True),
            file_name="mission_details.yaml", mime="application/x-yaml",
            width="stretch",
        )

        st.header("Settings")
        if state.config_error:
            st.error(state.config_error)
        config: Config = state.config
        st.caption(
            f"Cluster: {config.username or getpass.getuser()}@{config.host or '(not set)'}  \n"
            f"Folder: {config.remote_root}  \n"
            "Change these with `imageryupload config`."
        )


def _missions_table(state: Any, scan: Scan) -> None:
    rows = []
    for index, mission in enumerate(scan.missions):
        fields = _fields(state, mission)
        problems = _problems(state, mission)
        located = sum(_location(state, f) is not None for f in mission.flights)
        excluded, images = _excluded_count(state, mission)
        rows.append({
            "Mission ID": upload_id(mission, fields),
            "Map colour": mission_colour(index)[0],
            "Start": mission.start_time,
            "Flights": len(mission.flights),
            "Images": f"{images - excluded:,} of {images:,}" if excluded else f"{images:,}",
            "Files": mission.file_count,
            "Size": format_size(mission.size),
            "Site": fields.get("site", ""),
            "Purpose": fields.get("purpose", ""),
            "GPS": f"{located}/{len(mission.flights)} flights",
            "Details": "Complete" if not problems else f"{len(problems)} to fix",
            "Upload": state.results.get(mission.mission_id, ""),
        })
    st.dataframe(
        rows, hide_index=True, width="stretch",
        column_config={"Start": st.column_config.DatetimeColumn(format="YYYY-MM-DD HH:mm")},
    )


def _map(state: Any, scan: Scan) -> None:
    missions = []
    for index, mission in enumerate(scan.missions):
        flights = [flight.folder_name for flight in mission.flights]
        flight_index = {flight.folder_name: i for i, flight in enumerate(mission.flights)}
        images = []
        for _, flight, path in mission_images(mission):
            info = _info(state, path)
            if info.latitude is None:
                continue
            images.append([
                round(info.latitude, 7), round(info.longitude, 7),
                flight_index[flight.folder_name], path.relative_to(flight.path).as_posix(),
                f"{info.time:%Y-%m-%d %H:%M:%S}" if info.time else None,
            ])
        if images:
            label = [sum(i[0] for i in images) / len(images),
                     sum(i[1] for i in images) / len(images)]
            missions.append({
                "id": upload_id(mission, _fields(state, mission)),
                "colour": mission_colour(index)[1], "flights": flights, "images": images,
                "label": label,
            })

    if not missions:
        st.info("No GPS positions were found in the images, so there is nothing to map.")
        return

    def on_selection() -> None:
        selection = st.session_state["image_map"]["selection"]
        if selection:
            _set_included(state, list(selection["keys"]), bool(selection["include"]))

    image_map(map_data(missions, state.excluded), key="image_map", on_selection=on_selection)
    st.caption(
        "Each dot is an image, in its mission's colour (see the table above). Click an "
        "image to exclude it from the upload (it becomes a dark ring), or click it again "
        "to include it. Use Exclude area or Include area on the map, then drag a rectangle, "
        "to do the same for many images at once. Hover over an image for details. Switch "
        "between satellite imagery and streets at the top right."
    )


def _shared_details(state: Any) -> None:
    st.caption("Used for every mission unless set differently for a mission below.")
    columns = st.columns(len(SHARED_FIELDS))
    for column, name in zip(columns, SHARED_FIELDS):
        with column:
            _bound_input(
                state.shared, name, f"field:shared:{name}", FIELD_LABELS[name],
                help=FIELD_HELP.get(name), choices=PURPOSES if name == "purpose" else None,
            )


def _mission_details(state: Any, scan: Scan) -> None:
    ids = [m.mission_id for m in scan.missions]
    labels = {
        m.mission_id: f"{m.mission_id}  ({'complete' if not _problems(state, m) else 'needs details'})"
        for m in scan.missions
    }
    selected = st.selectbox("Mission", ids, format_func=labels.get, key="selected_mission")
    mission = next(m for m in scan.missions if m.mission_id == selected)
    own = state.own.setdefault(mission.mission_id, {})

    left, right = st.columns([2, 3])
    with left:
        for name in USER_FIELDS:
            if name in SHARED_FIELDS:
                shared = state.shared.get(name)
                placeholder = f"Shared: {shared}" if not is_blank(shared) else ""
            elif name == "mission_name":
                placeholder = mission.name
            else:
                placeholder = ""
            _bound_input(
                own, name, f"field:{mission.mission_id}:{name}", FIELD_LABELS[name],
                placeholder=placeholder, help=FIELD_HELP.get(name),
                choices=PURPOSES if name == "purpose" else None,
            )
        _bound_input(
            state.timezones, mission.mission_id, f"field:{mission.mission_id}:timezone",
            "Time zone", placeholder="Found from the images' GPS position",
            help="Only needed if there is no GPS position in the images or it gives the "
            "wrong zone, e.g. Australia/Brisbane.",
        )
        if problems := _problems(state, mission):
            st.warning("\n".join(f"- {p}" for p in problems))
        else:
            st.success("Details complete.")

    with right:
        st.dataframe(
            [
                {
                    "Flight folder": f.folder_name,
                    "Start": f.start_time,
                    "Images included": _flight_images_included(state, f),
                    "Files": len(f.files),
                    "Size": format_size(f.size),
                    "Latitude": (loc := _location(state, f)) and round(loc[0], 6),
                    "Longitude": loc and round(loc[1], 6),
                }
                for f in mission.flights
            ],
            hide_index=True, width="stretch",
            column_config={"Start": st.column_config.DatetimeColumn(format="YYYY-MM-DD HH:mm")},
        )
        if st.toggle("Preview mission.yaml", key=f"preview:{mission.mission_id}"):
            fields = _fields(state, mission)
            try:
                metadata = build_mission_metadata(
                    mission.without_files(state.excluded), fields,
                    mission_id=upload_id(mission, fields),
                    timezone=state.timezones.get(mission.mission_id) or None,
                )
            except (ImageryUploadError, ValueError) as error:
                st.info(f"Complete the details to see mission.yaml. {error}")
            else:
                st.code(dump_metadata(metadata), language="yaml")
                st.caption("mission_uid and flight fingerprints are added during the upload.")

    _image_list(state, mission)


def _flight_images_included(state: Any, flight: Flight) -> str:
    keys = [image_key(flight, p) for p in flight.files if p.suffix.lower() in IMAGE_SUFFIXES]
    included = sum(key not in state.excluded for key in keys)
    if keys and not included:
        return f"None of {len(keys):,}: not uploaded"
    return f"{included:,} of {len(keys):,}"


def _image_list(state: Any, mission: Mission) -> None:
    excluded, total = _excluded_count(state, mission)
    st.markdown(f"**Images** ({total - excluded:,} of {total:,} included)")
    if not total:
        st.caption("This mission has no images.")
        return
    left, middle, right = st.columns([3, 2, 3], vertical_alignment="bottom")
    flight_filter = left.selectbox(
        "Show flight", ["All flights"] + [f.folder_name for f in mission.flights],
        key=f"image_flight:{mission.mission_id}",
    )
    only_excluded = middle.toggle("Only excluded images", key=f"image_excluded:{mission.mission_id}")

    rows, keys = [], []
    for key, flight, path in mission_images(mission):
        if flight_filter != "All flights" and flight.folder_name != flight_filter:
            continue
        if only_excluded and key not in state.excluded:
            continue
        info, size = state.images.get(str(path), (ImageInfo(), 0))
        keys.append(key)
        rows.append({
            "Include": key not in state.excluded,
            "Flight": flight.folder_name,
            "File": path.relative_to(flight.path).as_posix(),
            "Taken": info.time,
            "Latitude": info.latitude,
            "Longitude": info.longitude,
            "Height (m)": info.relative_altitude,
            "Altitude (m)": info.absolute_altitude,
            "Gimbal pitch (°)": info.gimbal_pitch,
            "RTK": RTK_STATUS.get(info.rtk_flag, info.rtk_flag),
            "Camera": info.camera,
            "Size": format_size(size),
        })

    with right:
        include_all, exclude_all = st.columns(2)
        include_all.button(
            "Include all shown", on_click=_set_included, args=(state, keys, True),
            disabled=not keys, width="stretch",
        )
        exclude_all.button(
            "Exclude all shown", on_click=_set_included, args=(state, keys, False),
            disabled=not keys, width="stretch",
        )
    if not rows:
        st.caption("No images to show.")
        return

    editor_key = (f"images:{mission.mission_id}:{flight_filter}:{only_excluded}:"
                  f"{state.image_list_version}")

    def on_edit() -> None:
        edits = st.session_state[editor_key]["edited_rows"]
        for include in (True, False):
            changed = [keys[int(row)] for row, values in edits.items()
                       if values.get("Include") is include]
            # When only excluded images are shown, an included image leaves the
            # list, so the list must be drawn again.
            _set_included(state, changed, include, from_list=not only_excluded)

    st.data_editor(
        rows, key=editor_key, on_change=on_edit, hide_index=True, width="stretch",
        height=min(36 + 35 * len(rows), 420),
        disabled=[name for name in rows[0] if name != "Include"],
        column_config={
            "Include": st.column_config.CheckboxColumn(
                help="Untick to leave the image out of the upload."),
            "Taken": st.column_config.DatetimeColumn(format="YYYY-MM-DD HH:mm:ss"),
            "Latitude": st.column_config.NumberColumn(format="%.6f"),
            "Longitude": st.column_config.NumberColumn(format="%.6f"),
            "Height (m)": st.column_config.NumberColumn(
                format="%.1f", help="Height above the take-off point."),
            "Altitude (m)": st.column_config.NumberColumn(format="%.1f"),
            "Gimbal pitch (°)": st.column_config.NumberColumn(
                format="%.1f", help="-90 is straight down."),
        },
    )
    st.caption("Untick an image to leave it out of the upload. A flight left without "
               "images is not uploaded at all, including its other files such as the "
               "MRK and RTK files.")


def _upload_section(state: Any, scan: Scan) -> None:
    config: Config = state.config
    ready = [m for m in scan.missions if not _problems(state, m)]
    not_ready = [m.mission_id for m in scan.missions if _problems(state, m)]
    if not_ready:
        st.info(f"Complete the details of {', '.join(not_ready)} to upload them.")

    target = st.radio(
        "Upload to", ["Cluster", "Folder"], horizontal=True, key="upload_target",
        format_func={"Cluster": "The cluster", "Folder": "A local or network folder"}.get,
    )
    password = folder = None
    if target == "Cluster":
        if not config.host:
            st.error("No cluster host is set. Run: imageryupload config --host HOST --username USER")
            return
        st.caption(f"{config.username or getpass.getuser()}@{config.host}:{config.remote_root}")
        password = st.text_input(
            "Password", type="password",
            help="Only needed if you do not use an SSH key or agent.",
        )
    else:
        folder = st.text_input("Folder", placeholder="e.g. D:\\staging", key="upload_folder")

    left, right = st.columns(2)
    verify = left.selectbox(
        "Check uploaded files by", VERIFY_MODES,
        format_func={"size": "Size (quick)", "checksum": "Checksum (slow, on the cluster)",
                     "none": "No check"}.get,
    )
    check_catalogue = right.checkbox(
        "Skip missions already in the cluster catalogue", value=True,
        disabled=target != "Cluster" or not config.catalogue_command,
        help="Needs a catalogue command in the settings.",
    )
    chosen = st.multiselect(
        "Missions to upload", [m.mission_id for m in ready],
        default=[m.mission_id for m in ready if m.mission_id not in state.results],
    )
    if not st.button("Upload", type="primary", disabled=not chosen or (target == "Folder" and not folder)):
        return

    missions = [m for m in ready if m.mission_id in chosen]
    try:
        destination = _open_destination(config, password, folder)
    except Exception as error:
        st.error(str(error))
        return
    with destination:
        for mission in missions:
            _upload_one(state, mission, destination, verify, check_catalogue)
    st.rerun()


def _open_destination(config: Config, password: str | None, folder: str | None) -> Destination:
    if folder is not None:
        path = pl.Path(folder.strip().strip('"'))
        if not path.is_dir():
            raise ImageryUploadError(f"Folder does not exist: {path}")
        return LocalDestination(path)
    import paramiko

    username = config.username or getpass.getuser()
    options = dict(
        host=config.host, root=config.remote_root, username=username, port=config.port,
        key_filename=config.key_filename, catalogue_command=config.catalogue_command,
        password=password or None,
    )
    try:
        with st.spinner(f"Connecting to {username}@{config.host}"):
            return SFTPDestination(**options)
    except paramiko.AuthenticationException:
        raise ImageryUploadError(
            f"Could not log in to {config.host} as {username}. Check the password, or set "
            "up an SSH key."
        ) from None
    except paramiko.SSHException as error:
        if "known_hosts" in str(error) or "not found in" in str(error):
            raise ImageryUploadError(
                f"{config.host} is not a known host. Connect once with "
                f"'ssh {username}@{config.host}' to check and accept its key, then try again."
            ) from None
        if "No authentication methods available" in str(error):
            raise ImageryUploadError(
                f"No SSH key was found for {config.host}. Enter your password."
            ) from None
        raise ImageryUploadError(f"Could not connect to {config.host}: {error}") from None
    except OSError as error:
        raise ImageryUploadError(f"Could not connect to {config.host}: {error}") from None


def _upload_one(state: Any, mission: Mission, destination: Destination, verify: str,
                check_catalogue: bool) -> None:
    import paramiko

    fields = _fields(state, mission)
    mission_id = upload_id(mission, fields)
    with st.status(f"Uploading {mission_id}", expanded=True) as status:
        bar = st.progress(0.0)
        last_update = 0.0

        def on_progress(stage: str, done: int, total: int) -> None:
            nonlocal last_update
            now = time.monotonic()
            if done < total and now - last_update < 0.25:
                return
            last_update = now
            fraction = done / total if total else 1.0
            bar.progress(fraction, text=f"{stage}: {format_size(done)} of {format_size(total)}")

        try:
            excluded, _ = _excluded_count(state, mission)
            if excluded:
                st.text(f"Leaving out {excluded:,} excluded image(s)")
            # Without the excluded images (and flights left without images).
            mission = mission.without_files(state.excluded)
            metadata = build_mission_metadata(
                mission, fields, mission_id=mission_id,
                timezone=state.timezones.get(mission.mission_id) or None,
            )
            if metadata[UPLOAD_SECTION]["timezone"] is None:
                st.warning("No GPS position was found in the images, so flight times are "
                           "recorded without a time zone. Set the time zone to fix this.")
            upload_mission(
                mission, metadata, destination, verify=verify, show_progress=False,
                check_catalogue=check_catalogue, log=st.text, on_progress=on_progress,
            )
        except AlreadyCataloguedError as error:
            st.text(str(error))
            if error.new_folders:
                st.write(
                    "To upload only the new flights, move them to their own folder, scan "
                    "it, and set 'Add to existing mission ID'."
                )
            result, outcome = "Already in catalogue", "error"
        except MissionExistsError as error:
            st.text(str(error))
            result, outcome = ("Already uploaded", "complete") if error.same_files else ("Clash", "error")
        except (VerificationError, ImageryUploadError, ValueError) as error:
            st.text(f"Error: {error}")
            result, outcome = "Failed", "error"
        except (OSError, EOFError, paramiko.SSHException) as error:
            st.text(f"The upload stopped: {error or type(error).__name__}. Upload again to resume.")
            result, outcome = "Interrupted", "error"
        else:
            result, outcome = "Uploaded", "complete"
        state.results[mission.mission_id] = result
        status.update(label=f"{mission_id}: {result}", state=outcome)


def main() -> None:
    st.set_page_config(page_title="Drone imagery upload", page_icon=":material/flight:",
                       layout="wide")
    state = _state()
    _sidebar(state)
    st.title("Drone imagery upload")

    scan: Scan | None = state.scan
    if scan is None:
        st.info("Choose a folder of drone flight folders in the sidebar, then press Scan.")
        return
    if scan.error:
        st.error(scan.error)
        return

    if not scan.missions:
        st.warning(f"No named missions found in {scan.source}.")
    else:
        st.subheader(f"{len(scan.missions)} mission(s) in {scan.source}")
        _read_images(state, scan)
        _missions_table(state, scan)
    if scan.unnamed:
        with st.expander(f"{len(scan.unnamed)} flight folder(s) without a mission name were skipped"):
            st.write("Add a name to the end of the folder name (e.g. "
                     "DJI_202611201030_001_LakeX) and scan again to include them.")
            st.code("\n".join(str(f.path) for f in scan.unnamed), language=None)
    if not scan.missions:
        return

    st.subheader("Map")
    _map(state, scan)
    st.subheader("Shared details")
    _shared_details(state)
    st.subheader("Mission details")
    _mission_details(state, scan)
    st.subheader("Upload")
    _upload_section(state, scan)


if __name__ == "__main__":
    main()
