"""Per-user settings, stored in a small TOML file.

The file lives at ``%APPDATA%\\imageryupload\\config.toml`` on Windows and
``~/.config/imageryupload/config.toml`` elsewhere. Set the environment variable
``IMAGERYUPLOAD_CONFIG`` to use another file.
"""

from __future__ import annotations

import dataclasses
import json
import os
import pathlib as pl
import tomllib

from .errors import ConfigError

DEFAULT_REMOTE_ROOT = "/mnt/load/aerial/drone_uav/Wetlands"


@dataclasses.dataclass
class Config:
    host: str | None = None
    port: int = 22
    username: str | None = None
    remote_root: str = DEFAULT_REMOTE_ROOT
    key_filename: str | None = None
    operator: str | None = None
    # Command run on the cluster to check for earlier uploads; see
    # docs/catalogue-check.md. No check is made if it is not set.
    catalogue_command: str | None = None


def default_config_path() -> pl.Path:
    if override := os.environ.get("IMAGERYUPLOAD_CONFIG"):
        return pl.Path(override)
    if os.name == "nt" and (appdata := os.environ.get("APPDATA")):
        base = pl.Path(appdata)
    else:
        base = pl.Path(os.environ.get("XDG_CONFIG_HOME", pl.Path.home() / ".config"))
    return base / "imageryupload" / "config.toml"


def load_config(path: pl.Path | str | None = None) -> Config:
    path = pl.Path(path) if path is not None else default_config_path()
    if not path.exists():
        return Config()
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except tomllib.TOMLDecodeError as error:
        raise ConfigError(f"Configuration file {path} is invalid: {error}") from None

    known = {field.name: field.type for field in dataclasses.fields(Config)}
    unknown = sorted(set(data) - set(known))
    if unknown:
        raise ConfigError(
            f"Unknown setting(s) in {path}: {', '.join(unknown)}. "
            f"Valid settings: {', '.join(known)}."
        )
    if "port" in data and not isinstance(data["port"], int):
        raise ConfigError(f"'port' in {path} must be a whole number.")
    return Config(**data)


def save_config(config: Config, path: pl.Path | str | None = None) -> pl.Path:
    """Save the given configuration to the specified path.

    If no path is provided, the default configuration path is used.

    Returns the path to which the configuration was saved.
    """
    path = pl.Path(path) if path is not None else default_config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = []
    for field in dataclasses.fields(config):
        value = getattr(config, field.name)
        if value is None:
            continue
        # JSON string escaping is valid TOML basic-string syntax.
        lines.append(f"{field.name} = {json.dumps(value) if isinstance(value, str) else value}")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path
