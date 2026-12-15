"""Find where a flight was flown, and so its time zone, from its images.

DJI drones record local time without a time zone, in folder names and image
metadata. The drone's clock is assumed to be right for where it flew, so the
time zone is found from the images' GPS position and applied to those times.

DJI writes the position into the XMP metadata of its JPG, DNG and TIFF images,
as ``drone-dji:GpsLatitude`` and ``drone-dji:GpsLongitude`` (spelt
``GpsLongtitude`` by some older firmware).
"""

from __future__ import annotations

import dataclasses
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
    return _position(data)


def _position(data: bytes) -> tuple[float, float] | None:
    latitude, longitude = _LATITUDE.search(data), _LONGITUDE.search(data)
    if latitude is None or longitude is None:
        return None
    lat = float(latitude.group(1) or latitude.group(2))
    lon = float(longitude.group(1) or longitude.group(2))
    # 0, 0 means the drone had no GPS fix when the image was taken.
    if not (-90 <= lat <= 90 and -180 <= lon <= 180) or (lat == 0 and lon == 0):
        return None
    return lat, lon


@dataclasses.dataclass(frozen=True)
class ImageInfo:
    """What a DJI image's metadata says about where and how it was taken.

    Every value is None if the image does not record it.
    """

    latitude: float | None = None
    longitude: float | None = None
    # Local time from the drone's clock, without a time zone.
    time: dt.datetime | None = None
    # Metres above the take-off point, and above sea level (or the ellipsoid,
    # depending on the drone and its RTK settings).
    relative_altitude: float | None = None
    absolute_altitude: float | None = None
    # Degrees; -90 is straight down.
    gimbal_pitch: float | None = None
    gimbal_yaw: float | None = None
    # DJI's RTK status: 0 none, 16 single point, 34 float, 50 fixed.
    rtk_flag: int | None = None
    camera: str | None = None


# The first read is enough for DJI JPGs; other files may need more.
_INFO_FIRST_READ = 64 * 1024
_XMP_END = b"</x:xmpmeta>"
_XMP_NUMBERS = {
    "relative_altitude": "RelativeAltitude",
    "absolute_altitude": "AbsoluteAltitude",
    "gimbal_pitch": "GimbalPitchDegree",
    "gimbal_yaw": "GimbalYawDegree",
}
_RTK_FLAG = re.compile(rb'drone-dji:RtkFlag(?:="' + _NUMBER + rb'"|>' + _NUMBER + rb"<)")
_MODEL = re.compile(rb'tiff:Model(?:="([^"<]{1,64})"|>([^"<]{1,64})<)')
# EXIF stores times as "YYYY:MM:DD HH:MM:SS"; DJI writes the capture time.
_EXIF_TIME = re.compile(rb"(\d{4}):(\d\d):(\d\d) (\d\d):(\d\d):(\d\d)\x00")
_XMP_TIME = re.compile(rb'xmp:CreateDate(?:="|>)(\d{4})-(\d\d)-(\d\d)T(\d\d):(\d\d):(\d\d)')


def _xmp_number(data: bytes, name: str) -> float | None:
    match = re.search(
        rb"drone-dji:" + name.encode() + rb'(?:="' + _NUMBER + rb'"|>' + _NUMBER + rb"<)", data
    )
    return float(match.group(1) or match.group(2)) if match else None


def _capture_time(data: bytes) -> dt.datetime | None:
    for pattern in (_EXIF_TIME, _XMP_TIME):
        if match := pattern.search(data):
            try:
                return dt.datetime(*(int(part) for part in match.groups()))
            except ValueError:
                continue
    return None


def read_image_info(path: pl.Path | str, read_size: int = _READ_SIZE) -> ImageInfo:
    """Position, time, altitude and camera angles from a DJI image's metadata.

    Reads the start of the file, and more of it (up to ``read_size`` bytes)
    only if the XMP block is not complete in the first part.
    """
    try:
        with open(path, "rb") as file:
            data = file.read(min(_INFO_FIRST_READ, read_size))
            if _XMP_END not in data and len(data) == _INFO_FIRST_READ:
                data += file.read(read_size - len(data))
    except OSError:
        return ImageInfo()
    position = _position(data)
    rtk = _RTK_FLAG.search(data)
    model = _MODEL.search(data)
    return ImageInfo(
        latitude=position[0] if position else None,
        longitude=position[1] if position else None,
        time=_capture_time(data),
        **{field: _xmp_number(data, name) for field, name in _XMP_NUMBERS.items()},
        rtk_flag=int(float(rtk.group(1) or rtk.group(2))) if rtk else None,
        camera=(model.group(1) or model.group(2)).decode("ascii", "replace").strip()
        if model else None,
    )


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
