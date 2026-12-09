"""Find where a flight was flown, and so its time zone, from its images.

DJI drones record local time without a time zone, in folder names and image
metadata. The drone's clock is assumed to be right for where it flew, so the
time zone is found from the images' GPS position and applied to those times.

DJI writes the position into the XMP metadata of its JPG, DNG and TIFF images,
as ``drone-dji:GpsLatitude`` and ``drone-dji:GpsLongitude`` (spelt
``GpsLongtitude`` by some older firmware).
"""

from __future__ import annotations

import datetime as dt
import pathlib as pl
import re
import zoneinfo
from collections.abc import Iterable

IMAGE_SUFFIXES = frozenset({".jpg", ".jpeg", ".dng", ".tif", ".tiff"})
# DJI puts the XMP block near the start of the file (within the first 40 KB in
# the files seen so far), so only the start of each image is read.
_READ_SIZE = 1024 * 1024
# Images tried per flight before giving up, in case the first few have no fix.
_MAX_IMAGES_TRIED = 20
_NUMBER = rb"\s*([+-]?\d+(?:\.\d+)?)\s*"
_LATITUDE = re.compile(
    rb'drone-dji:GpsLatitude(?:="' + _NUMBER + rb'"|>' + _NUMBER + rb"<)"
)
_LONGITUDE = re.compile(
    rb'drone-dji:GpsLongt?itude(?:="' + _NUMBER + rb'"|>' + _NUMBER + rb"<)"
)


def read_image_location(
    path: pl.Path | str, read_size: int = _READ_SIZE
) -> tuple[float, float] | None:
    """``(latitude, longitude)`` from a DJI image's metadata, or None.

    Only the first ``read_size`` bytes are searched.
    """
    try:
        with open(path, "rb") as file:
            data = file.read(read_size)
    except OSError:
        return None
    latitude, longitude = _LATITUDE.search(data), _LONGITUDE.search(data)
    if latitude is None or longitude is None:
        return None
    lat = float(latitude.group(1) or latitude.group(2))
    lon = float(longitude.group(1) or longitude.group(2))
    # 0, 0 means the drone had no GPS fix when the image was taken.
    if not (-90 <= lat <= 90 and -180 <= lon <= 180) or (lat == 0 and lon == 0):
        return None
    return lat, lon


def find_location(files: Iterable[pl.Path]) -> tuple[float, float] | None:
    """Location of the first image among ``files`` that has one."""
    tried = 0
    for path in files:
        if path.suffix.lower() not in IMAGE_SUFFIXES:
            continue
        if (location := read_image_location(path)) is not None:
            return location
        tried += 1
        if tried >= _MAX_IMAGES_TRIED:
            break
    return None


def timezone_at(latitude: float, longitude: float) -> str | None:
    """IANA time zone name at a location, e.g. ``"Australia/Sydney"``."""
    import tzfpy

    return tzfpy.get_tz(longitude, latitude) or None


def get_zone(name: str) -> zoneinfo.ZoneInfo:
    """Look up an IANA time zone name, raising ValueError if it is unknown."""
    try:
        return zoneinfo.ZoneInfo(name)
    except (zoneinfo.ZoneInfoNotFoundError, ValueError):
        raise ValueError(
            f"Unknown time zone {name!r}; use a name such as Australia/Sydney "
            "or Australia/Brisbane."
        ) from None


def localise(time: dt.datetime, zone: str) -> dt.datetime:
    """Attach a time zone to a local time from the drone's clock.

    In the hour that repeats when daylight saving ends, the earlier (daylight
    saving) offset is used.
    """
    return time.replace(tzinfo=get_zone(zone))
