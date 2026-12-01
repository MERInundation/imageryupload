"""Exercise SFTPDestination against a fake SFTP server backed by a local folder."""

import io
import os
import pathlib as pl
import shutil

import paramiko
import pytest

from imageryupload.destinations import SFTPDestination
from imageryupload.discovery import find_flights, group_flights
from imageryupload.errors import UploadError
from imageryupload.metadata import build_mission_metadata
from imageryupload.upload import upload_mission


class FakeSFTP:
    def __init__(self, root: pl.Path):
        self.root = root

    def _local(self, path: str) -> pl.Path:
        return self.root / path.lstrip("/")

    def _require(self, path: str) -> pl.Path:
        local = self._local(path)
        if not local.exists():
            raise FileNotFoundError(2, "No such file", path)
        return local

    def stat(self, path):
        return paramiko.SFTPAttributes.from_stat(os.stat(self._require(path)))

    def mkdir(self, path):
        self._local(path).mkdir()

    def listdir_attr(self, path):
        return [
            paramiko.SFTPAttributes.from_stat(os.stat(child), child.name)
            for child in self._require(path).iterdir()
        ]

    def put(self, local, remote, callback=None, confirm=True):
        shutil.copyfile(local, self._local(remote))
        size = os.path.getsize(local)
        if callback:
            callback(size // 2, size)
            callback(size, size)

    def open(self, path, mode):
        return open(self._local(path), mode)

    def rename(self, source, target):
        self._require(source).rename(self._local(target))

    def remove(self, path):
        self._require(path).unlink()

    def close(self):
        pass


class FakeChannel:
    def __init__(self, status):
        self.status = status

    def recv_exit_status(self):
        return self.status


class FakeStream(io.BytesIO):
    def __init__(self, data: bytes, status: int = 0):
        super().__init__(data)
        self.channel = FakeChannel(status)


class FakeStdin:
    def __init__(self, client):
        self.client = client
        self.channel = self

    def write(self, data):
        self.client.stdin_data += data

    def shutdown_write(self):
        pass


class FakeClient:
    def __init__(self, stdout=b"", stderr=b"", status=0):
        self.result = (stdout, stderr, status)
        self.commands = []
        self.stdin_data = ""

    def exec_command(self, command, timeout=None):
        self.commands.append(command)
        stdout, stderr, status = self.result
        return FakeStdin(self), FakeStream(stdout, status), FakeStream(stderr)

    def close(self):
        pass


def make_destination(tmp_path, client=None) -> SFTPDestination:
    (tmp_path / "remote" / "incoming").mkdir(parents=True)
    destination = SFTPDestination.__new__(SFTPDestination)
    destination.host = "cluster"
    destination.root = "/incoming"
    destination._sftp = FakeSFTP(tmp_path / "remote")
    destination._client = client or FakeClient()
    return destination


def test_sftp_upload_end_to_end(source, fields, tmp_path):
    destination = make_destination(tmp_path)
    mission = group_flights(find_flights(source))[0][0]
    metadata = build_mission_metadata(mission, {**fields, "mission_name": "Lake X"})
    progress = []

    original_upload = destination.upload

    def tracking_upload(local_path, path, progress=None, _seen=progress):
        original_upload(local_path, path, lambda n: (_seen.append(n), progress(n)))

    destination.upload = tracking_upload
    result = upload_mission(mission, metadata, destination, show_progress=False, log=lambda _: None)

    mission_dir = tmp_path / "remote" / "incoming" / "2026-11-20_LakeX"
    assert result.location == "cluster:/incoming/2026-11-20_LakeX"
    assert (mission_dir / "READY").exists()
    assert (mission_dir / "DJI_202611201105_002_LakeX" / "sub" / "DJI_0003.MRK").exists()
    assert sum(progress) == mission.size
    assert destination.file_sizes("2026-11-20_LakeX")["DJI_202611201105_002_LakeX/sub/DJI_0003.MRK"] == 3


def test_sftp_verify_parses_failures(tmp_path):
    client = FakeClient(stdout=b"a/DJI_0001.JPG: FAILED\nb/c.JPG: FAILED open or read\n", status=1)
    destination = make_destination(tmp_path, client)
    assert destination.verify_checksums("2026-11-20_Lake X", "manifest.sha256") == [
        "a/DJI_0001.JPG", "b/c.JPG"
    ]
    assert client.commands == [
        "cd -- '/incoming/2026-11-20_Lake X' && sha256sum --quiet --check -- manifest.sha256"
    ]


def test_sftp_verify_reports_when_check_cannot_run(tmp_path):
    client = FakeClient(stderr=b"sha256sum: command not found", status=127)
    destination = make_destination(tmp_path, client)
    with pytest.raises(UploadError, match="command not found"):
        destination.verify_checksums("x", "manifest.sha256")
