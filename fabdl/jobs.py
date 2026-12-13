# Copyright (C) 2026 Fobal - https://github.com/Fobal/fab-downloader
# SPDX-License-Identifier: GPL-3.0-only
"""A queue of downloads and installs that run one at a time.

Each build already downloads its chunks in parallel, so running several items side by side
would not be faster. The queue holds no Tk widgets, so its rules can be tested on their own;
the window only shows it.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Hashable

QUEUED, RUNNING, DONE, FAILED, CANCELLED = "queued", "running", "done", "failed", "cancelled"
_STATE_TEXT = {QUEUED: "Queued", DONE: "Done", FAILED: "Failed", CANCELLED: "Cancelled"}


@dataclass(eq=False)
class Job:
    asset_id: str
    title: str
    engine: str
    key: Hashable  # Two jobs with the same key would write to the same place.
    place: Path  # The folder, project or engine the job saves into, for Open folder.
    work: Callable[[Any, dict[str, Any]], Any]  # On the worker thread: (session, progress callbacks).
    on_done: Callable[[Any], list[str]]  # On the main thread, with what work returned. Returns the job's notes.
    state: str = QUEUED
    done: int = 0
    total: int = 0
    error: str = ""
    notes: list[str] = field(default_factory=list)  # What is left to know or do once it is done.

    def describe(self) -> str:
        if self.state != RUNNING:
            return _STATE_TEXT[self.state]
        return f"{self.done * 100 // self.total}%" if self.total else "Preparing"


class JobQueue:
    """The jobs of the current run, from the first one queued until the queue is empty again."""

    def __init__(self) -> None:
        self.run: list[Job] = []
        self._latest: dict[str, Job] = {}  # By asset id, kept across runs for the Status column.

    @property
    def active(self) -> bool:
        return any(job.state in (QUEUED, RUNNING) for job in self.run)

    @property
    def current(self) -> Job | None:
        return next((job for job in self.run if job.state == RUNNING), None)

    @property
    def waiting(self) -> int:
        return sum(job.state == QUEUED for job in self.run)

    @property
    def has_jobs(self) -> bool:
        return bool(self._latest)

    def add(self, job: Job) -> bool:
        """Queue the job, unless one that saves to the same place is still waiting or running."""
        if any(other.key == job.key and other.state in (QUEUED, RUNNING) for other in self.run):
            return False
        if not self.active:
            self.run = []  # A new run; the previous one has been reported.
        self.run.append(job)
        self._latest[job.asset_id] = job
        return True

    def start_next(self) -> Job | None:
        """Mark the next queued job as running and return it, if nothing runs already."""
        if self.current is not None:
            return None
        job = next((job for job in self.run if job.state == QUEUED), None)
        if job is not None:
            job.state = RUNNING
        return job

    def finish(self, job: Job, state: str, error: str = "") -> None:
        job.state, job.error = state, error

    def cancel_waiting(self) -> list[Job]:
        """Cancel the jobs that have not started. Returns them."""
        cancelled = [job for job in self.run if job.state == QUEUED]
        for job in cancelled:
            job.state = CANCELLED
        return cancelled

    def latest(self, asset_id: str) -> Job | None:
        """The most recent job for the item, to show in its row."""
        return self._latest.get(asset_id)
