# Copyright (C) 2026 Fobal - https://github.com/Fobal/fab-downloader
# SPDX-License-Identifier: GPL-3.0-only
"""Records of the Fab builds this tool saved, kept in the folders that hold them.

A .fabdl.json file sits in a downloaded build's folder, in an installed plugin's folder, and in
each top-level folder an asset pack added to a project's Content. Because the records live with
the files, they move with them and are gone when the files are deleted. A file holds a list,
since asset packs from one seller may share a folder.
"""

from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass, fields
from pathlib import Path

RECORD_FILE = ".fabdl.json"


@dataclass(frozen=True)
class BuildRecord:
    """Which Fab build a folder holds, so the library can show it and check it for updates."""

    asset_id: str
    namespace: str
    artifact_id: str
    title: str
    engine_version: str
    build_version: str
    platform: str
    installed_at: str  # When it was downloaded or installed; named before downloads had records.

    @classmethod
    def from_dict(cls, data: dict) -> BuildRecord:
        return cls(**{field.name: str(data[field.name]) for field in fields(cls)})


@dataclass(frozen=True)
class PlacedBuild:
    folder: Path
    record: BuildRecord


def read_records(folder: Path) -> list[BuildRecord]:
    """The records in folder: none when it has no record file, and damaged entries are left out.

    Files written before records were lists hold a single record.
    """
    try:
        data = json.loads((folder / RECORD_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    records = []
    for entry in data if isinstance(data, list) else [data]:
        try:
            records.append(BuildRecord.from_dict(entry))
        except (KeyError, TypeError):
            continue
    return records


def write_records(folder: Path, records: list[BuildRecord]) -> None:
    """Replace folder's record file. It is written under another name first, so it is never half-written."""
    path = folder / RECORD_FILE
    unfinished = path.with_name(RECORD_FILE + ".tmp")
    unfinished.write_text(json.dumps([asdict(record) for record in records], indent=2), encoding="utf-8")
    os.replace(unfinished, path)


def with_record(records: list[BuildRecord], record: BuildRecord) -> list[BuildRecord]:
    """The records with record in place of any earlier one for the same item."""
    return [*(kept for kept in records if kept.asset_id != record.asset_id), record]


def records_in_subfolders(parent: Path) -> list[PlacedBuild]:
    """The builds recorded in the folders directly inside parent."""
    try:
        folders = sorted(path for path in parent.iterdir() if path.is_dir())
    except OSError:
        return []  # The folder is gone or cannot be read; nothing in it can be shown.
    return [PlacedBuild(folder, record) for folder in folders for record in read_records(folder)]
