"""Package drone imagery missions and upload them to the cluster incoming folder."""

__version__ = "0.1.0"

from .destinations import Destination, LocalDestination, SFTPDestination
from .discovery import Flight, Mission, find_flights, group_flights
from .errors import (
    AlreadyCataloguedError,
    CatalogueUnavailableError,
    ConfigError,
    ImageryUploadError,
    MetadataError,
    MissionExistsError,
    UploadError,
    VerificationError,
)
from .metadata import PURPOSES, build_mission_metadata
from .upload import UploadResult, upload_mission

__all__ = [
    "PURPOSES",
    "AlreadyCataloguedError",
    "CatalogueUnavailableError",
    "ConfigError",
    "Destination",
    "Flight",
    "ImageryUploadError",
    "LocalDestination",
    "MetadataError",
    "Mission",
    "MissionExistsError",
    "SFTPDestination",
    "UploadError",
    "UploadResult",
    "VerificationError",
    "build_mission_metadata",
    "find_flights",
    "group_flights",
    "upload_mission",
]
