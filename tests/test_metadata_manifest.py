import hashlib

import pytest
import yaml

from imageryupload.discovery import find_flights, group_flights
from imageryupload.errors import MetadataError
from imageryupload.manifest import build_manifest, format_manifest, parse_manifest
from imageryupload.metadata import build_mission_metadata, dump_metadata, load_metadata_template


@pytest.fixture
def mission(source):
    missions, _ = group_flights(find_flights(source))
    return missions[0]


def test_metadata_contains_user_and_flight_details(mission, fields):
    metadata = build_mission_metadata(mission, {**fields, "mission_name": "Lake X survey", "water_level": 1.2})
    assert list(metadata)[:7] == [
        "mission_name", "site", "project", "purpose", "operator", "recipe", "add_to_mission"
    ]
    assert metadata["recipe"] == "default"
    assert metadata["water_level"] == 1.2
    upload = metadata["upload"]
    assert upload["mission_id"] == "2026-11-20_LakeX"
    assert upload["flight_count"] == 2
    assert upload["file_count"] == 4
    assert [f["folder"] for f in upload["flights"]] == [
        "DJI_202611201030_001_LakeX", "DJI_202611201105_002_LakeX"
    ]
    assert yaml.safe_load(dump_metadata(metadata)) == metadata


def test_missing_and_invalid_fields_are_reported(mission):
    with pytest.raises(MetadataError) as error:
        build_mission_metadata(mission, {"purpose": "fishing"})
    message = str(error.value)
    for text in ("mission_name", "site", "operator", "Purpose must be one of"):
        assert text in message


def test_upload_section_is_reserved(mission, fields):
    with pytest.raises(MetadataError, match="reserved"):
        build_mission_metadata(mission, {**fields, "mission_name": "x", "upload": {}})


def test_load_metadata_template(tmp_path):
    path = tmp_path / "template.yaml"
    path.write_text("project: Wetland monitoring 2026\noperator: J. Smith\n")
    assert load_metadata_template(path) == {
        "project": "Wetland monitoring 2026", "operator": "J. Smith"
    }
    path.write_text("- not a mapping\n")
    with pytest.raises(MetadataError):
        load_metadata_template(path)


def test_manifest_checksums_and_format(mission):
    entries = build_manifest(mission)
    first = entries[0]
    assert first.sha256 == hashlib.sha256(first.source.read_bytes()).hexdigest()
    assert first.size == first.source.stat().st_size
    text = format_manifest(entries)
    assert text.splitlines()[0] == f"{first.sha256}  {first.path}"
    assert parse_manifest(text) == {e.path: e.sha256 for e in entries}
