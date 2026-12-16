from __future__ import annotations

from datetime import date
from threading import Event
from unittest.mock import create_autospec

import pytest

from trader.recommendation.application.pipeline.freeze_publish.history_views import HistoryReadViews
from trader.recommendation.application.pipeline.freeze_publish.read_only_queries import (
    FreezeHistoryReaderPort,
    HistoryPendingError,
    OutcomeSummaryReaderPort,
)
from trader.recommendation.application.ports.freeze_records import FreezeRecordUnavailableError
from trader.recommendation.domain.publication.models import Strategy


def test_slow_calendar_read_survives_next_poll_without_extending_hot_cache() -> None:
    records = create_autospec(FreezeHistoryReaderPort, instance=True)
    outcomes = create_autospec(OutcomeSummaryReaderPort, instance=True)
    release = Event()
    ready = Event()
    now = 0.0
    day = date(2026, 10, 9)

    def slow_dates(*args: object, **kwargs: object) -> tuple[date, ...]:
        assert release.wait(5)
        return (day,)

    def monotonic() -> float:
        if release.is_set():
            ready.set()
        return now

    records.list_dates.side_effect = slow_dates
    views = HistoryReadViews(records, outcomes, monotonic=monotonic)
    assert views.start()
    assert not views.start()
    try:
        for _ in range(2):
            with pytest.raises(HistoryPendingError):
                views.list_dates(Strategy.TOMORROW, year=2026, month=10)
        release.set()
        assert ready.wait(2)
        now = 30.0
        assert views.list_dates(Strategy.TOMORROW, year=2026, month=10) == (day,)
        now = 30.9
        assert views.list_dates(Strategy.TOMORROW, year=2026, month=10) == (day,)
        assert records.list_dates.call_count == 1
        now = 31.1
        records.list_dates.side_effect = [TimeoutError("read failed"), TypeError("invalid fields"), ()]
        with pytest.raises(FreezeRecordUnavailableError, match="history_view_unavailable") as error:
            views.list_dates(Strategy.TOMORROW, year=2026, month=10)
        assert isinstance(error.value.__cause__, TimeoutError)
        with pytest.raises(FreezeRecordUnavailableError, match="history_view_unavailable") as malformed:
            views.list_dates(Strategy.TOMORROW, year=2026, month=10)
        assert isinstance(malformed.value.__cause__, TypeError)
        assert views.list_dates(Strategy.TOMORROW, year=2026, month=10) == ()
        assert records.list_dates.call_count == 4
    finally:
        release.set()
        assert views.stop().completed


def test_busy_history_preserves_inflight_reads_and_stop_discards_queued_work() -> None:
    records = create_autospec(FreezeHistoryReaderPort, instance=True)
    outcomes = create_autospec(OutcomeSummaryReaderPort, instance=True)
    entered = Event()
    release = Event()

    def blocked_history(strategy: Strategy, trade_date: date) -> None:
        entered.set()
        assert release.wait(5)

    records.load_history.side_effect = blocked_history
    views = HistoryReadViews(records, outcomes)
    assert views.start()
    try:
        with pytest.raises(HistoryPendingError):
            views.load_history(Strategy.TOMORROW, date(2026, 10, 9))
        assert entered.wait(2)
        with pytest.raises(HistoryPendingError):
            views.load_history(Strategy.D25, date(2026, 10, 9))
        with pytest.raises(HistoryPendingError, match="history_views_busy"):
            views.load_history(Strategy.TOMORROW, date(2026, 11, 2))
        assert not views.stop(wait=False).completed
    finally:
        release.set()
        assert views.stop().completed
    assert records.load_history.call_count == 1
    assert not views.start()
    with pytest.raises(HistoryPendingError, match="history_views_not_running"):
        views.load_history(Strategy.TOMORROW, date(2026, 10, 9))
