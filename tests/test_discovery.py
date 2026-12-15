import datetime as dt

import pytest

from conftest import make_flight
from imageryupload.discovery import Flight, Mission, find_flights, group_flights


def test_flight_from_path_parses_folder_name(tmp_path):
    flight = Flight.from_path(tmp_path / "DJI_20261120103015_007_Lake_X")
    assert flight.start_time == dt.datetime(2026, 11, 20, 10, 30, 15)
    assert flight.number == 7
    assert flight.mission_name == "Lake_X"


def test_flight_without_mission_name(tmp_path):
    assert Flight.from_path(tmp_path / "DJI_202611201030_001").mission_name is None


@pytest.mark.parametrize("name", ["DJI_0001", "photos", "DJI_20261399000000_001_X"])
def test_invalid_flight_folder_names(tmp_path, name):
    with pytest.raises(ValueError):
        Flight.from_path(tmp_path / name)


def test_find_and_group_flights(source):
    missions, unnamed = group_flights(find_flights(source))
    assert [m.mission_id for m in missions] == ["2026-11-20_LakeX", "2026-11-21_RiverY"]
    assert len(missions[0].flights) == 2
    assert [f.folder_name for f in unnamed] == ["DJI_202611211500_004"]


def test_mission_files_keep_flight_folders(source):
    missions, _ = group_flights(find_flights(source))
    paths = [relative for relative, _ in missions[0].files]
    assert paths == [
        "DJI_202611201030_001_LakeX/DJI_0001.JPG",
        "DJI_202611201030_001_LakeX/DJI_0002.JPG",
        "DJI_202611201105_002_LakeX/DJI_0001.JPG",
        "DJI_202611201105_002_LakeX/sub/DJI_0003.MRK",
    ]
    assert missions[0].file_count == 4


def test_finds_flights_on_nested_sd_card(tmp_path):
    make_flight(tmp_path / "card" / "DCIM", "DJI_202611201030_001_LakeX")
    flights = find_flights(tmp_path / "card")
    assert [f.folder_name for f in flights] == ["DJI_202611201030_001_LakeX"]


def test_source_can_be_a_single_flight_folder(tmp_path):
    folder = make_flight(tmp_path, "DJI_202611201030_001_LakeX")
    assert [f.path for f in find_flights(folder)] == [folder]


def test_ignores_operating_system_files(tmp_path):
    folder = make_flight(tmp_path, "DJI_202611201030_001_LakeX", {"a.JPG": b"x", "Thumbs.db": b"y"})
    assert [p.name for p in Flight.from_path(folder).files] == ["a.JPG"]


def test_repeat_surveys_become_separate_missions(tmp_path):
    make_flight(tmp_path, "DJI_202611201030_001_LakeX")
    make_flight(tmp_path, "DJI_202612181030_001_LakeX")
    missions, _ = group_flights(find_flights(tmp_path))
    assert [m.mission_id for m in missions] == ["2026-11-20_LakeX", "2026-12-18_LakeX"]


def test_same_day_repeat_gets_unique_id(tmp_path):
    make_flight(tmp_path, "DJI_202611200700_001_LakeX")
    make_flight(tmp_path, "DJI_202611202000_002_LakeX")
    missions, _ = group_flights(find_flights(tmp_path), max_gap=dt.timedelta(hours=2))
    assert [m.mission_id for m in missions] == ["2026-11-20_LakeX_0700", "2026-11-20_LakeX_2000"]


def test_mission_name_is_made_safe_for_folders(tmp_path):
    flight = Flight.from_path(make_flight(tmp_path, "DJI_202611201030_001_Lake X (north)"))
    assert Mission(flight.mission_name, [flight]).mission_id == "2026-11-20_Lake_X_north"


def test_duplicate_flight_folders_are_rejected(tmp_path):
    make_flight(tmp_path / "card", "DJI_202611201030_001_LakeX")
    make_flight(tmp_path / "backup", "DJI_202611201030_001_LakeX")
    with pytest.raises(ValueError, match="more than once"):
        group_flights(find_flights(tmp_path))


def test_missing_source(tmp_path):
    with pytest.raises(NotADirectoryError):
        find_flights(tmp_path / "missing")


def test_mission_without_files(source):
    (lake, _), _ = group_flights(find_flights(source))
    first, second = lake.flights
    trimmed = lake.without_files({"DJI_202611201030_001_LakeX/DJI_0002.JPG"})
    assert trimmed.mission_id == lake.mission_id
    assert [path for path, _ in trimmed.files] == [
        "DJI_202611201030_001_LakeX/DJI_0001.JPG",
        "DJI_202611201105_002_LakeX/DJI_0001.JPG",
        "DJI_202611201105_002_LakeX/sub/DJI_0003.MRK",
    ]
    assert trimmed.flights[0].size == len(b"image one")
    # The original is unchanged, and checksums are shared with it.
    assert lake.file_count == 4
    assert trimmed.flights[0].checksums is first.checksums
    assert trimmed.flights[1] is second
    assert lake.without_files(set()) is lake


def test_flight_without_images_is_left_out_with_its_other_files(source):
    (lake, _), _ = group_flights(find_flights(source))
    trimmed = lake.without_files({"DJI_202611201105_002_LakeX/DJI_0001.JPG"})
    assert [f.folder_name for f in trimmed.flights] == ["DJI_202611201030_001_LakeX"]
    assert trimmed.mission_id == lake.mission_id
    with pytest.raises(ValueError, match="Every image"):
        lake.without_files({path for path, _ in lake.files})
