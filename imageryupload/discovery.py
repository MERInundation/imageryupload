"""Find DJI flight folders and group them into missions.

DJI drones write one folder per flight (battery), named like
``DJI_202611201030_001_LakeX``: a timestamp, a flight number and, for waypoint
missions, the mission name. Flights that share a mission name are grouped into
one mission. A repeat survey of the same waypoint mission on another day becomes
a separate mission, because flights more than ``max_gap`` apart are split.
"""

from __future__ import annotations

import collections
import dataclasses
import datetime as dt
import functools
import os
import pathlib as pl
import re
from collections.abc import Callable, Collection, Iterable, Mapping
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .destinations import Destination
    from .manifest import ManifestEntry
    from .upload import UploadResult

FLIGHT_FOLDER_PATTERN = re.compile(
    r"^DJI_(?P<timestamp>\d{14}|\d{12})_(?P<number>\d+)(?:_(?P<name>.+))?$"
)
IGNORED_FILE_NAMES = frozenset({"thumbs.db", "desktop.ini", ".ds_store"})
DEFAULT_MAX_GAP = dt.timedelta(hours=12)


def safe_name(name: str) -> str:
    """Reduce a name to characters that are safe in a folder name on any system."""
    safe = re.sub(r"[^A-Za-z0-9_-]+", "_", name).strip("_")
    return safe or "mission"


@dataclasses.dataclass(eq=False)
class Flight:
    """One flight folder exactly as written by the drone."""

    path: pl.Path
    start_time: dt.datetime
    number: int
    mission_name: str | None
    # ``{file: (size, modification time in ns, SHA-256)}``, filled in by
    # manifest.build_manifest so that files are only read once. A file whose size
    # or modification time has changed since is checksummed again.
    checksums: dict[pl.Path, tuple[int, int, str]] = dataclasses.field(
        default_factory=dict, init=False, repr=False
    )

    @classmethod
    def from_path(cls, path: pl.Path | str) -> Flight:
        path = pl.Path(path)
        match = FLIGHT_FOLDER_PATTERN.match(path.name)
        if match is None:
            raise ValueError(f"Not a DJI flight folder name: {path.name!r}")
        timestamp = match["timestamp"]
        timestamp_format = "%Y%m%d%H%M%S" if len(timestamp) == 14 else "%Y%m%d%H%M"
        try:
            start_time = dt.datetime.strptime(timestamp, timestamp_format)
        except ValueError:
            raise ValueError(
                f"Flight folder has an invalid timestamp: {path.name!r}"
            ) from None
        return cls(path, start_time, int(match["number"]), match["name"])

    @property
    def folder_name(self) -> str:
        return self.path.name

    @functools.cached_property
    def files(self) -> list[pl.Path]:
        """Every file in the flight folder, including subfolders, in a stable order."""
        return sorted(
            path
            for path in self.path.rglob("*")
            if path.is_file() and path.name.lower() not in IGNORED_FILE_NAMES
        )

    @functools.cached_property
    def size(self) -> int:
        return sum(path.stat().st_size for path in self.files)

    def with_files(self, files: Iterable[pl.Path]) -> Flight:
        """A copy of this flight containing only ``files`` (some of its own files).

        Checksums are shared with the original, so files are not read twice.
        """
        flight = Flight(self.path, self.start_time, self.number, self.mission_name)
        flight.checksums = self.checksums
        flight.__dict__["files"] = sorted(files)
        return flight


@dataclasses.dataclass(eq=False)
class Mission:
    """A group of flights that make up one survey."""

    name: str
    flights: list[Flight]
    mission_id: str = ""

    def __post_init__(self) -> None:
        if not self.flights:
            raise ValueError("A mission must contain at least one flight.")
        self.flights = sorted(self.flights, key=lambda f: (f.start_time, f.number))

        locations = collections.defaultdict(list)
        for flight in self.flights:
            locations[flight.folder_name].append(str(flight.path))
        duplicates = {name: paths for name, paths in locations.items() if len(paths) > 1}
        if duplicates:
            details = "; ".join(
                f"{name} at {', '.join(paths)}" for name, paths in duplicates.items()
            )
            raise ValueError(
                f"The same flight folder was found more than once: {details}. "
                "Remove the extra copies or upload from a folder that contains only one."
            )

        if not self.mission_id:
            self.mission_id = f"{self.start_time:%Y-%m-%d}_{safe_name(self.name)}"

    @property
    def start_time(self) -> dt.datetime:
        return self.flights[0].start_time

    @property
    def last_flight_start(self) -> dt.datetime:
        return self.flights[-1].start_time

    @property
    def files(self) -> list[tuple[str, pl.Path]]:
        """``(path relative to the mission folder, local path)`` for every file."""
        return [
            (f"{flight.folder_name}/{path.relative_to(flight.path).as_posix()}", path)
            for flight in self.flights
            for path in flight.files
        ]

    def without_files(self, excluded: Collection[str]) -> Mission:
        """A copy of the mission without the files in ``excluded``, given as
        paths relative to the mission folder (as in :attr:`files`).

        A flight left without any of its images is left out entirely, with its
        other files (such as the MRK and RTK files). The copy keeps this
        mission's ID. Raises ValueError if no flight is left.
        """
        if not excluded:
            return self
        from .location import IMAGE_SUFFIXES

        flights = []
        for flight in self.flights:
            kept = [
                path for path in flight.files
                if f"{flight.folder_name}/{path.relative_to(flight.path).as_posix()}"
                not in excluded
            ]
            had_images = any(p.suffix.lower() in IMAGE_SUFFIXES for p in flight.files)
            if had_images and not any(p.suffix.lower() in IMAGE_SUFFIXES for p in kept):
                continue
            flights.append(flight if len(kept) == len(flight.files) else flight.with_files(kept))
        if not flights:
            raise ValueError(f"Every image in mission {self.mission_id} is excluded.")
        return Mission(self.name, flights, mission_id=self.mission_id)

    @property
    def file_count(self) -> int:
        return sum(len(flight.files) for flight in self.flights)

    @property
    def size(self) -> int:
        return sum(flight.size for flight in self.flights)

    # The methods below are shortcuts to the functions in the manifest, metadata
    # and upload modules, which are imported here to avoid circular imports.

    def checksum(
        self, progress: Callable[[int], object] | None = None
    ) -> list[ManifestEntry]:
        """Checksum every file and return the manifest entries.

        Checksums are kept on the flights, so calling this again only re-reads
        files whose size or modification time has changed. ``progress`` receives
        the number of bytes read (or skipped, for files already checksummed).
        """
        from .manifest import build_manifest

        return build_manifest(self, progress)

    @property
    def uid(self) -> str:
        """The mission's UUID, derived from its files' contents: the same images
        always give the same UID. Checksums the files first if needed."""
        from .manifest import mission_uid

        return mission_uid(self.checksum())

    @property
    def fingerprints(self) -> dict[str, str]:
        """``{flight folder name: fingerprint}``, identifying each flight by its
        files' contents. Checksums the files first if needed."""
        from .manifest import flight_fingerprints

        return flight_fingerprints(self, self.checksum())

    def build_metadata(
        self,
        fields: Mapping[str, Any],
        *,
        mission_id: str | None = None,
        timezone: str | None = None,
    ) -> dict[str, Any]:
        """The contents of ``mission.yaml``; see
        :func:`imageryupload.metadata.build_mission_metadata`."""
        from .metadata import build_mission_metadata

        return build_mission_metadata(self, fields, mission_id=mission_id, timezone=timezone)

    def upload(
        self, metadata: Mapping[str, Any], destination: Destination, **options: Any
    ) -> UploadResult:
        """Upload the mission and mark it READY; see
        :func:`imageryupload.upload.upload_mission` for ``options``."""
        from .upload import upload_mission

        return upload_mission(self, metadata, destination, **options)


def find_flights(source: pl.Path | str) -> list[Flight]:
    """Find DJI flight folders in ``source`` or any of its subfolders.

    ``source`` may be a download folder, an SD card (flights inside ``DCIM``)
    or a single flight folder. Folders inside a flight folder are not searched
    for further flights.
    """
    source = pl.Path(source)
    if not source.is_dir():
        raise NotADirectoryError(f"Source folder does not exist: {source}")

    try:
        return [Flight.from_path(source)]
    except ValueError:
        pass

    flights = []
    for root, dirnames, _ in os.walk(source):
        keep_searching = []
        for dirname in sorted(dirnames):
            try:
                flights.append(Flight.from_path(pl.Path(root) / dirname))
            except ValueError:
                keep_searching.append(dirname)
        dirnames[:] = keep_searching
    return sorted(flights, key=lambda f: (f.start_time, f.number))


def group_flights(
    flights: Iterable[Flight], max_gap: dt.timedelta = DEFAULT_MAX_GAP
) -> tuple[list[Mission], list[Flight]]:
    """Group flights into missions by mission name.

    Flights with the same name are split into separate missions where
    consecutive flights start more than ``max_gap`` apart, so repeat surveys of
    the same waypoint mission stay separate.

    Returns ``(missions, unnamed_flights)``. Flights without a mission name in
    their folder name cannot be grouped and are returned separately.
    """
    flights = sorted(flights, key=lambda f: (f.start_time, f.number))
    unnamed = [flight for flight in flights if flight.mission_name is None]

    by_name: dict[str, list[Flight]] = {}
    for flight in flights:
        if flight.mission_name is not None:
            by_name.setdefault(flight.mission_name, []).append(flight)

    missions = []
    for name, named_flights in by_name.items():
        current = [named_flights[0]]
        for flight in named_flights[1:]:
            if flight.start_time - current[-1].start_time > max_gap:
                missions.append(Mission(name, current))
                current = [flight]
            else:
                current.append(flight)
        missions.append(Mission(name, current))

    _make_mission_ids_unique(missions)
    missions.sort(key=lambda m: m.start_time)
    return missions, unnamed


def _make_mission_ids_unique(missions: list[Mission]) -> None:
    """Add the start time to IDs shared by missions flown on the same day."""
    counts = collections.Counter(mission.mission_id for mission in missions)
    for mission in missions:
        if counts[mission.mission_id] > 1:
            mission.mission_id = f"{mission.mission_id}_{mission.start_time:%H%M}"

    seen: dict[str, int] = {}
    for mission in sorted(missions, key=lambda m: m.start_time):
        if mission.mission_id in seen:
            seen[mission.mission_id] += 1
            mission.mission_id = f"{mission.mission_id}_{seen[mission.mission_id]}"
        else:
            seen[mission.mission_id] = 1
