"""Checksum manifests listing every file in a mission.

The manifest uses the ``sha256sum`` format, so anyone on the cluster can check a
mission with ``sha256sum --check manifest.sha256`` from inside its folder.
"""

from __future__ import annotations

import dataclasses
import hashlib
import pathlib as pl
from collections.abc import Callable, Iterable

from .discovery import Mission

MANIFEST_FILE_NAME = "manifest.sha256"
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
    mission made from the same flights does not re-read the files.
    """
    entries = []
    for flight in mission.flights:
        for local_path in flight.files:
            size = local_path.stat().st_size
            checksum = flight.checksums.get(local_path)
            if checksum is None:
                checksum = flight.checksums[local_path] = sha256_file(local_path, progress)
            elif progress is not None:
                progress(size)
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
