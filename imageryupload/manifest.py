"""Checksum manifests listing every file in a mission.

The manifest uses the ``sha256sum`` format, so anyone on the cluster can check a
mission with ``sha256sum --check manifest.sha256`` from inside its folder.
"""

from __future__ import annotations

import dataclasses
import hashlib
import pathlib as pl
from collections.abc import Callable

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
    """Checksum every file in the mission. ``progress`` receives bytes read."""
    return [
        ManifestEntry(
            path=relative_path,
            size=local_path.stat().st_size,
            sha256=sha256_file(local_path, progress),
            source=local_path,
        )
        for relative_path, local_path in mission.files
    ]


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
