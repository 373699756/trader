"""A new reference extends scheduling and label maturity without changing an old publication."""

from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from tests.helpers.shared.configuration import SQLitePolicyFixture
from tests.helpers.shared.reference_fixtures import PreparedFixture
from trader.download.domain import exchange_calendar
from trader.download.infra.reference_index import SQLiteReferenceIndex
from trader.infra.serialization.canonical_codec import CanonicalDigest
from trader.recommendation.application.ports.runtime import TradingCalendarUnavailableError
from trader.recommendation.domain.publication.model_use import PredictionDates
from trader.recommendation.domain.publication.models import Strategy
from trader.recommendation.infra.market_data.published_references import PublishedReferences
from trader.recommendation.infra.market_data.trading_calendar import ChinaTradingCalendar
from trader.training.domain.v1.learned_rank import BuildLearnedRankDateSplit, V1TrainingSettings


def test_calendar_warnings_follow_the_loaded_publication_until_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    shanghai = ZoneInfo("Asia/Shanghai")
    checked = datetime(2026, 12, 17, 9, tzinfo=shanghai)
    index = SQLiteReferenceIndex(tmp_path / "reference.sqlite3", sqlite_policy=SQLitePolicyFixture())
    days = tuple(date(2026, 12, n) for n in (17, 18, 21, 22, 23, 24, 25, 28, 29, 30, 31))
    first = PreparedFixture(checked, open_dates=days)
    index.publish(first, first.st_evidence, completion_clock=lambda: checked)
    loaded = PublishedReferences(index.read, index.identity, lambda _at: (), max_age_seconds=86400)
    assert loaded.status(measured_at=checked).calendar is None
    loaded.initialize()
    for n, state in ((17, "ready"), (18, "expiring"), (24, "expiring"), (25, "d25_incomplete"),
                     (30, "d25_incomplete"), (31, "windows_incomplete")):
        coverage = loaded.status(measured_at=checked.replace(day=n)).calendar
        assert coverage is not None and coverage.state == state and coverage.signal_date == date(2026, 12, n)
        assert coverage.remaining_sessions == len(days) - days.index(coverage.signal_date) - 1
    weekend = datetime(2026, 12, 25, 16, tzinfo=timezone.utc)
    january = tuple(date(2027, 1, n) for n in (4, 5, 6, 7, 8, 11, 12, 13, 14, 15))
    second = PreparedFixture(weekend, open_dates=days + january)
    index.publish(second, second.st_evidence, completion_clock=lambda: weekend)
    loaded.observe_publication(lambda: False)
    restarted = PublishedReferences(index.read, index.identity, lambda _at: (), max_age_seconds=86400)
    restarted.initialize()
    monkeypatch.setattr("sqlite3.connect", lambda *a, **kw: pytest.fail("calendar status performed I/O"))
    original = loaded.status(measured_at=weekend)
    assert original.restart_required and original.loaded_identity == first.identity and original.disk_identity == second.identity
    assert original.calendar is not None and original.calendar.signal_date == days[-4]
    assert original.calendar.tomorrow_dates == (days[-3],) and not original.calendar.d25_dates
    updated = restarted.status(measured_at=weekend)
    assert not updated.restart_required and updated.calendar is not None and updated.calendar.state == "ready"
    assert updated.calendar.d25_dates == days[-2:] + january[:2]
    assert updated.calendar.through == january[-1] and updated.calendar.remaining_sessions == 13
    for at in (checked - timedelta(seconds=1), checked.replace(tzinfo=None), checked.replace(year=2027)):
        unavailable = loaded.status(measured_at=at).calendar
        assert unavailable is not None and unavailable.state == "unavailable" and unavailable.signal_date is None
        assert not unavailable.tomorrow_dates and not unavailable.d25_dates


def test_verified_rollover_requires_a_new_reference_and_mature_labels(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    shanghai = ZoneInfo("Asia/Shanghai")
    signal = date(2026, 12, 25)
    dec31 = datetime(2026, 12, 31, 14, tzinfo=shanghai)
    jan4 = datetime(2027, 1, 4, 10, tzinfo=shanghai)
    first = jan4.date()
    prefix = tuple(
        day for distance in reversed(range(700)) if (day := dec31.date() - timedelta(days=distance)).weekday() < 5
    )
    monkeypatch.setattr(exchange_calendar, "_HISTORY_DIGEST", CanonicalDigest(prefix))
    extend = exchange_calendar.ExtendPublishedCalendar
    assert extend(prefix, date(2026, 12, 24)) == prefix
    assert extend(prefix[1:], first) == prefix[1:]
    assert extend(prefix, date(2028, 1, 1)) == prefix
    with pytest.raises(ValueError, match="exchange_calendar_conflict"):
        extend((*prefix, date(2027, 1, 1)), first)
    days = extend(prefix, first)
    assert extend((*prefix, first), first) == days
    assert len(days) == len(prefix) + 243 and days[-1] == date(2027, 12, 31)
    index = SQLiteReferenceIndex(tmp_path / "reference.sqlite3", sqlite_policy=SQLitePolicyFixture())
    old = PreparedFixture(dec31, open_dates=prefix)
    index.publish(old, old.st_evidence, completion_clock=lambda: dec31)
    startup = ChinaTradingCalendar(lambda: old, now=lambda: jan4)
    with pytest.raises(TradingCalendarUnavailableError):
        startup.open_dates()
    fresh = PreparedFixture(jan4, open_dates=days)
    index.publish(fresh, fresh.st_evidence, completion_clock=lambda: jan4)
    current = ChinaTradingCalendar(index.read, now=lambda: jan4)
    assert current.is_trading_day(first) and current.session_distance(signal.isoformat(), first.isoformat()) == 5
    for month, closed, resumed in ((1, 1, 4), (2, 5, 15), (4, 5, 6), (5, 5, 6), (6, 9, 10), (9, 15, 16), (10, 7, 8)):
        assert not current.is_trading_day(date(2027, month, closed))
        assert current.is_trading_day(date(2027, month, resumed))
    assert not current.is_trading_day(date(2027, 5, 8))
    assert PredictionDates(Strategy.TOMORROW, dec31.date(), days) == (first,)
    assert PredictionDates(Strategy.D25, signal, days) == (*prefix[-3:], first)
    assert PredictionDates(Strategy.D25, dec31.date(), days) == tuple(date(2027, 1, day) for day in range(5, 9))
    assert PredictionDates(Strategy.D25, signal, old.open_dates) == () and index.read(old.identity) == old
    settings = V1TrainingSettings(30, 5, 5, 5, 5, 100, 0.001)
    for cutoff, expected in ((dec31.date(), signal - timedelta(days=1)), (first, signal)):
        history = fresh.calendar(cutoff, 400)
        split = BuildLearnedRankDateSplit(history.open_dates, settings, maturity_sessions=5)
        assert split.label_cutoff == expected
