import pytest
import yaml

from imageryupload.cli import main
from imageryupload.config import Config, load_config, save_config


@pytest.fixture(autouse=True)
def isolated_config(tmp_path, monkeypatch):
    path = tmp_path / "config.toml"
    monkeypatch.setenv("IMAGERYUPLOAD_CONFIG", str(path))
    return path


def test_scan_lists_missions_and_unnamed_flights(source, capsys):
    assert main(["scan", str(source)]) == 0
    output = capsys.readouterr().out
    assert "2026-11-20_LakeX: 2 flight(s), 4 files" in output
    assert "2026-11-21_RiverY" in output
    assert "DJI_202611211500_004" in output


def test_upload_to_folder(source, tmp_path):
    incoming = tmp_path / "incoming"
    incoming.mkdir()
    args = [
        "upload", str(source), "--to-folder", str(incoming), "--mission", "LakeX",
        "--site", "Lake X", "--purpose", "inundation", "--operator", "J. Smith",
        "--no-input", "--no-progress",
    ]
    assert main(args) == 0
    metadata = yaml.safe_load((incoming / "2026-11-20_LakeX" / "mission.yaml").read_text())
    assert metadata["mission_name"] == "LakeX"
    assert metadata["operator"] == "J. Smith"
    assert not (incoming / "2026-11-21_RiverY").exists()


def test_metadata_file_and_configured_operator(source, tmp_path, isolated_config):
    save_config(Config(operator="A. Pilot"), isolated_config)
    template = tmp_path / "template.yaml"
    template.write_text("site: Lake X\npurpose: waterbirds\nproject: Birds 2026\n")
    incoming = tmp_path / "incoming"
    incoming.mkdir()
    args = ["upload", str(source), "--to-folder", str(incoming), "--metadata", str(template),
            "--no-input", "--no-progress"]
    assert main(args) == 0
    metadata = yaml.safe_load((incoming / "2026-11-21_RiverY" / "mission.yaml").read_text())
    assert metadata["operator"] == "A. Pilot"
    assert metadata["project"] == "Birds 2026"


def test_missing_details_without_prompting_fails(source, tmp_path, capsys):
    assert main(["upload", str(source), "--to-folder", str(tmp_path), "--no-input"]) == 1
    assert "--site" in capsys.readouterr().err


def test_dry_run_uploads_nothing(source, tmp_path, capsys):
    incoming = tmp_path / "incoming"
    incoming.mkdir()
    args = ["upload", str(source), "--to-folder", str(incoming), "--site", "S",
            "--purpose", "general", "--operator", "O", "--no-input", "--dry-run"]
    assert main(args) == 0
    assert "--- mission.yaml for 2026-11-20_LakeX ---" in capsys.readouterr().out
    assert list(incoming.iterdir()) == []


def test_unknown_mission_selector(source, tmp_path, capsys):
    assert main(["upload", str(source), "--to-folder", str(tmp_path), "--mission", "Nope"]) == 1
    assert "Available missions" in capsys.readouterr().err


def test_add_to_mission_requires_single_mission(source, tmp_path, capsys):
    args = ["upload", str(source), "--to-folder", str(tmp_path), "--add-to-mission", "X"]
    assert main(args) == 1
    assert "only be used with one mission" in capsys.readouterr().err


def test_config_round_trip(isolated_config, capsys):
    assert main(["config", "--host", "waratah.example", "--username", "jsmith", "--port", "2222"]) == 0
    config = load_config(isolated_config)
    assert (config.host, config.username, config.port) == ("waratah.example", "jsmith", 2222)
    assert config.remote_root == "/mnt/load/aerial/drone_uav/Wetlands"


def test_upload_without_host_explains_setup(source, capsys):
    args = ["upload", str(source), "--site", "S", "--purpose", "general", "--operator", "O",
            "--no-input", "--mission", "LakeX"]
    assert main(args) == 1
    assert "imageryupload config --host" in capsys.readouterr().err


UPLOAD_DETAILS = ["--site", "S", "--purpose", "general", "--operator", "O",
                  "--no-input", "--no-progress"]


def test_rerun_after_interruption_skips_finished_missions_and_resumes(
    source, tmp_path, monkeypatch, capsys
):
    from imageryupload.destinations import LocalDestination

    incoming = tmp_path / "incoming"
    incoming.mkdir()
    original_upload = LocalDestination.upload

    def drop_on_second_mission(self, local_path, path, progress=None):
        if path.startswith("2026-11-21_RiverY"):
            raise ConnectionError("network dropped")
        original_upload(self, local_path, path, progress)

    monkeypatch.setattr(LocalDestination, "upload", drop_on_second_mission)
    args = ["upload", str(source), "--to-folder", str(incoming), *UPLOAD_DETAILS]
    assert main(args) == 1
    error = capsys.readouterr().err
    assert "network dropped" in error and "Run the same command again to resume" in error
    assert (incoming / "2026-11-20_LakeX" / "READY").exists()

    monkeypatch.setattr(LocalDestination, "upload", original_upload)
    assert main(args) == 0
    assert "already uploaded" in capsys.readouterr().out
    assert (incoming / "2026-11-21_RiverY" / "READY").exists()


def test_different_mission_with_same_id_is_reported_and_others_continue(
    source, tmp_path, capsys
):
    incoming = tmp_path / "incoming"
    (incoming / "2026-11-20_LakeX").mkdir(parents=True)
    (incoming / "2026-11-20_LakeX" / "READY").write_bytes(b"")
    args = ["upload", str(source), "--to-folder", str(incoming), *UPLOAD_DETAILS]
    assert main(args) == 1
    error = capsys.readouterr().err
    assert "A different mission with ID 2026-11-20_LakeX" in error
    assert "not uploaded: 2026-11-20_LakeX" in error
    assert (incoming / "2026-11-21_RiverY" / "READY").exists()


def test_add_to_mission_id_is_stable_so_reruns_resume(source, tmp_path, capsys):
    incoming = tmp_path / "incoming"
    incoming.mkdir()
    args = ["upload", str(source), "--to-folder", str(incoming), "--mission", "RiverY",
            "--add-to-mission", "2026-11-21_RiverY", *UPLOAD_DETAILS]
    assert main(args) == 0
    assert main(args) == 0
    assert "already uploaded" in capsys.readouterr().out
    assert [p.name for p in incoming.iterdir()] == ["2026-11-21_RiverY_add_202611211400"]


@pytest.mark.parametrize("mission_id", ["../escape", "a/b", "..", ""])
def test_add_to_mission_rejects_unsafe_ids(source, tmp_path, capsys, mission_id):
    args = ["upload", str(source), "--to-folder", str(tmp_path), "--mission", "RiverY",
            "--add-to-mission", mission_id, *UPLOAD_DETAILS]
    assert main(args) == 1
    assert "not a valid mission ID" in capsys.readouterr().err
