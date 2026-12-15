"""Finding each flight's location, and so its time zone, from the images."""

import datetime as dt

import pytest

from conftest import make_flight
from imageryupload.cli import main
from imageryupload.discovery import find_flights, group_flights
from imageryupload.errors import MetadataError
from imageryupload.location import ImageInfo, find_location, read_image_info, read_image_location
from imageryupload.metadata import build_mission_metadata

FIELDS = {"mission_name": "Test", "site": "S", "purpose": "general", "operator": "O"}
GODDARDS = (-29.261379141, 149.385169132)  # NSW, about 35 km from the Queensland border
GOONDIWINDI = (-28.547, 150.307)  # Queensland: no daylight saving


def dji_image(latitude, longitude, *, element=False, longitude_tag="GpsLongitude") -> bytes:
    """Bytes of a fake DJI image with its position in XMP, as the drone writes it."""
    if element:
        xmp = (f"<drone-dji:GpsLatitude>{latitude:+.9f}</drone-dji:GpsLatitude>"
               f"<drone-dji:{longitude_tag}>{longitude:+.9f}</drone-dji:{longitude_tag}>")
    else:
        xmp = (f'drone-dji:GpsLatitude="{latitude:+.9f}" '
               f'drone-dji:{longitude_tag}="{longitude:+.9f}"')
    return b"\xff\xd8\xff\xe1" + b"\0" * 5000 + f"<x:xmpmeta {xmp}/>".encode() + b"\0" * 100


def mission_at(tmp_path, folder_names, location=GODDARDS):
    for name in folder_names:
        make_flight(tmp_path, name, {
            "DJI_0001_D.JPG": dji_image(*location) if location else b"no gps",
            "flight.MRK": b"rtk",
        })
    (mission,), _ = group_flights(find_flights(tmp_path))
    return mission


# --- reading positions -----------------------------------------------------------


def test_reads_position_from_xmp_attributes(tmp_path):
    path = tmp_path / "a.JPG"
    path.write_bytes(dji_image(*GODDARDS))
    assert read_image_location(path) == pytest.approx(GODDARDS)


def test_reads_position_from_xmp_elements_and_old_spelling(tmp_path):
    path = tmp_path / "a.TIF"
    path.write_bytes(dji_image(*GODDARDS, element=True, longitude_tag="GpsLongtitude"))
    assert read_image_location(path) == pytest.approx(GODDARDS)


@pytest.mark.parametrize("data", [b"no metadata", dji_image(0, 0), dji_image(95, 149)])
def test_missing_or_invalid_position(tmp_path, data):
    path = tmp_path / "a.JPG"
    path.write_bytes(data)
    assert read_image_location(path) is None


def test_find_location_skips_non_images_and_images_without_a_fix(tmp_path):
    (tmp_path / "a.MRK").write_bytes(dji_image(1, 1))  # not an image: ignored
    (tmp_path / "b.JPG").write_bytes(dji_image(0, 0))  # no fix
    (tmp_path / "c.DNG").write_bytes(dji_image(*GODDARDS))
    assert find_location(sorted(tmp_path.iterdir())) == pytest.approx(GODDARDS)


# --- time zones in mission.yaml --------------------------------------------------


@pytest.mark.parametrize("folder, location, zone, abbreviation, start", [
    ("DJI_202609301031_001_X", GODDARDS, "Australia/Sydney", "AEST", "2026-09-30T10:31:00+10:00"),
    ("DJI_202611201030_001_X", GODDARDS, "Australia/Sydney", "AEDT", "2026-11-20T10:30:00+11:00"),
    ("DJI_202611201030_001_X", GOONDIWINDI, "Australia/Brisbane", "AEST", "2026-11-20T10:30:00+10:00"),
])
def test_timezone_from_image_location(tmp_path, folder, location, zone, abbreviation, start):
    mission = mission_at(tmp_path, [folder], location)
    upload = build_mission_metadata(mission, FIELDS)["upload"]
    assert upload["timezone"] == zone
    assert upload["timezone_abbreviation"] == abbreviation
    assert upload["first_flight_start"] == start
    flight = upload["flights"][0]
    assert flight["start_time"] == start
    assert (flight["latitude"], flight["longitude"]) == pytest.approx(location)


def test_each_flight_gets_its_own_offset_across_daylight_saving_change(tmp_path):
    # Daylight saving started at 2 am on 4 October 2026 in NSW.
    mission = mission_at(tmp_path, ["DJI_202610032300_001_X", "DJI_202610040600_002_X"])
    upload = build_mission_metadata(mission, FIELDS)["upload"]
    assert [f["start_time"] for f in upload["flights"]] == [
        "2026-10-03T23:00:00+10:00", "2026-10-04T06:00:00+11:00"
    ]


def test_flight_without_gps_uses_the_missions_time_zone(tmp_path):
    make_flight(tmp_path, "DJI_202611201030_001_X", {"a.JPG": b"no gps"})
    make_flight(tmp_path, "DJI_202611201100_002_X", {"a.JPG": dji_image(*GODDARDS)})
    (mission,), _ = group_flights(find_flights(tmp_path))
    upload = build_mission_metadata(mission, FIELDS)["upload"]
    assert upload["timezone"] == "Australia/Sydney"
    first = upload["flights"][0]
    assert first["latitude"] is None
    assert first["start_time"] == "2026-11-20T10:30:00+11:00"


def test_no_gps_anywhere_leaves_times_without_zone(tmp_path):
    mission = mission_at(tmp_path, ["DJI_202611201030_001_X"], location=None)
    upload = build_mission_metadata(mission, FIELDS)["upload"]
    assert upload["timezone"] is None and upload["timezone_abbreviation"] is None
    assert upload["first_flight_start"] == "2026-11-20T10:30:00"


def test_timezone_override(tmp_path):
    mission = mission_at(tmp_path, ["DJI_202611201030_001_X"], location=None)
    upload = build_mission_metadata(mission, FIELDS, timezone="Australia/Brisbane")["upload"]
    assert upload["timezone"] == "Australia/Brisbane"
    assert upload["first_flight_start"] == "2026-11-20T10:30:00+10:00"


def test_unknown_timezone_override_is_rejected(tmp_path):
    mission = mission_at(tmp_path, ["DJI_202611201030_001_X"])
    with pytest.raises(MetadataError, match="Unknown time zone"):
        build_mission_metadata(mission, FIELDS, timezone="Mars/Olympus")


# --- command line ----------------------------------------------------------------


@pytest.fixture(autouse=True)
def isolated_config(tmp_path, monkeypatch):
    monkeypatch.setenv("IMAGERYUPLOAD_CONFIG", str(tmp_path / "config.toml"))


def dry_run(source, *extra):
    return main(["upload", str(source), "--to-folder", str(source), "--site", "S",
                 "--purpose", "general", "--operator", "O", "--no-input", "--dry-run", *extra])


def test_cli_warns_when_no_position_is_found(tmp_path, capsys):
    mission_at(tmp_path, ["DJI_202611201030_001_X"], location=None)
    assert dry_run(tmp_path) == 0
    assert "no GPS position was found" in capsys.readouterr().err


def test_cli_timezone_option(tmp_path, capsys):
    mission_at(tmp_path, ["DJI_202611201030_001_X"], location=None)
    assert dry_run(tmp_path, "--timezone", "Australia/Brisbane") == 0
    captured = capsys.readouterr()
    assert "timezone: Australia/Brisbane" in captured.out
    assert "no GPS position" not in captured.err


def test_cli_rejects_unknown_timezone(tmp_path, capsys):
    mission_at(tmp_path, ["DJI_202611201030_001_X"])
    assert dry_run(tmp_path, "--timezone", "Nowhere") == 1
    assert "Unknown time zone" in capsys.readouterr().err


# --- reading image metadata --------------------------------------------------------


def dji_image_with_metadata(*, element: bool = False) -> bytes:
    """A fake DJI JPG with EXIF and XMP metadata, laid out as the drone writes it."""
    exif = b"Exif\0\0MM\0*" + b"\0" * 200 + b"2026:11:20 10:31:05\x00" + b"\0" * 300
    values = {
        "GpsLatitude": "-29.261379141", "GpsLongitude": "+149.385169132",
        "AbsoluteAltitude": "+305.112", "RelativeAltitude": "+80.100",
        "GimbalPitchDegree": "-90.00", "GimbalYawDegree": "+97.60", "RtkFlag": "50",
    }
    if element:
        xmp = "".join(f"<drone-dji:{k}>{v}</drone-dji:{k}>" for k, v in values.items())
        xmp += "<tiff:Model>M3E</tiff:Model>"
    else:
        xmp = " ".join(f'drone-dji:{k}="{v}"' for k, v in values.items())
        xmp += ' tiff:Model="M3E" xmp:CreateDate="2026-11-20T10:31:05"'
    return (b"\xff\xd8\xff\xe1" + exif + b"\xff\xe1<x:xmpmeta><rdf:Description "
            + xmp.encode() + b"/></x:xmpmeta>" + b"\0" * 1000)


@pytest.mark.parametrize("element", [False, True])
def test_read_image_info(tmp_path, element):
    path = tmp_path / "DJI_0001.JPG"
    path.write_bytes(dji_image_with_metadata(element=element))
    info = read_image_info(path)
    assert (info.latitude, info.longitude) == pytest.approx(GODDARDS)
    assert info.time == dt.datetime(2026, 11, 20, 10, 31, 5)
    assert info.relative_altitude == 80.1 and info.absolute_altitude == 305.112
    assert info.gimbal_pitch == -90 and info.gimbal_yaw == 97.6
    assert info.rtk_flag == 50 and info.camera == "M3E"


def test_read_image_info_reads_further_for_late_metadata(tmp_path):
    path = tmp_path / "late.DNG"
    path.write_bytes(b"\0" * 100_000 + dji_image_with_metadata())
    assert read_image_info(path).latitude == pytest.approx(GODDARDS[0])
    assert read_image_info(path, read_size=50_000).latitude is None


def test_read_image_info_without_metadata(tmp_path):
    path = tmp_path / "a.JPG"
    path.write_bytes(b"no metadata")
    assert read_image_info(path) == ImageInfo()
    assert read_image_info(tmp_path / "missing.JPG") == ImageInfo()
