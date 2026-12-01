"""Exceptions raised by imageryupload."""


class ImageryUploadError(Exception):
    """Base class for errors that should be reported to the user without a traceback."""


class ConfigError(ImageryUploadError):
    """The configuration file is missing a value or is invalid."""


class MetadataError(ImageryUploadError, ValueError):
    """Mission metadata is missing or invalid."""


class UploadError(ImageryUploadError):
    """An upload could not be completed."""


class MissionExistsError(UploadError):
    """A complete mission with the same ID already exists at the destination."""


class VerificationError(UploadError):
    """Uploaded files did not match the local originals."""

    def __init__(self, message: str, failed_paths: list[str]):
        super().__init__(message)
        self.failed_paths = failed_paths
