"""Append-only full-population reports; old study files are never rewritten."""

from __future__ import annotations

import hashlib
import os
import stat
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from trader.infra.process_lock import ProcessLock, ProcessLockError
from trader.infra.regular_file import ReadRegularFile
from trader.infra.serialization.canonical import CanonicalJsonText
from trader.infra.serialization.sealing import PublishImmutable

_STUDY_LOCK = ".study-reports.lock"
_MAX_DIRECTORY_ENTRIES = 10_000


class SelectionReportConflictError(RuntimeError):
    """The existing output cannot be verified as the same report."""


class StudyReportBudgetExceededError(RuntimeError):
    """The directory has insufficient budget or cannot be counted within the scan limit."""


def PublishSelectionReport(path: Path, payload: dict[str, object]) -> None:
    _publish(path, CanonicalJsonText(payload))


def _lock_exists(lock: Path) -> bool:
    try:
        metadata = lock.lstat()
    except FileNotFoundError:
        return False
    if not stat.S_ISREG(metadata.st_mode) or metadata.st_nlink != 1 or metadata.st_size != 1:
        raise ValueError("study_report_lock_invalid")
    return True


@contextmanager
def ReserveResearchSummary(path: Path, *, require_new: bool) -> Iterator[None]:
    """Keep competing CLI writers out without exposing an empty report during execution."""
    if path.name == _STUDY_LOCK or path.name.startswith(".research-summary-"):
        raise ValueError("reserved research output name")
    if path.is_symlink() or (path.exists() and (require_new or not path.is_file())):
        raise SelectionReportConflictError("research summary already exists")
    key = hashlib.sha256(os.fsencode(os.path.normcase(path.name))).hexdigest()
    lock = path.parent / f".research-summary-{key}.lock"
    if not _lock_exists(lock) and not require_new:
        # Pure replayable reports already publish atomically and need no persistent reservation.
        yield
        return
    try:
        with ProcessLock(lock, label="research summary"):
            if require_new and (path.exists() or path.is_symlink()):
                raise SelectionReportConflictError("research summary already exists")
            yield
    except ProcessLockError as exc:
        raise SelectionReportConflictError("research summary in progress") from exc


def PublishStudyReport(path: Path, payload: dict[str, object], *, maximum_bytes: int = 100 * 1024**2) -> None:
    """Publish into a dedicated external report directory already separated from all data roots."""
    if type(maximum_bytes) is not int or maximum_bytes <= 0:
        raise ValueError("study_report_budget_invalid")
    if not path.is_absolute() or not path.name or path.name == _STUDY_LOCK or path.is_symlink():
        raise ValueError("study_report_path_invalid")
    rendered = CanonicalJsonText(payload)
    if path.exists():
        _verify(path, rendered)
        return
    # CanonicalJsonText is ASCII-only. Count the exact bytes that PublishImmutable writes.
    remaining = maximum_bytes - len(rendered)
    if remaining < 0:
        raise StudyReportBudgetExceededError("study_report_budget_exceeded")
    lock = path.parent / _STUDY_LOCK
    _lock_exists(lock)
    # A single stable inode serializes budget checks for different destination names.
    with ProcessLock(lock, label="study report publication"):
        if path.exists():
            _verify(path, rendered)
            return
        with os.scandir(path.parent) as entries:
            for count, entry in enumerate(entries, start=1):
                if count > _MAX_DIRECTORY_ENTRIES:
                    raise StudyReportBudgetExceededError("study_report_directory_scan_limit")
                if entry.name == _STUDY_LOCK or not entry.is_file(follow_symlinks=False):
                    continue
                remaining -= entry.stat(follow_symlinks=False).st_size
                if remaining < 0:
                    raise StudyReportBudgetExceededError("study_report_budget_exceeded")
        _publish(path, rendered)


def _publish(path: Path, rendered: str) -> None:
    if not PublishImmutable(path, rendered):
        _verify(path, rendered)


def _verify(path: Path, rendered: str) -> None:
    expected = rendered.encode("utf-8")
    conflict = "selection report conflicts with the immutable published content"
    try:
        actual = ReadRegularFile(path, maximum_bytes=len(expected))
    except ValueError as exc:
        raise SelectionReportConflictError(conflict) from exc
    if actual != expected:
        raise SelectionReportConflictError(conflict)


__all__ = [
    "PublishSelectionReport", "PublishStudyReport", "ReserveResearchSummary", "SelectionReportConflictError", "StudyReportBudgetExceededError",
]
