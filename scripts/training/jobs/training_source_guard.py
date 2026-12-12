"""Keep diagnostic fitting on published history read-only, including due projections."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
import sqlite3
from typing import Literal, TYPE_CHECKING
from unittest.mock import patch
from urllib.parse import parse_qs, unquote, urlsplit

if TYPE_CHECKING:
    from trader.infra.sqlite_policy import SQLiteIoPolicy
    from trader.training.infra.history.history_training_due import HistoryTrainingDueEvaluation, HistoryTrainingDueQuery


def RequireDiagnosticSampleRoot(history: Path, root: Path) -> Path:
    """Reserve production profile directories and reject links into other data trees."""
    from trader.infra.settings.data_paths import DataPaths
    from trader.recommendation.domain.scoring.profile_identity import SCORING_PROFILE_IDS

    samples = DataPaths(history.parent.resolve()).samples
    target = root.resolve()
    if (
        history.is_symlink() or root.is_symlink() or samples.resolve() != samples or target == samples
        or not target.is_relative_to(samples) or target.relative_to(samples).parts[0] in SCORING_PROFILE_IDS
    ):
        raise ValueError("v5_quality_requires_a_child_of_configured_samples")
    return target


@contextmanager
def ReadOnlyTrainingSource(history: Path, *, sample_root: Path | None = None) -> Iterator[None]:
    """Protect the source and due state, allowing only creation of a new diagnostic cache."""
    from trader.training.infra.history import history_training_due

    source_root = history.resolve().parent
    new_database: Path | None = None
    if sample_root is not None:
        target = RequireDiagnosticSampleRoot(history, sample_root)
        if not target.exists():
            new_database = target / "samples.sqlite3"
    original_connect = sqlite3.connect
    original_due = history_training_due.EvaluateHistoryTrainingDue

    def connect(
        database: str | Path,
        timeout: float = 5.0,
        detect_types: int = 0,
        isolation_level: Literal["DEFERRED", "EXCLUSIVE", "IMMEDIATE", ""] | None = "",
        check_same_thread: bool = True,
        factory: type[sqlite3.Connection] = sqlite3.Connection,
        cached_statements: int = 128,
        uri: bool = False,
    ) -> sqlite3.Connection:
        nonlocal new_database
        document = urlsplit(str(database)) if uri else None
        path = Path(unquote(document.path) if document is not None else database).resolve()
        read_only = document is not None and parse_qs(document.query).get("mode") == ["ro"]
        if path.is_relative_to(source_root) and not read_only:
            if document is not None or path != new_database or Path(database) != path or path.exists():
                raise ValueError("training_published_source_requires_read_only_connection")
            new_database = None
        return original_connect(
            database,
            timeout=timeout,
            detect_types=detect_types,
            isolation_level="DEFERRED" if isolation_level == "" else isolation_level,
            check_same_thread=check_same_thread,
            factory=factory,
            cached_statements=cached_statements,
            uri=uri,
        )

    def due(
        query: HistoryTrainingDueQuery, *, sqlite_policy: SQLiteIoPolicy
    ) -> HistoryTrainingDueEvaluation | None:
        return original_due(replace(query, persist=False), sqlite_policy=sqlite_policy)

    with (
        patch.object(sqlite3, "connect", connect),
        patch.object(history_training_due, "EvaluateHistoryTrainingDue", due),
    ):
        yield


__all__ = ["ReadOnlyTrainingSource", "RequireDiagnosticSampleRoot"]
