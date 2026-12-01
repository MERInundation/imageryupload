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
    """A complete mission with the same ID already exists at the destination.

    ``same_files`` is true when the existing mission holds the same files (same
    paths and sizes), meaning this mission was simply uploaded before.
    """

    def __init__(self, message: str, same_files: bool = False):
        super().__init__(message)
        self.same_files = same_files


class AlreadyCataloguedError(UploadError):
    """Some or all of a mission's flights are already in the cluster catalogue.

    ``known`` maps each flight folder found in the catalogue to the
    ``(mission_code, status)`` of the mission holding it. ``new_folders`` lists
    the mission's flight folders that are not in the catalogue.
    """

    def __init__(
        self, message: str, known: dict[str, tuple[str, str]], new_folders: list[str]
    ):
        super().__init__(message)
        self.known = known
        self.new_folders = new_folders


class CatalogueUnavailableError(ImageryUploadError):
    """The cluster catalogue could not be checked."""


class VerificationError(UploadError):
    """Uploaded files did not match the local originals."""

    def __init__(self, message: str, failed_paths: list[str]):
        super().__init__(message)
        self.failed_paths = failed_paths
