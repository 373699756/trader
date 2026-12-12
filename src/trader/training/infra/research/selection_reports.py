"""Append-only full-population reports; old study files are never rewritten."""

from __future__ import annotations

from pathlib import Path

from trader.infra.regular_file import ReadRegularFile
from trader.infra.serialization.canonical import CanonicalJsonText
from trader.infra.serialization.sealing import PublishImmutable


class SelectionReportConflictError(RuntimeError):
    """The existing output cannot be verified as the same report."""


def PublishSelectionReport(path: Path, payload: dict[str, object]) -> None:
    rendered = CanonicalJsonText(payload)
    if PublishImmutable(path, rendered):
        return
    expected = rendered.encode("utf-8")
    conflict = "selection report conflicts with the immutable published content"
    try:
        actual = ReadRegularFile(path, maximum_bytes=len(expected))
    except ValueError as exc:
        raise SelectionReportConflictError(conflict) from exc
    if actual != expected:
        raise SelectionReportConflictError(conflict)


__all__ = ["PublishSelectionReport", "SelectionReportConflictError"]
