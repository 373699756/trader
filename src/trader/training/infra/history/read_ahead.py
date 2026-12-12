"""Bounded read-ahead for a second training pass over released HDD pages."""

from collections.abc import Callable
from pathlib import Path
from time import monotonic

from trader.download.infra.history_sqlite_read_connection import PrefetchHistoryPricePages
from trader.training.application.resources import TrainingMemorySettings
from trader.training.infra.memory_admission import TrainingReadHeadroom


class _ReadAheadLimit(Exception):
    """Continue with the normal verified SQLite cursor."""


def PrefetchTrainingHistory(
    settings: TrainingMemorySettings, cancelled: Callable[[], bool], path: Path,
    *, clock: Callable[[], float] = monotonic,
) -> None:
    """Spend spare page cache only. Never wait for a second fitting reservation."""
    if cancelled():
        raise InterruptedError("training_cancelled")
    if path.stat().st_size > TrainingReadHeadroom(settings):
        return
    start = clock()
    next_probe = start + 1

    def check() -> None:
        nonlocal next_probe
        if cancelled():
            raise InterruptedError("training_cancelled")
        now = clock()
        if now - start >= 90:
            raise _ReadAheadLimit
        if now >= next_probe:
            if TrainingReadHeadroom(settings) == 0:
                raise _ReadAheadLimit
            next_probe = now + 1

    try:
        PrefetchHistoryPricePages(path, check)
    except _ReadAheadLimit:
        return


__all__ = ["PrefetchTrainingHistory"]
