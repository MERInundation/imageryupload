"""The check against the cluster catalogue for flights that were uploaded before."""

import hashlib
import json
import uuid

import pytest
import yaml

from imageryupload import manifest
from imageryupload.cli import main
from imageryupload.destinations import LocalDestination, parse_catalogue_response
from imageryupload.discovery import find_flights, group_flights
from imageryupload.errors import AlreadyCataloguedError, CatalogueUnavailableError
from imageryupload.manifest import build_manifest, flight_fingerprint, flight_fingerprints
from imageryupload.metadata import build_mission_metadata
from imageryupload.upload import upload_mission
from test_sftp import FakeClient, make_destination


class CatalogueDestination(LocalDestination):
    """A folder destination with a fake catalogue that knows some flight folders."""

    def __init__(self, root, known=None, status="ingested", code="20261120_lakex_01",
                 error=None):
        super().__init__(root)
        self.known, self.status, self.code, self.error = known or set(), status, code, error
        self.requests = []

    def query_catalogue(self, request):
        self.requests.append(request)
        if self.error:
            raise self.error
        return {"flights": [
            {"fingerprint": f["fingerprint"], "mission_code": self.code, "status": self.status}
            for f in request["flights"] if f["folder"] in self.known
        ]}


FLIGHT_1 = "DJI_202611201030_001_LakeX"
FLIGHT_2 = "DJI_202611201105_002_LakeX"


@pytest.fixture
def prepared(source, fields):
    mission = group_flights(find_flights(source))[0][0]
    return mission, build_mission_metadata(mission, {**fields, "mission_name": "Lake X"})


@pytest.fixture
def incoming(tmp_path):
    folder = tmp_path / "incoming"
    folder.mkdir()
    return folder


def upload(prepared, destination, logs=None, **kwargs):
    mission, metadata = prepared
    log = logs.append if logs is not None else (lambda _: None)
    return upload_mission(mission, metadata, destination, show_progress=False, log=log, **kwargs)


# --- fingerprints and metadata ---------------------------------------------------


def test_fingerprint_definition():
    checksums = ["BB" * 32, "aa" * 32]
    expected = hashlib.sha256(f"{'aa' * 32}\n{'bb' * 32}\n".encode()).hexdigest()
    assert flight_fingerprint(checksums) == expected


def test_fingerprint_ignores_file_names(tmp_path):
    from conftest import make_flight

    make_flight(tmp_path / "a", "DJI_202611201030_001_LakeX", {"x.JPG": b"1", "y.JPG": b"2"})
    make_flight(tmp_path / "b", "DJI_202611201030_001_Other", {"p.JPG": b"2", "q.JPG": b"1"})
    (mission_a,), _ = group_flights(find_flights(tmp_path / "a"))
    (mission_b,), _ = group_flights(find_flights(tmp_path / "b"))
    fingerprint_a = flight_fingerprints(mission_a, build_manifest(mission_a))
    fingerprint_b = flight_fingerprints(mission_b, build_manifest(mission_b))
    assert list(fingerprint_a.values()) == list(fingerprint_b.values())


def test_checksums_are_only_computed_once(prepared, monkeypatch):
    mission, _ = prepared
    first = build_manifest(mission)
    calls = []
    monkeypatch.setattr(manifest, "sha256_file", lambda *a, **k: calls.append(a))
    assert build_manifest(mission) == first
    assert calls == []


def test_changed_file_is_checksummed_again(prepared):
    mission, _ = prepared
    first = mission.checksum()
    path = first[0].source
    path.write_bytes(b"edited image, longer than before")
    second = mission.checksum()
    assert second[0].sha256 == hashlib.sha256(path.read_bytes()).hexdigest()
    assert second[0].size == path.stat().st_size
    assert second[1:] == first[1:]


def test_mission_methods_match_functions(prepared, incoming, fields):
    mission, _ = prepared
    entries = build_manifest(mission)
    assert mission.checksum() == entries
    assert mission.uid == manifest.mission_uid(entries)
    assert mission.fingerprints == flight_fingerprints(mission, entries)

    metadata = mission.build_metadata({**fields, "mission_name": "Lake X"},
                                      timezone="Australia/Sydney")
    assert metadata["upload"]["timezone"] == "Australia/Sydney"
    assert metadata["upload"]["mission_uid"] is None
    result = mission.upload(metadata, LocalDestination(incoming), show_progress=False,
                            log=lambda _: None)
    written = yaml.safe_load((incoming / result.mission_id / "mission.yaml").read_text())
    assert written["upload"]["mission_uid"] == mission.uid


def test_mission_yaml_has_uid_and_fingerprints(prepared, incoming):
    mission, metadata = prepared
    upload(prepared, LocalDestination(incoming))
    written = yaml.safe_load((incoming / "2026-11-20_LakeX" / "mission.yaml").read_text())
    uuid.UUID(written["upload"]["mission_uid"])
    expected = flight_fingerprints(mission, build_manifest(mission))
    assert {f["folder"]: f["fingerprint"] for f in written["upload"]["flights"]} == expected


def uploaded_uid(source, destination_root, fields):
    """Package and upload the mission in ``source``; return its written mission_uid."""
    (mission,), _ = group_flights(find_flights(source))
    metadata = build_mission_metadata(mission, {**fields, "mission_name": "Lake X"})
    destination_root.mkdir()
    upload((mission, metadata), LocalDestination(destination_root))
    written = destination_root / metadata["upload"]["mission_id"] / "mission.yaml"
    return yaml.safe_load(written.read_text())["upload"]["mission_uid"]


def test_mission_uid_depends_only_on_file_contents(tmp_path, fields):
    from conftest import make_flight

    # Same images, under different file and folder names: same UID.
    make_flight(tmp_path / "a", "DJI_202611201030_001_LakeX", {"x.JPG": b"1", "y.JPG": b"2"})
    make_flight(tmp_path / "b", "DJI_202611201030_001_Other", {"p.JPG": b"2", "q.JPG": b"1"})
    # One image different: different UID.
    make_flight(tmp_path / "c", "DJI_202611201030_001_LakeX", {"x.JPG": b"1", "y.JPG": b"3"})
    uid_a = uploaded_uid(tmp_path / "a", tmp_path / "out_a", fields)
    uid_a_again = uploaded_uid(tmp_path / "a", tmp_path / "out_a_again", fields)
    uid_b = uploaded_uid(tmp_path / "b", tmp_path / "out_b", fields)
    uid_c = uploaded_uid(tmp_path / "c", tmp_path / "out_c", fields)
    assert uid_a == uid_a_again == uid_b
    assert uid_c != uid_a


def test_mission_uid_definition(prepared):
    mission, _ = prepared
    entries = build_manifest(mission)
    fingerprint = flight_fingerprint(entry.sha256 for entry in entries)
    expected = uuid.uuid5(uuid.UUID("1167ee14-50dc-4354-b97c-c8af9f3efc8b"), fingerprint)
    assert manifest.mission_uid(entries) == str(expected)
    assert expected.version == 5


# --- outcomes of the check -------------------------------------------------------


def test_new_flights_are_uploaded_and_request_is_complete(prepared, incoming):
    mission, metadata = prepared
    destination = CatalogueDestination(incoming)
    upload(prepared, destination)
    assert (incoming / "2026-11-20_LakeX" / "READY").exists()
    (request,) = destination.requests
    assert request["version"] == 1
    written = yaml.safe_load((incoming / "2026-11-20_LakeX" / "mission.yaml").read_text())
    assert request["mission_uid"] == written["upload"]["mission_uid"]
    assert request["mission_uid"] == manifest.mission_uid(build_manifest(mission))
    assert [f["folder"] for f in request["flights"]] == [FLIGHT_1, FLIGHT_2]


def test_mission_already_in_catalogue_is_not_uploaded(prepared, incoming):
    destination = CatalogueDestination(incoming, known={FLIGHT_1, FLIGHT_2})
    with pytest.raises(AlreadyCataloguedError) as error:
        upload(prepared, destination)
    assert error.value.new_folders == []
    assert error.value.known[FLIGHT_1] == ("20261120_lakex_01", "ingested")
    assert "All flights" in str(error.value)
    assert list(incoming.iterdir()) == []


def test_partly_catalogued_mission_lists_new_flights(prepared, incoming):
    destination = CatalogueDestination(incoming, known={FLIGHT_1})
    with pytest.raises(AlreadyCataloguedError) as error:
        upload(prepared, destination)
    assert error.value.new_folders == [FLIGHT_2]
    assert "1 of 2 flights" in str(error.value)


def test_flights_from_rejected_missions_can_be_uploaded_again(prepared, incoming):
    logs = []
    destination = CatalogueDestination(incoming, known={FLIGHT_1, FLIGHT_2}, status="rejected")
    upload(prepared, destination, logs)
    assert (incoming / "2026-11-20_LakeX" / "READY").exists()
    assert any("rejected; uploading it again" in line for line in logs)


def test_unavailable_catalogue_gives_warning_and_uploads(prepared, incoming):
    logs = []
    destination = CatalogueDestination(incoming, error=CatalogueUnavailableError("db down"))
    upload(prepared, destination, logs)
    assert (incoming / "2026-11-20_LakeX" / "READY").exists()
    assert any("Warning" in line and "db down" in line for line in logs)


def test_check_can_be_skipped(prepared, incoming):
    destination = CatalogueDestination(incoming, known={FLIGHT_1, FLIGHT_2})
    upload(prepared, destination, check_catalogue=False)
    assert destination.requests == []
    assert (incoming / "2026-11-20_LakeX" / "READY").exists()


@pytest.mark.parametrize("reply", [
    "not json",
    "[]",
    '{"flights": [{"fingerprint": "x"}]}',
    '{"flights": "none"}',
])
def test_malformed_catalogue_reply(reply):
    with pytest.raises(CatalogueUnavailableError):
        parse_catalogue_response(reply)


# --- over SSH --------------------------------------------------------------------


def test_sftp_query_sends_request_and_parses_reply(tmp_path):
    reply = {"flights": [{"fingerprint": "f1", "mission_code": "m", "status": "ingested"}]}
    client = FakeClient(stdout=json.dumps(reply).encode())
    destination = make_destination(tmp_path, client)
    destination.catalogue_command = "drone-catalogue check"
    request = {"version": 1, "mission_uid": "u", "flights": [{"folder": "a", "fingerprint": "f1"}]}
    assert destination.query_catalogue(request) == reply
    assert client.commands == ["drone-catalogue check"]
    assert json.loads(client.stdin_data) == request


def test_sftp_query_failure_is_reported(tmp_path):
    client = FakeClient(stderr=b"drone-catalogue: command not found", status=127)
    destination = make_destination(tmp_path, client)
    destination.catalogue_command = "drone-catalogue check"
    with pytest.raises(CatalogueUnavailableError, match="command not found"):
        destination.query_catalogue({"flights": []})


def test_sftp_without_catalogue_command_skips_check(tmp_path):
    destination = make_destination(tmp_path)
    assert destination.query_catalogue({"flights": []}) is None


# --- command line ----------------------------------------------------------------


@pytest.fixture(autouse=True)
def isolated_config(tmp_path, monkeypatch):
    path = tmp_path / "config.toml"
    monkeypatch.setenv("IMAGERYUPLOAD_CONFIG", str(path))
    return path


def fake_catalogue(monkeypatch, known, code="20261120_lakex_01"):
    def query(self, request):
        return {"flights": [
            {"fingerprint": f["fingerprint"], "mission_code": code, "status": "ingested"}
            for f in request["flights"] if f["folder"] in known
        ]}

    monkeypatch.setattr(LocalDestination, "query_catalogue", query)


def cli_args(source, incoming, *extra):
    return ["upload", str(source), "--to-folder", str(incoming), "--mission", "LakeX",
            "--site", "S", "--purpose", "general", "--operator", "O", "--no-progress", *extra]


def test_cli_skips_mission_already_in_catalogue(source, incoming, monkeypatch, capsys):
    fake_catalogue(monkeypatch, {FLIGHT_1, FLIGHT_2})
    assert main(cli_args(source, incoming, "--no-input")) == 0
    assert "Skipping 2026-11-20_LakeX" in capsys.readouterr().out
    assert list(incoming.iterdir()) == []


def test_cli_partly_catalogued_without_input_explains(source, incoming, monkeypatch, capsys):
    fake_catalogue(monkeypatch, {FLIGHT_1})
    assert main(cli_args(source, incoming, "--no-input")) == 1
    error = capsys.readouterr().err
    assert "--add-to-mission 20261120_lakex_01" in error
    assert list(incoming.iterdir()) == []


def test_cli_uploads_only_new_flights_when_asked(source, incoming, monkeypatch, capsys):
    fake_catalogue(monkeypatch, {FLIGHT_1})
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    monkeypatch.setattr("builtins.input", lambda prompt: "y")
    assert main(cli_args(source, incoming)) == 0
    addition = incoming / "20261120_lakex_01_add_202611201105"
    assert (addition / "READY").exists()
    assert (addition / FLIGHT_2).is_dir() and not (addition / FLIGHT_1).exists()
    metadata = yaml.safe_load((addition / "mission.yaml").read_text())
    assert metadata["add_to_mission"] == "20261120_lakex_01"
    assert metadata["upload"]["flight_count"] == 1


def test_cli_declining_new_flights_skips_mission(source, incoming, monkeypatch, capsys):
    fake_catalogue(monkeypatch, {FLIGHT_1})
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    monkeypatch.setattr("builtins.input", lambda prompt: "n")
    assert main(cli_args(source, incoming)) == 0
    assert "Skipping 2026-11-20_LakeX" in capsys.readouterr().out
    assert list(incoming.iterdir()) == []


def test_cli_unsafe_mission_code_from_catalogue_is_not_used(source, incoming, monkeypatch, capsys):
    fake_catalogue(monkeypatch, {FLIGHT_1}, code="../escape")
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    monkeypatch.setattr("builtins.input", lambda prompt: pytest.fail("should not ask"))
    assert main(cli_args(source, incoming)) == 1
    assert "Move the new flights" in capsys.readouterr().err
    assert list(incoming.iterdir()) == []


def test_cli_skip_catalogue_check(source, incoming, monkeypatch):
    fake_catalogue(monkeypatch, {FLIGHT_1, FLIGHT_2})
    assert main(cli_args(source, incoming, "--no-input", "--skip-catalogue-check")) == 0
    assert (incoming / "2026-11-20_LakeX" / "READY").exists()


def test_config_catalogue_command_set_and_cleared(isolated_config):
    from imageryupload.config import load_config

    assert main(["config", "--catalogue-command", "drone-catalogue check"]) == 0
    assert load_config(isolated_config).catalogue_command == "drone-catalogue check"
    assert main(["config", "--catalogue-command", ""]) == 0
    assert load_config(isolated_config).catalogue_command is None
