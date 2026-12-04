"""Checksum manifests listing every file in a mission.

The manifest uses the ``sha256sum`` format, so anyone on the cluster can check a
mission with ``sha256sum --check manifest.sha256`` from inside its folder.
"""

from __future__ import annotations

import dataclasses
import hashlib
import pathlib as pl
import uuid
from collections.abc import Callable, Iterable

from .discovery import Mission

MANIFEST_FILE_NAME = "manifest.sha256"
# Fixed namespace for mission UIDs. Never change it: every mission's UID would change.
MISSION_UID_NAMESPACE = uuid.UUID("1167ee14-50dc-4354-b97c-c8af9f3efc8b")
_CHUNK_SIZE = 4 * 1024 * 1024


@dataclasses.dataclass(frozen=True)
class ManifestEntry:
    path: str  # relative to the mission folder, with forward slashes
    size: int
    sha256: str
    source: pl.Path | None = dataclasses.field(default=None, compare=False)


def sha256_file(
    path: pl.Path | str, progress: Callable[[int], object] | None = None
) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as file:
        while chunk := file.read(_CHUNK_SIZE):
            digest.update(chunk)
            if progress is not None:
                progress(len(chunk))
    return digest.hexdigest()


def build_manifest(
    mission: Mission, progress: Callable[[int], object] | None = None
) -> list[ManifestEntry]:
    """Checksum every file in the mission. ``progress`` receives bytes read.

    Checksums are cached on each flight, so building a manifest again for a
    mission made from the same flights only re-reads files whose size or
    modification time has changed.
    """
    entries = []
    for flight in mission.flights:
        for local_path in flight.files:
            stat = local_path.stat()
            size = stat.st_size
            cached = flight.checksums.get(local_path)
            if cached is not None and cached[:2] == (size, stat.st_mtime_ns):
                checksum = cached[2]
                if progress is not None:
                    progress(size)
            else:
                checksum = sha256_file(local_path, progress)
                flight.checksums[local_path] = (size, stat.st_mtime_ns, checksum)
            entries.append(
                ManifestEntry(
                    path=f"{flight.folder_name}/{local_path.relative_to(flight.path).as_posix()}",
                    size=size,
                    sha256=checksum,
                    source=local_path,
                )
            )
    return entries


def flight_fingerprint(checksums: Iterable[str]) -> str:
    """Identify a flight folder by its contents.

    The fingerprint is the SHA-256 of the folder's file checksums (lower-case
    hex), sorted, each followed by a newline. File names do not affect it, so a
    folder copied or renamed elsewhere has the same fingerprint. The cluster
    must compute it the same way from its own records; see
    ``docs/catalogue-check.md``.
    """
    text = "".join(f"{checksum.lower()}\n" for checksum in sorted(c.lower() for c in checksums))
    return hashlib.sha256(text.encode("ascii")).hexdigest()


def mission_fingerprint(entries: Iterable[ManifestEntry]) -> str:
    """Identify a mission by its contents: the fingerprint of all its files together.

    Like :func:`flight_fingerprint`, it depends only on the files' contents, so
    the same images give the same fingerprint however they are named or grouped.
    """
    return flight_fingerprint(entry.sha256 for entry in entries)


def mission_uid(entries: Iterable[ManifestEntry]) -> str:
    """The mission's UUID, derived from its contents: the same files always give
    the same UUID, and different files a different one.

    It is a version 5 (name-based) UUID of :func:`mission_fingerprint` in
    :data:`MISSION_UID_NAMESPACE`; see ``docs/catalogue-check.md``.
    """
    return str(uuid.uuid5(MISSION_UID_NAMESPACE, mission_fingerprint(entries)))


def flight_fingerprints(mission: Mission, entries: list[ManifestEntry]) -> dict[str, str]:
    """``{flight folder name: fingerprint}`` for every flight in the mission."""
    by_folder: dict[str, list[str]] = {flight.folder_name: [] for flight in mission.flights}
    for entry in entries:
        by_folder[entry.path.split("/", 1)[0]].append(entry.sha256)
    return {folder: flight_fingerprint(checksums) for folder, checksums in by_folder.items()}


def format_manifest(entries: list[ManifestEntry]) -> str:
    return "".join(f"{entry.sha256}  {entry.path}\n" for entry in entries)


def parse_manifest(text: str) -> dict[str, str]:
    """Return ``{relative path: sha256}`` from manifest text."""
    checksums = {}
    for line in text.splitlines():
        if line.strip():
            checksum, _, path = line.partition("  ")
            checksums[path] = checksum
    return checksums
