import json
import pathlib as pl

import pytest
from streamlit.testing.v1 import AppTest

from conftest import make_flight
from imageryupload.discovery import find_flights, group_flights
from imageryupload.gui import app, image_map

APP = str(pl.Path(app.__file__))


def dji_image(lat: float, lon: float) -> bytes:
    xmp = f'drone-dji:GpsLatitude="{lat}" drone-dji:GpsLongitude="{lon}"'
    return b"\xff\xd8" + xmp.encode() + b"\x00" * 100


@pytest.fixture
def located_source(tmp_path: pl.Path) -> pl.Path:
    root = tmp_path / "located"
    make_flight(root, "DJI_202611201030_001_LakeX", {
        "DJI_0001.JPG": dji_image(-27.5, 153.0), "DJI_0002.JPG": dji_image(-27.501, 153.001),
    })
    make_flight(root, "DJI_202611211400_002_RiverY", {"DJI_0001.JPG": dji_image(-28.0, 153.5)})
    return root


def test_effective_fields_fall_back_to_shared(source):
    missions, _ = group_flights(find_flights(source))
    mission = missions[0]
    shared = {"site": "Lake X", "purpose": "inundation", "operator": "  "}
    own = {"site": "", "operator": "J. Smith", "project": None}
    fields = app.effective_fields(mission, shared, own)
    assert fields == {
        "mission_name": "LakeX", "site": "Lake X", "purpose": "inundation", "operator": "J. Smith",
    }
    assert app.field_problems(fields) == []


def test_field_problems_and_upload_id(source):
    missions, _ = group_flights(find_flights(source))
    mission = missions[0]
    fields = {"mission_name": "LakeX", "site": "X", "purpose": "general", "operator": "J",
              "add_to_mission": "../evil"}
    assert any("not a valid mission ID" in p for p in app.field_problems(fields))
    assert any("Unknown time zone" in p
               for p in app.field_problems({**fields, "add_to_mission": None}, "Mars/Base"))
    fields["add_to_mission"] = "2026-11-01_LakeX"
    assert app.upload_id(mission, fields) == "2026-11-01_LakeX_add_202611201030"
    assert app.upload_id(mission, {}) == mission.mission_id


def test_load_details_file():
    assert app.load_details_file(b"site: Lake X\npurpose: general\n") == {
        "shared": {"site": "Lake X", "purpose": "general"}, "missions": {}, "excluded": [],
    }
    saved = b"shared:\n  operator: J\nmissions:\n  2026-11-20_LakeX:\n    site: Lake X\n"
    assert app.load_details_file(saved)["missions"] == {"2026-11-20_LakeX": {"site": "Lake X"}}
    with pytest.raises(ValueError):
        app.load_details_file(b"- a list\n")
    with pytest.raises(ValueError):
        app.load_details_file(b"upload: {}\n")
    excluded = b"excluded:\n- DJI_202611201030_001_LakeX/DJI_0001.JPG\n"
    assert app.load_details_file(excluded)["excluded"] == ["DJI_202611201030_001_LakeX/DJI_0001.JPG"]
    with pytest.raises(ValueError):
        app.load_details_file(b"excluded: DJI_0001.JPG\n")


def test_image_keys_and_problems(located_source):
    (mission, _), _ = group_flights(find_flights(located_source))
    keys = [key for key, _, _ in app.mission_images(mission)]
    assert keys == ["DJI_202611201030_001_LakeX/DJI_0001.JPG",
                    "DJI_202611201030_001_LakeX/DJI_0002.JPG"]
    assert app.image_problems(mission, {keys[0]}) == []
    assert app.image_problems(mission, set(keys)) == [
        "Every image is excluded, so there is nothing to upload."]


def run_app(source: pl.Path, tmp_path: pl.Path) -> AppTest:
    at = AppTest.from_file(APP, default_timeout=30)
    at.session_state  # noqa: B018  (creates the session before the first run)
    import sys

    argv = sys.argv
    sys.argv = [APP, "--source", str(source), "--config", str(tmp_path / "none.toml")]
    try:
        at.run()
    finally:
        sys.argv = argv
    assert not at.exception, at.exception
    return at


def test_app_shows_missions_and_map(located_source, tmp_path):
    at = run_app(located_source, tmp_path)
    assert "2 mission(s)" in at.subheader[0].value
    table = at.dataframe[0].value
    assert list(table["Mission ID"]) == ["2026-11-20_LakeX", "2026-11-21_RiverY"]
    assert list(table["Details"]) == ["3 to fix", "3 to fix"]
    assert list(table["GPS"]) == ["1/1 flights", "1/1 flights"]
    assert list(table["Images"]) == ["2", "1"]
    (component,) = at.get("bidi_component")
    data = json.loads(component.proto.json)
    assert [m["id"] for m in data["missions"]] == ["2026-11-20_LakeX", "2026-11-21_RiverY"]
    assert data["missions"][0]["images"][0][:4] == [-27.5, 153.0, 0, "DJI_0001.JPG"]
    assert data["excluded"] == []
    # The selected mission's images are listed.
    images = at.dataframe(key="images:2026-11-20_LakeX:All flights:False:0").value
    assert list(images["File"]) == ["DJI_0001.JPG", "DJI_0002.JPG"]
    assert list(images["Include"]) == [True, True]


def test_map_data_sends_only_shown_exclusions_and_a_stable_layout():
    missions = [{"id": "2026-11-20_LakeX", "colour": "#257de0", "flights": ["DJI_A"],
                 "images": [[-27.5, 153.0, 0, "DJI_0001.JPG", None]], "label": [-27.5, 153.0]}]
    data = image_map.map_data(missions, {"DJI_A/DJI_0001.JPG", "DJI_B/DJI_0009.JPG"})
    assert data["excluded"] == ["DJI_A/DJI_0001.JPG"]
    # Excluding images does not change the layout, so the map only restyles them.
    assert image_map.map_data(missions, set())["layout"] == data["layout"]


def test_map_component_bundles_leaflet():
    css, js = image_map._leaflet()
    # Leaflet is inlined, not fetched from a CDN; only tiles come from the internet.
    assert "Leaflet 1.9.4" in js and ".leaflet-container" in css
    assert "sourceMappingURL" not in js
    assert "arcgisonline.com" in image_map.BASE_MAPS["Satellite"]["url"]


def test_app_edits_shared_and_mission_details(located_source, tmp_path):
    at = run_app(located_source, tmp_path)
    at.text_input(key="field:shared:site").set_value("Lake X")
    at.selectbox(key="field:shared:purpose").set_value("inundation")
    at.text_input(key="field:shared:operator").set_value("J. Smith").run()
    assert not at.exception
    # Override the site for the selected (first) mission only.
    at.text_input(key="field:2026-11-20_LakeX:site").set_value("Lake X north").run()
    table = at.dataframe[0].value
    assert list(table["Site"]) == ["Lake X north", "Lake X"]
    assert list(table["Details"]) == ["Complete", "Complete"]

    # Values survive switching to another mission and back.
    at.selectbox(key="selected_mission").set_value("2026-11-21_RiverY").run()
    at.selectbox(key="selected_mission").set_value("2026-11-20_LakeX").run()
    assert at.text_input(key="field:2026-11-20_LakeX:site").value == "Lake X north"


def test_app_uploads_to_folder(located_source, tmp_path):
    at = run_app(located_source, tmp_path)
    at.text_input(key="field:shared:site").set_value("Lake X")
    at.selectbox(key="field:shared:purpose").set_value("inundation")
    at.text_input(key="field:shared:operator").set_value("J. Smith").run()
    at.radio(key="upload_target").set_value("Folder").run()
    target = tmp_path / "target"
    target.mkdir()
    at.text_input(key="upload_folder").set_value(str(target)).run()
    next(b for b in at.button if b.label == "Upload").click().run()
    assert not at.exception, at.exception
    assert (target / "2026-11-20_LakeX" / "READY").exists()
    assert (target / "2026-11-21_RiverY" / "mission.yaml").exists()
    assert list(at.dataframe[0].value["Upload"]) == ["Uploaded", "Uploaded"]


def test_app_leaves_excluded_images_out_of_the_upload(located_source, tmp_path):
    at = run_app(located_source, tmp_path)
    at.text_input(key="field:shared:site").set_value("Lake X")
    at.selectbox(key="field:shared:purpose").set_value("inundation")
    at.text_input(key="field:shared:operator").set_value("J. Smith").run()
    # As if DJI_0002 were clicked on the map, and RiverY's only image unticked.
    at.session_state["excluded"] = {
        "DJI_202611201030_001_LakeX/DJI_0002.JPG", "DJI_202611211400_002_RiverY/DJI_0001.JPG",
    }
    at.run()
    table = at.dataframe[0].value
    assert list(table["Images"]) == ["1 of 2", "0 of 1"]
    assert list(table["Details"]) == ["Complete", "1 to fix"]
    (component,) = at.get("bidi_component")
    assert len(json.loads(component.proto.json)["excluded"]) == 2

    at.radio(key="upload_target").set_value("Folder").run()
    target = tmp_path / "target"
    target.mkdir()
    at.text_input(key="upload_folder").set_value(str(target)).run()
    assert at.multiselect[0].options == ["2026-11-20_LakeX"]
    next(b for b in at.button if b.label == "Upload").click().run()
    assert not at.exception, at.exception
    uploaded = target / "2026-11-20_LakeX"
    assert (uploaded / "READY").exists()
    assert sorted(p.name for p in (uploaded / "DJI_202611201030_001_LakeX").iterdir()) == [
        "DJI_0001.JPG"]
    assert "file_count: 1" in (uploaded / "mission.yaml").read_text()


def test_include_all_and_exclude_all_buttons(located_source, tmp_path):
    at = run_app(located_source, tmp_path)
    next(b for b in at.button if b.label == "Exclude all shown").click().run()
    assert at.session_state["excluded"] == {
        "DJI_202611201030_001_LakeX/DJI_0001.JPG", "DJI_202611201030_001_LakeX/DJI_0002.JPG"}
    # The list is drawn again with the images unticked.
    images = at.dataframe(key="images:2026-11-20_LakeX:All flights:False:1").value
    assert list(images["Include"]) == [False, False]
    next(b for b in at.button if b.label == "Include all shown").click().run()
    assert at.session_state["excluded"] == set()
