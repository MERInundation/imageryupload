"""Streamlit interface for imageryupload.

Start it with ``imageryupload gui [FOLDER]``, or
``streamlit run imageryupload/gui/app.py -- [--source FOLDER] [--config FILE]``.

The page has four parts:

1. choose a folder of flight folders and scan it (sidebar);
2. a table and map of the missions found;
3. mission details (mission.yaml fields), shared by all missions or set per mission;
4. upload, to the cluster or to a local folder.

Details entered here are kept for the browser session only. Use "Save details"
in the sidebar to keep them as a YAML file that can be loaded here again. A
team template for ``imageryupload upload --metadata`` (plain ``field: value``
lines) can be loaded too; its values become the shared details.
"""

from __future__ import annotations

import argparse
import dataclasses
import datetime as dt
import functools
import getpass
import json
import pathlib as pl
import sys
import time
from collections.abc import Mapping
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
from imageryupload.location import find_location, get_zone, read_image_location, IMAGE_SUFFIXES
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
MAP_HEIGHT = 520
# Leaflet is bundled (static/) rather than loaded from a CDN, which some
# networks block. Only the map tiles come from the internet.
STATIC_DIR = pl.Path(__file__).with_name("static")
BASE_MAPS = {
    "Satellite": {
        "url": "https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/"
        "MapServer/tile/{z}/{y}/{x}",
        "attribution": "Imagery &copy; Esri, Maxar, Earthstar Geographics and the GIS "
        "User Community",
        "maxNativeZoom": 19,
    },
    "Streets": {
        "url": "https://tile.openstreetmap.org/{z}/{x}/{y}.png",
        "attribution": "&copy; <a href=\"https://www.openstreetmap.org/copyright\" "
        "target=\"_blank\">OpenStreetMap</a> contributors",
        "maxNativeZoom": 19,
    },
}
# Images whose positions are read per flight for the map's flight paths.
TRACK_IMAGES_PER_FLIGHT = 60
# DJI writes the position near the start of each image (see location.py).
TRACK_READ_SIZE = 256 * 1024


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


@functools.cache
def _leaflet() -> tuple[str, str]:
    return (
        (STATIC_DIR / "leaflet.css").read_text(encoding="utf-8"),
        (STATIC_DIR / "leaflet.js").read_text(encoding="utf-8"),
    )


def map_html(missions: list[dict[str, Any]], height: int = MAP_HEIGHT) -> str:
    """A self-contained Leaflet map page.

    ``missions`` is a list of ``{"id", "colour", "flights", "track"}``, where
    ``flights`` is a list of ``{"lat", "lon", "folder", "start", "files"}`` and
    ``track`` a list of ``[lat, lon]`` image positions (may be empty).
    """
    css, js = _leaflet()
    # "</" would end the script element early.
    data = json.dumps({"missions": missions, "baseMaps": BASE_MAPS}).replace("</", "<\\/")
    return f"""<!DOCTYPE html>
<html><head><meta charset="utf-8">
<style>{css}</style>
<style>
  html, body {{ margin: 0; height: {height}px; }}
  #map {{ height: {height}px; border-radius: 8px; }}
  .leaflet-container {{ font-family: "Source Sans Pro", "Segoe UI", sans-serif; }}
  .leaflet-tooltip {{ font-size: 13px; line-height: 1.35; }}
  .mission-label {{
    font-size: 13px; font-weight: 600; color: #191919;
    background: rgba(255, 255, 255, 0.92); border: none; padding: 2px 6px;
    box-shadow: 0 1px 3px rgba(0, 0, 0, 0.4);
  }}
  .mission-label::before {{ display: none; }}
</style>
</head><body>
<div id="map"></div>
<script>{js}</script>
<script>
const data = {data};
const esc = (text) => String(text).replace(/[&<>"']/g,
  (c) => ({{"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"}})[c]);
const map = L.map("map", {{ zoomSnap: 0.5 }});
const baseLayers = {{}};
for (const [name, base] of Object.entries(data.baseMaps)) {{
  baseLayers[name] = L.tileLayer(base.url, {{
    attribution: base.attribution, maxNativeZoom: base.maxNativeZoom, maxZoom: 21,
  }});
}}
baseLayers[Object.keys(baseLayers)[0]].addTo(map);
L.control.layers(baseLayers, null, {{ collapsed: false }}).addTo(map);
L.control.scale({{ imperial: false }}).addTo(map);

// The map needs a view before anything can be drawn on it.
const bounds = data.missions.flatMap(
  (mission) => [...mission.track, ...mission.flights.map((f) => [f.lat, f.lon])]
);
map.fitBounds(bounds, {{ padding: [50, 50], maxZoom: 17 }});

for (const mission of data.missions) {{
  for (const position of mission.track) {{
    L.circleMarker(position, {{
      radius: 3, stroke: false, fillColor: mission.colour, fillOpacity: 0.85,
    }}).bindTooltip(esc(mission.id)).addTo(map);
  }}
  for (const flight of mission.flights) {{
    L.circleMarker([flight.lat, flight.lon], {{
      radius: 7, color: "#ffffff", weight: 2, fillColor: mission.colour, fillOpacity: 1,
    }}).bindTooltip(
      `<b>${{esc(mission.id)}}</b><br>${{esc(flight.folder)}}<br>` +
      `${{esc(flight.start)}}, ${{flight.files}} files`
    ).addTo(map);
  }}
  if (mission.flights.length) {{
    const lat = mission.flights.reduce((s, f) => s + f.lat, 0) / mission.flights.length;
    const lon = mission.flights.reduce((s, f) => s + f.lon, 0) / mission.flights.length;
    L.tooltip({{
      permanent: true, direction: "top", offset: [0, -10], className: "mission-label",
    }}).setLatLng([lat, lon]).setContent(esc(mission.id)).addTo(map);
  }}
}}
</script>
</body></html>"""


def flight_track(flight: Flight, max_images: int = TRACK_IMAGES_PER_FLIGHT) -> list[tuple[float, float]]:
    """Positions of up to ``max_images`` images spread evenly through a flight."""
    images = [path for path in flight.files if path.suffix.lower() in IMAGE_SUFFIXES]
    if len(images) > max_images:
        step = len(images) / max_images
        images = [images[int(i * step)] for i in range(max_images)]
    positions = (read_image_location(path, TRACK_READ_SIZE) for path in images)
    return [position for position in positions if position is not None]


def load_details_file(data: bytes) -> dict[str, Any]:
    """Field values from a YAML details file (a template, or one saved here).

    A file saved by this page has ``shared`` and ``missions`` sections; any
    other file is treated as shared field values, like ``--metadata``.
    """
    try:
        content = yaml.safe_load(data.decode("utf-8"))
    except (UnicodeDecodeError, yaml.YAMLError) as error:
        raise ValueError(f"Not a valid YAML file: {error}") from None
    if content is None:
        return {"shared": {}, "missions": {}}
    if not isinstance(content, dict):
        raise ValueError("The file must contain 'field: value' lines.")
    if set(content) <= {"shared", "missions"} and content:
        shared, missions = content.get("shared") or {}, content.get("missions") or {}
    else:
        shared, missions = content, {}
    if not isinstance(shared, dict) or not isinstance(missions, dict):
        raise ValueError("'shared' and 'missions' must contain 'field: value' lines.")
    if UPLOAD_SECTION in shared:
        raise ValueError(f"'{UPLOAD_SECTION}' is filled in automatically and cannot be set.")
    return {"shared": shared, "missions": missions}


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
        # Per flight folder path: first position, and sampled positions.
        state.locations = {}
        state.tracks = {}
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


def _location(state: Any, flight: Flight) -> tuple[float, float] | None:
    key = str(flight.path)
    if key not in state.locations:
        state.locations[key] = find_location(flight.files)
    return state.locations[key]


def _track(state: Any, flight: Flight) -> list[tuple[float, float]]:
    key = str(flight.path)
    if key not in state.tracks:
        state.tracks[key] = flight_track(flight)
    return state.tracks[key]


def _fields(state: Any, mission: Mission) -> dict[str, Any]:
    return effective_fields(mission, state.shared, state.own.get(mission.mission_id, {}))


def _problems(state: Any, mission: Mission) -> list[str]:
    return field_problems(_fields(state, mission), state.timezones.get(mission.mission_id))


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
            help="A team template of field values, or a file saved below.",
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
                _forget_widgets("field:")
                st.success(f"Loaded {uploaded.name}")
        saved = {
            "shared": {k: v for k, v in state.shared.items() if not is_blank(v)},
            "missions": {
                mission_id: cleaned
                for mission_id, fields in state.own.items()
                if (cleaned := {k: v for k, v in fields.items() if not is_blank(v)})
            },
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
        rows.append({
            "Mission ID": upload_id(mission, fields),
            "Map colour": mission_colour(index)[0],
            "Start": mission.start_time,
            "Flights": len(mission.flights),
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
    show_tracks = st.toggle(
        "Show flight paths", help=f"Reads the position of up to {TRACK_IMAGES_PER_FLIGHT} "
        "images per flight. Slower on SD cards.",
    )
    missions = []
    for index, mission in enumerate(scan.missions):
        flights, track = [], []
        for flight in mission.flights:
            if (position := _location(state, flight)) is None:
                continue
            flights.append({
                "lat": position[0], "lon": position[1], "folder": flight.folder_name,
                "start": f"{flight.start_time:%Y-%m-%d %H:%M}", "files": len(flight.files),
            })
            if show_tracks:
                track += [list(p) for p in _track(state, flight)]
        if flights:
            missions.append({
                "id": upload_id(mission, _fields(state, mission)),
                "colour": mission_colour(index)[1], "flights": flights, "track": track,
            })

    if not missions:
        st.info("No GPS positions were found in the images, so there is nothing to map.")
        return
    st.iframe(map_html(missions), height=MAP_HEIGHT + 10)
    st.caption(
        "Large dots mark each flight's first image with a position, in the colour shown "
        "in the table above; labels sit at the centre of each mission. Hover over a dot "
        "for details. Switch between satellite imagery and streets at the top right."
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
                    mission, fields, mission_id=upload_id(mission, fields),
                    timezone=state.timezones.get(mission.mission_id) or None,
                )
            except ImageryUploadError as error:
                st.info(f"Complete the details to see mission.yaml. {error}")
            else:
                st.code(dump_metadata(metadata), language="yaml")
                st.caption("mission_uid and flight fingerprints are added during the upload.")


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
        except (VerificationError, ImageryUploadError) as error:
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
        with st.spinner("Reading GPS positions from the images"):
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
