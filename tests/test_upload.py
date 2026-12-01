import pytest
import yaml

from imageryupload.destinations import LocalDestination
from imageryupload.discovery import find_flights, group_flights
from imageryupload.errors import MissionExistsError, VerificationError
from imageryupload.manifest import parse_manifest
from imageryupload.metadata import build_mission_metadata
from imageryupload.upload import upload_mission


@pytest.fixture
def prepared(source, fields):
    missions, _ = group_flights(find_flights(source))
    mission = missions[0]
    return mission, build_mission_metadata(mission, {**fields, "mission_name": "Lake X"})


@pytest.fixture
def incoming(tmp_path):
    folder = tmp_path / "incoming"
    folder.mkdir()
    return folder


def upload(prepared, destination, **kwargs):
    mission, metadata = prepared
    return upload_mission(mission, metadata, destination, show_progress=False, log=lambda _: None, **kwargs)


@pytest.mark.parametrize("verify", ["size", "checksum", "none"])
def test_upload_creates_ready_mission(prepared, incoming, verify):
    result = upload(prepared, LocalDestination(incoming), verify=verify)
    mission_dir = incoming / "2026-11-20_LakeX"
    assert sorted(p.name for p in incoming.iterdir()) == ["2026-11-20_LakeX"]
    assert (mission_dir / "READY").read_bytes() == b""
    assert (mission_dir / "DJI_202611201105_002_LakeX" / "sub" / "DJI_0003.MRK").read_bytes() == b"rtk"
    assert yaml.safe_load((mission_dir / "mission.yaml").read_text())["site"] == "Lake X"
    manifest = parse_manifest((mission_dir / "manifest.sha256").read_text())
    assert len(manifest) == 4
    assert result.uploaded_files == 4 and result.skipped_files == 0


def test_interrupted_upload_resumes(prepared, incoming):
    class FailingDestination(LocalDestination):
        calls = 0

        def upload(self, local_path, path, progress=None):
            FailingDestination.calls += 1
            if FailingDestination.calls == 3:
                raise ConnectionError("network dropped")
            super().upload(local_path, path, progress)

    with pytest.raises(ConnectionError):
        upload(prepared, FailingDestination(incoming))
    assert (incoming / "2026-11-20_LakeX.partial").is_dir()
    assert not (incoming / "2026-11-20_LakeX").exists()

    result = upload(prepared, LocalDestination(incoming))
    assert result.skipped_files == 2 and result.uploaded_files == 2
    assert (incoming / "2026-11-20_LakeX" / "READY").exists()
    assert not (incoming / "2026-11-20_LakeX.partial").exists()


def test_resumes_when_ready_was_not_written(prepared, incoming):
    class NoReadyDestination(LocalDestination):
        def write_bytes(self, path, data):
            if path.endswith("/READY"):
                raise ConnectionError("network dropped")
            super().write_bytes(path, data)

    with pytest.raises(ConnectionError):
        upload(prepared, NoReadyDestination(incoming))
    result = upload(prepared, LocalDestination(incoming))
    assert result.skipped_files == 4
    assert (incoming / "2026-11-20_LakeX" / "READY").exists()


def test_completed_mission_is_not_uploaded_twice(prepared, incoming):
    upload(prepared, LocalDestination(incoming))
    with pytest.raises(MissionExistsError):
        upload(prepared, LocalDestination(incoming))


def test_corrupted_file_is_detected_and_removed(prepared, incoming):
    class CorruptingDestination(LocalDestination):
        def upload(self, local_path, path, progress=None):
            super().upload(local_path, path, progress)
            if path.endswith("DJI_0002.JPG"):
                self._full(path).write_bytes(b"IMAGE TWO")  # same size, wrong content

    with pytest.raises(VerificationError) as error:
        upload(prepared, CorruptingDestination(incoming), verify="checksum")
    assert error.value.failed_paths == ["DJI_202611201030_001_LakeX/DJI_0002.JPG"]
    partial = incoming / "2026-11-20_LakeX.partial"
    assert not (partial / "DJI_202611201030_001_LakeX" / "DJI_0002.JPG").exists()
    assert not (partial / "READY").exists()

    result = upload(prepared, LocalDestination(incoming), verify="checksum")
    assert result.uploaded_files == 1


def test_files_from_an_earlier_attempt_that_are_not_in_the_mission_are_removed(prepared, incoming):
    stale = incoming / "2026-11-20_LakeX.partial" / "DJI_202611190900_001_LakeX" / "old.JPG"
    stale.parent.mkdir(parents=True)
    stale.write_bytes(b"from a different grouping")
    upload(prepared, LocalDestination(incoming))
    mission_dir = incoming / "2026-11-20_LakeX"
    assert not (mission_dir / "DJI_202611190900_001_LakeX" / "old.JPG").exists()
    assert len(parse_manifest((mission_dir / "manifest.sha256").read_text())) == 4


def test_existing_mission_reports_whether_it_has_the_same_files(prepared, incoming):
    upload(prepared, LocalDestination(incoming))
    with pytest.raises(MissionExistsError) as error:
        upload(prepared, LocalDestination(incoming))
    assert error.value.same_files

    (incoming / "2026-11-20_LakeX" / "DJI_202611201030_001_LakeX" / "DJI_0001.JPG").unlink()
    with pytest.raises(MissionExistsError) as error:
        upload(prepared, LocalDestination(incoming))
    assert not error.value.same_files
    assert "rename its flight folders" in str(error.value)
