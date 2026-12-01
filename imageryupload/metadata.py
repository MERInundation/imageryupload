"""Build and validate the mission.yaml file that accompanies each upload."""

from __future__ import annotations

import datetime as dt
import getpass
import pathlib as pl
import uuid
from collections.abc import Mapping
from typing import Any

import yaml

from . import __version__
from .discovery import Mission
from .errors import MetadataError

METADATA_FILE_NAME = "mission.yaml"
PURPOSES = ("inundation", "waterbirds", "vegetation", "general")

# Fields the user provides, in the order they are written to mission.yaml.
USER_FIELDS = (
    "mission_name",
    "site",
    "project",
    "purpose",
    "operator",
    "recipe",
    "add_to_mission",
)
REQUIRED_FIELDS = ("mission_name", "site", "purpose", "operator")
FIELD_LABELS = {
    "mission_name": "Mission name",
    "site": "Site",
    "project": "Project",
    "purpose": "Purpose",
    "operator": "Operator",
    "recipe": "Processing recipe",
    "add_to_mission": "Add to existing mission ID",
}
# Written by imageryupload; users cannot set it.
UPLOAD_SECTION = "upload"


def validate_fields(fields: Mapping[str, Any]) -> list[str]:
    """Return a plain-language list of problems with user-supplied fields."""
    problems = []
    for name in REQUIRED_FIELDS:
        value = fields.get(name)
        if value is None or not str(value).strip():
            problems.append(f"{FIELD_LABELS[name]} ({name}) is required.")
    purpose = fields.get("purpose")
    if purpose and purpose not in PURPOSES:
        problems.append(
            f"Purpose must be one of {', '.join(PURPOSES)}; got {purpose!r}."
        )
    if UPLOAD_SECTION in fields:
        problems.append(f"'{UPLOAD_SECTION}' is reserved and is filled in automatically.")
    return problems


def build_mission_metadata(
    mission: Mission,
    fields: Mapping[str, Any],
    *,
    mission_id: str | None = None,
) -> dict[str, Any]:
    """Combine user fields with information gathered from the flight folders.

    Any extra keys in ``fields`` (for example weather or water level) are kept,
    because the catalogue stores the whole file.
    """
    problems = validate_fields(fields)
    if problems:
        raise MetadataError(
            f"Mission {mission_id or mission.mission_id}: " + " ".join(problems)
        )

    metadata: dict[str, Any] = {name: fields.get(name) for name in USER_FIELDS}
    if metadata["recipe"] is None:
        metadata["recipe"] = "default"
    metadata.update(
        {key: value for key, value in fields.items() if key not in USER_FIELDS}
    )
    metadata[UPLOAD_SECTION] = {
        "mission_id": mission_id or mission.mission_id,
        # Permanent identifier for the catalogue; never reused or changed.
        "mission_uid": str(uuid.uuid4()),
        "uploaded_by": getpass.getuser(),
        "packaged_at": dt.datetime.now().astimezone().isoformat(timespec="seconds"),
        "tool": f"imageryupload {__version__}",
        # Drone clocks record local time without a time zone.
        "first_flight_start": mission.start_time.isoformat(),
        "last_flight_start": mission.last_flight_start.isoformat(),
        "flight_count": len(mission.flights),
        "file_count": mission.file_count,
        "total_size_bytes": mission.size,
        "flights": [
            {
                "folder": flight.folder_name,
                "flight_number": flight.number,
                "start_time": flight.start_time.isoformat(),
                "file_count": len(flight.files),
                "size_bytes": flight.size,
            }
            for flight in mission.flights
        ],
    }
    return metadata


def dump_metadata(metadata: Mapping[str, Any]) -> str:
    return yaml.safe_dump(dict(metadata), sort_keys=False, allow_unicode=True)


def load_metadata_template(path: pl.Path | str) -> dict[str, Any]:
    """Read a YAML file of default field values, such as a team template."""
    path = pl.Path(path)
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise MetadataError(f"Metadata file not found: {path}") from None
    except yaml.YAMLError as error:
        raise MetadataError(f"Metadata file {path} is not valid YAML: {error}") from None
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise MetadataError(f"Metadata file {path} must contain 'field: value' lines.")
    return data
