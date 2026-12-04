"""Places a mission can be uploaded to.

All paths passed to a destination are relative to its root folder and use
forward slashes, e.g. ``"2026-11-20_LakeX/DJI_202611201030_001_LakeX/DJI_0001.JPG"``.
"""

from __future__ import annotations

import abc
import json
import pathlib as pl
import posixpath
import shlex
import shutil
import stat
from collections.abc import Callable
from typing import Any

from .errors import CatalogueUnavailableError, UploadError
from .manifest import parse_manifest, sha256_file

Progress = Callable[[int], object]
CATALOGUE_TIMEOUT = 60  # seconds


class Destination(abc.ABC):
    """Interface used by :func:`imageryupload.upload_mission`."""

    @abc.abstractmethod
    def describe(self, path: str = "") -> str:
        """Human-readable location, for messages."""

    @abc.abstractmethod
    def exists(self, path: str) -> bool: ...

    @abc.abstractmethod
    def makedirs(self, path: str) -> None: ...

    @abc.abstractmethod
    def file_sizes(self, directory: str) -> dict[str, int]:
        """Sizes of all files below ``directory``, keyed by path relative to it."""

    @abc.abstractmethod
    def upload(self, local_path: pl.Path, path: str, progress: Progress | None = None) -> None:
        """Copy a local file. ``progress`` receives the number of new bytes sent."""

    @abc.abstractmethod
    def write_bytes(self, path: str, data: bytes) -> None: ...

    @abc.abstractmethod
    def rename(self, source: str, target: str) -> None: ...

    @abc.abstractmethod
    def remove(self, path: str) -> None: ...

    @abc.abstractmethod
    def verify_checksums(self, directory: str, manifest_name: str) -> list[str]:
        """Check files in ``directory`` against its manifest; return failed paths."""

    def query_catalogue(self, request: dict[str, Any]) -> dict[str, Any] | None:
        """Ask the cluster catalogue which of the request's flights it already has.

        Returns the parsed response (see ``docs/catalogue-check.md``), or None if
        this destination has no catalogue to ask. Raises
        :class:`CatalogueUnavailableError` if the catalogue could not be checked.
        """
        return None

    def close(self) -> None:
        pass

    def __enter__(self):
        return self

    def __exit__(self, *exc_info) -> None:
        self.close()


class LocalDestination(Destination):
    """A folder on this computer or a mounted network drive."""

    def __init__(self, root: pl.Path | str):
        self.root = pl.Path(root)
        if not self.root.is_dir():
            raise UploadError(f"Destination folder does not exist: {self.root}")

    def _full(self, path: str) -> pl.Path:
        return self.root.joinpath(*pl.PurePosixPath(path).parts)

    def describe(self, path: str = "") -> str:
        return str(self._full(path))

    def exists(self, path: str) -> bool:
        return self._full(path).exists()

    def makedirs(self, path: str) -> None:
        self._full(path).mkdir(parents=True, exist_ok=True)

    def file_sizes(self, directory: str) -> dict[str, int]:
        base = self._full(directory)
        if not base.is_dir():
            return {}
        return {
            path.relative_to(base).as_posix(): path.stat().st_size
            for path in base.rglob("*")
            if path.is_file()
        }

    def upload(self, local_path: pl.Path, path: str, progress: Progress | None = None) -> None:
        with open(local_path, "rb") as source, open(self._full(path), "wb") as target:
            while chunk := source.read(4 * 1024 * 1024):
                target.write(chunk)
                if progress is not None:
                    progress(len(chunk))
        shutil.copystat(local_path, self._full(path))

    def write_bytes(self, path: str, data: bytes) -> None:
        self._full(path).write_bytes(data)

    def rename(self, source: str, target: str) -> None:
        if self.exists(target):
            raise UploadError(f"Cannot rename to {self.describe(target)}: it already exists.")
        self._full(source).rename(self._full(target))

    def remove(self, path: str) -> None:
        self._full(path).unlink(missing_ok=True)

    def verify_checksums(self, directory: str, manifest_name: str) -> list[str]:
        base = self._full(directory)
        expected = parse_manifest((base / manifest_name).read_text(encoding="utf-8"))
        failed = []
        for relative_path, checksum in expected.items():
            file_path = base.joinpath(*pl.PurePosixPath(relative_path).parts)
            if not file_path.is_file() or sha256_file(file_path) != checksum:
                failed.append(relative_path)
        return failed


class SFTPDestination(Destination):
    """A folder on the cluster, reached over SSH/SFTP.

    Authentication uses, in order: a running SSH agent, keys in ``~/.ssh``,
    ``key_filename``, then ``password``. The server must already be in
    ``~/.ssh/known_hosts``; unknown hosts are refused rather than trusted blindly.

    If ``catalogue_command`` is given, :meth:`query_catalogue` runs it on the
    cluster to check for flights that were uploaded before.
    """

    catalogue_command: str | None = None

    def __init__(
        self,
        host: str,
        root: str,
        *,
        username: str | None = None,
        port: int = 22,
        password: str | None = None,
        key_filename: str | None = None,
        timeout: float = 30,
        catalogue_command: str | None = None,
    ):
        import paramiko

        self.host = host
        self.catalogue_command = catalogue_command
        self.root = root.rstrip("/") or "/"
        self._client = paramiko.SSHClient()
        self._client.load_system_host_keys()
        self._client.set_missing_host_key_policy(paramiko.RejectPolicy())
        self._client.connect(
            host,
            port=port,
            username=username,
            password=password,
            key_filename=key_filename,
            timeout=timeout,
            allow_agent=True,
            look_for_keys=True,
        )
        self._sftp = self._client.open_sftp()
        try:
            is_folder = stat.S_ISDIR(self._sftp.stat(self.root).st_mode or 0)
        except FileNotFoundError:
            self.close()
            raise UploadError(
                f"Destination folder does not exist on {host}: {self.root}"
            ) from None
        if not is_folder:
            self.close()
            raise UploadError(f"Destination on {host} is not a folder: {self.root}")

    def _full(self, path: str) -> str:
        return posixpath.join(self.root, path) if path else self.root

    def describe(self, path: str = "") -> str:
        return f"{self.host}:{self._full(path)}"

    def exists(self, path: str) -> bool:
        try:
            self._sftp.stat(self._full(path))
        except FileNotFoundError:
            return False
        return True

    def makedirs(self, path: str) -> None:
        current = self.root
        for part in pl.PurePosixPath(path).parts:
            current = posixpath.join(current, part)
            try:
                self._sftp.stat(current)
            except FileNotFoundError:
                self._sftp.mkdir(current)

    def file_sizes(self, directory: str) -> dict[str, int]:
        base = self._full(directory)
        sizes: dict[str, int] = {}
        pending = [""]
        while pending:
            relative_dir = pending.pop()
            try:
                entries = self._sftp.listdir_attr(posixpath.join(base, relative_dir))
            except FileNotFoundError:
                continue
            for entry in entries:
                relative_path = posixpath.join(relative_dir, entry.filename)
                if entry.st_mode is not None and stat.S_ISDIR(entry.st_mode):
                    pending.append(relative_path)
                else:
                    sizes[relative_path] = entry.st_size
        return sizes

    def upload(self, local_path: pl.Path, path: str, progress: Progress | None = None) -> None:
        sent = 0

        def callback(transferred: int, _total: int) -> None:
            nonlocal sent
            if progress is not None:
                progress(transferred - sent)
            sent = transferred

        self._sftp.put(str(local_path), self._full(path), callback=callback, confirm=True)

    def write_bytes(self, path: str, data: bytes) -> None:
        with self._sftp.open(self._full(path), "wb") as file:
            file.write(data)

    def rename(self, source: str, target: str) -> None:
        if self.exists(target):
            raise UploadError(f"Cannot rename to {self.describe(target)}: it already exists.")
        self._sftp.rename(self._full(source), self._full(target))

    def remove(self, path: str) -> None:
        try:
            self._sftp.remove(self._full(path))
        except FileNotFoundError:
            pass

    def verify_checksums(self, directory: str, manifest_name: str) -> list[str]:
        command = (
            f"cd -- {shlex.quote(self._full(directory))} && "
            f"sha256sum --quiet --check -- {shlex.quote(manifest_name)}"
        )
        _, stdout, stderr = self._client.exec_command(command)
        output = stdout.read().decode(errors="replace")
        errors = stderr.read().decode(errors="replace")
        status = stdout.channel.recv_exit_status()
        if status == 0:
            return []
        failed = [
            line.rpartition(": FAILED")[0]
            for line in output.splitlines()
            if ": FAILED" in line
        ]
        if not failed:
            raise UploadError(
                f"Checksum verification could not run on {self.host} (exit status "
                f"{status}): {errors.strip() or output.strip()}. "
                "Try again with --verify size."
            )
        return failed

    def query_catalogue(self, request: dict[str, Any]) -> dict[str, Any] | None:
        if not self.catalogue_command:
            return None
        import paramiko

        try:
            stdin, stdout, stderr = self._client.exec_command(
                self.catalogue_command, timeout=CATALOGUE_TIMEOUT
            )
            stdin.write(json.dumps(request))
            stdin.channel.shutdown_write()
            output = stdout.read().decode(errors="replace")
            errors = stderr.read().decode(errors="replace")
            status = stdout.channel.recv_exit_status()
        except (OSError, EOFError, paramiko.SSHException) as error:
            raise CatalogueUnavailableError(
                f"could not run {self.catalogue_command!r} on {self.host}: "
                f"{error or type(error).__name__}"
            ) from None
        if status != 0:
            raise CatalogueUnavailableError(
                f"{self.catalogue_command!r} on {self.host} exited with status {status}: "
                f"{(errors.strip() or output.strip())[:500]}"
            )
        return parse_catalogue_response(output)

    def close(self) -> None:
        self._sftp.close()
        self._client.close()


def parse_catalogue_response(text: str) -> dict[str, Any]:
    """Parse and check a catalogue response; see ``docs/catalogue-check.md``."""
    try:
        response = json.loads(text)
    except ValueError:
        raise CatalogueUnavailableError(
            f"the catalogue reply is not valid JSON: {text.strip()[:200]!r}"
        ) from None
    flights = response.get("flights") if isinstance(response, dict) else None
    if not isinstance(flights, list) or not all(
        isinstance(item, dict)
        and all(isinstance(item.get(key), str) for key in ("fingerprint", "mission_code", "status"))
        for item in flights
    ):
        raise CatalogueUnavailableError(
            "the catalogue reply must be an object with a 'flights' list of objects "
            "with 'fingerprint', 'mission_code' and 'status' strings"
        )
    return response
