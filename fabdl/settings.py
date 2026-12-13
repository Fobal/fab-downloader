# Copyright (C) 2026 Fobal - https://github.com/Fobal/fab-downloader
# SPDX-License-Identifier: GPL-3.0-only
"""Choices remembered between runs."""

from __future__ import annotations

import json
import os
import sys
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path


def _config_dir() -> Path:
    """%APPDATA% on Windows, ~/Library/Application Support on macOS, otherwise the XDG config
    folder (~/.config by default)."""
    if sys.platform == "win32":
        return Path(os.environ.get("APPDATA") or Path.home())
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support"
    xdg = os.environ.get("XDG_CONFIG_HOME") or ""
    return Path(xdg) if os.path.isabs(xdg) else Path.home() / ".config"  # XDG says to ignore relative paths.


APP_DATA = _config_dir() / "fab-downloader"
SETTINGS_PATH = APP_DATA / "settings.json"


@dataclass
class Settings:
    destination: str = "folder"  # "folder", "project" or "engine": where the window saves builds.
    project: str = ""
    engine_dir: str = ""  # Root folder of the engine chosen for Install to engine.
    custom_engines: list[str] = field(default_factory=list)  # Engine folders added with the ... button.
    download_folder: str = ""
    engine_version: str = ""
    sort_column: str = "title"  # The library list's sort, and the heading clicked for it.
    sort_descending: bool = False
    column_widths: dict[str, int] = field(default_factory=dict)  # Set by dragging or double-clicking, at 96 dpi.
    hidden_columns: list[str] = field(default_factory=list)  # Hidden with the headings' right-click menu.

    @classmethod
    def load(cls, path: Path = SETTINGS_PATH) -> Settings:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return cls()
        if not isinstance(data, dict):
            return cls()
        defaults = cls()
        values = {}
        for f in fields(cls):
            value = data.get(f.name)
            if _valid(value, getattr(defaults, f.name)):
                values[f.name] = value
        return cls(**values)

    def save(self, path: Path = SETTINGS_PATH) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(asdict(self), indent=2), encoding="utf-8")


def _valid(value: object, default: object) -> bool:
    """Whether a loaded value has the default's type: str, bool, list of str or dict of str to int."""
    if isinstance(default, list):
        return isinstance(value, list) and all(isinstance(v, str) for v in value)
    if isinstance(default, dict):
        return isinstance(value, dict) and all(
            isinstance(v, int) and not isinstance(v, bool) and v > 0 for v in value.values()
        )
    return type(value) is type(default)
