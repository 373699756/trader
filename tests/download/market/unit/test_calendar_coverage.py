"""A year-end reference can gain supplied sessions without changing an earlier observation."""

import json
from collections.abc import Callable
from concurrent.futures import CancelledError
from datetime import date, datetime, timedelta
from io import StringIO
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from tests.helpers.shared.configuration import SQLitePolicyFixture
from tests.helpers.shared.reference_fixtures import PreparedFixture
from trader.download.application.prepare_reference import (
    PrepareReference,
    ReferenceCalendarSourceError,
    ReferencePreparationDependencies,
    ReferencePreparationSources,
)
from trader.download.application.progress_message import ProgressLevel, ProgressMessage
from trader.download.entrypoints.reference_preparation_progress import ReferencePreparationProgress
from trader.download.entrypoints.sync_progress import SyncProgress
from trader.download.infra.terminal_progress import TerminalDownloadProgress
from trader.download.infra.akshare_calendar import AkshareCalendarTimeoutError, FetchAkshareCalendar
from trader.download.infra.reference_index import SQLiteReferenceIndex

_NOW = datetime(2026, 12, 25, 13, tzinfo=ZoneInfo("Asia/Shanghai"))
_SHORT = (_NOW.date(), *(date(2026, 12, day) for day in (28, 29, 30, 31)))
_LONG = (*_SHORT, date(2027, 1, 5))
_CONFLICT = (_SHORT[0], *_LONG[2:])


def _supply_package(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, days: tuple[date, ...]) -> None:
    resource = tmp_path / "calendar.json"
    resource.write_text(json.dumps([day.strftime("%Y%m%d") for day in days]), encoding="ascii")
    monkeypatch.setattr("trader.download.infra.akshare_calendar.distribution",
                        lambda _: SimpleNamespace(locate_file=lambda _: resource))


def test_same_day_refresh_pins_earlier_observation_and_prevents_late_regression(tmp_path: Path) -> None:
    index = SQLiteReferenceIndex(tmp_path / "reference.sqlite3", sqlite_policy=SQLitePolicyFixture())
    earlier = PreparedFixture(_NOW, open_dates=_SHORT)
    index.publish(earlier, earlier.st_evidence, completion_clock=lambda: _NOW)
    calls = 0

    def fetch() -> tuple[date, ...]:
        nonlocal calls
        calls += 1
        return _LONG

    later = _NOW + timedelta(minutes=2)
    refreshed = index.calendar(_NOW.date(), fetch=fetch, progress=None)
    assert refreshed == _LONG and index.read() == earlier
    extended = PreparedFixture(later, open_dates=refreshed)
    index.publish(extended, extended.st_evidence, completion_clock=lambda: later)
    assert index.calendar(later.date(), fetch=fetch, progress=None) == _LONG
    assert calls == 1

    with pytest.raises(ValueError, match="reference_calendar_regression"):
        index.publish(earlier, earlier.st_evidence, completion_clock=lambda: later + timedelta(seconds=1))
    conflict = PreparedFixture(later, open_dates=_CONFLICT)
    with pytest.raises(ValueError, match="reference_calendar_conflict"):
        index.publish(conflict, conflict.st_evidence)
    assert index.read() == extended and index.read(earlier.identity) == earlier
    before, after = index.read_as_of(_NOW), index.read_as_of(later)
    assert before is not None and before.reference == earlier
    assert after is not None and after.reference == extended


@pytest.mark.parametrize(
    ("candidate", "reason"),
    [(_SHORT[:-1], "未覆盖原有日期"), (_CONFLICT, "同日发布记录冲突"), (None, "请求超时")],
)
def test_failed_or_conflicting_refresh_keeps_known_dates_and_reports_attempt(
    tmp_path: Path, candidate: tuple[date, ...] | None, reason: str,
) -> None:
    index = SQLiteReferenceIndex(tmp_path / "reference.sqlite3", sqlite_policy=SQLitePolicyFixture())
    prior = PreparedFixture(_NOW, open_dates=_SHORT)
    index.publish(prior, prior.st_evidence)
    stream = StringIO()

    def fetch() -> tuple[date, ...]:
        if candidate is None:
            raise AkshareCalendarTimeoutError(30)
        return candidate

    progress = ReferencePreparationProgress(SyncProgress(TerminalDownloadProgress(stream), lambda: 0))
    assert index.calendar(_NOW.date(), fetch=fetch, progress=progress.report_calendar) == _SHORT
    assert index.read() == prior
    output = stream.getvalue()
    assert reason in output and "保留同日已发布日历" in output and "无需请求" not in output


@pytest.mark.parametrize("error", [CancelledError(), RuntimeError("unexpected"), RuntimeError("sdk_failed_TypeError")])
def test_refresh_does_not_suppress_cancellation_or_internal_failures(tmp_path: Path, error: Exception) -> None:
    index = SQLiteReferenceIndex(tmp_path / "reference.sqlite3", sqlite_policy=SQLitePolicyFixture())
    prior = PreparedFixture(_NOW, open_dates=_SHORT)
    index.publish(prior, prior.st_evidence)

    def execute(operation: Callable[[], bytes], timeout_seconds: float) -> bytes:
        raise error

    def fetch() -> tuple[date, ...]:
        return FetchAkshareCalendar(30, observed_on=_NOW.date(), execute=execute)

    with pytest.raises(type(error)) as failure:
        index.calendar(_NOW.date(), fetch=fetch, progress=None)
    assert failure.value is error and index.read() == prior


def test_sdk_failure_without_usable_package_requires_valid_same_day_cache_and_reports_the_degradation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _supply_package(tmp_path, monkeypatch, (date(1990, 12, 19), date(2026, 12, 24)))
    index = SQLiteReferenceIndex(tmp_path / "reference.sqlite3", sqlite_policy=SQLitePolicyFixture())
    cause = RuntimeError("sdk_failed_ConnectionError")

    def execute(operation: Callable[[], bytes], timeout_seconds: float) -> bytes:
        raise cause

    def fetch() -> tuple[date, ...]:
        return FetchAkshareCalendar(30, observed_on=_NOW.date(), execute=execute)

    with pytest.raises(ReferenceCalendarSourceError) as failure:
        index.calendar(_NOW.date(), fetch=fetch, progress=None)
    assert failure.value.__cause__ is cause
    prior = PreparedFixture(_NOW, open_dates=_SHORT)
    index.publish(prior, prior.st_evidence)
    stream = StringIO()
    progress = ReferencePreparationProgress(SyncProgress(TerminalDownloadProgress(stream), lambda: 0))
    assert index.calendar(_NOW.date(), fetch=fetch, progress=progress.report_calendar) == _SHORT
    assert "刷新来源不可用" in stream.getvalue()


@pytest.mark.parametrize(("days", "affected"), [(_SHORT[:1], "Tomorrow 和 D25"), (_SHORT, "D25"), (_LONG, "")])
def test_reference_reports_real_horizon_without_inventing_sessions(days: tuple[date, ...], affected: str) -> None:
    reference = PreparedFixture(_NOW, open_dates=days)
    messages: list[ProgressMessage] = []
    prepared = PrepareReference(
        reference.official_universe, _NOW,
        ReferencePreparationDependencies(
            lambda *_: reference.st_evidence, lambda: days, lambda *_: (), lambda candidate, _: candidate,
            lambda: False, ReferencePreparationSources("test", "test", "test"),
        ),
        report=messages.append,
    )
    assert prepared == reference
    field, = (message.fields[0] for message in messages if message.finished and message.task and message.task.label == "交易日历")
    assert f"覆盖至 {days[-1]}，观察日后 {len(days) - 1} 个交易日" in field.text
    assert field.level == (ProgressLevel.WARNING if affected else ProgressLevel.NORMAL)
    if affected:
        assert f"{affected} 的预测日期不足" in field.text
    assert ("Tomorrow" in field.text) == (len(days) == 1)


@pytest.mark.parametrize("overlap_matches", [True, False])
def test_package_can_extend_a_short_online_calendar_only_with_exact_overlap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, overlap_matches: bool,
) -> None:
    first = date(1990, 12, 19)
    online = (first, *_SHORT)
    packaged = (first, *(_LONG if overlap_matches else _CONFLICT))
    _supply_package(tmp_path, monkeypatch, packaged)
    messages: list[ProgressMessage] = []
    dates = FetchAkshareCalendar(
        30, observed_on=_NOW.date(), report=messages.append,
        execute=lambda operation, timeout_seconds: "\n".join(day.isoformat() for day in online).encode("ascii"),
    )
    assert dates == (packaged if overlap_matches else online)
    if overlap_matches:
        assert "AkShare 随包日历，覆盖至 2027-01-05" in messages[0].fields[0].text
    else:
        assert not messages


def test_online_calendar_with_a_full_window_does_not_open_the_package(monkeypatch: pytest.MonkeyPatch) -> None:
    def reject_package(name: str) -> None:
        pytest.fail("complete online calendar must not trigger a second source")

    monkeypatch.setattr("trader.download.infra.akshare_calendar.distribution", reject_package)
    messages: list[ProgressMessage] = []
    dates = FetchAkshareCalendar(
        30, observed_on=_NOW.date(), report=messages.append,
        execute=lambda operation, timeout_seconds: "\n".join(day.isoformat() for day in _LONG).encode("ascii"),
    )
    assert dates == _LONG and not messages


@pytest.mark.parametrize(
    ("error", "reason"),
    [
        (None, ""),
        (TimeoutError(), "超时"),
        (RuntimeError("sdk_failed_ReadTimeout"), "超时"),
        (RuntimeError("sdk_failed_ConnectTimeout"), "超时"),
        (RuntimeError("sdk_failed_ConnectionError"), "连接失败"),
        (ConnectionError(), "连接失败"),
    ],
)
def test_online_and_packaged_calendars_apply_the_verified_extension_before_expiry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, error: Exception | None, reason: str,
) -> None:
    observed = date(2027, 1, 4)
    history = (date(1990, 12, 19), *_SHORT)
    extended = (*history, observed, date(2027, 12, 31))
    _supply_package(tmp_path, monkeypatch, history)

    def execute(operation: Callable[[], bytes], timeout_seconds: float) -> bytes:
        if error is not None:
            raise error
        return "\n".join(day.isoformat() for day in history).encode("ascii")

    def extend(days: tuple[date, ...], observed_on: date) -> tuple[date, ...]:
        assert days == history and observed_on == observed
        return extended

    monkeypatch.setattr("trader.download.infra.akshare_calendar.ExtendPublishedCalendar", extend)
    messages: list[ProgressMessage] = []
    assert FetchAkshareCalendar(30, observed_on=observed, execute=execute, report=messages.append) == extended
    assert len(messages) == (2 if error else 1)
    if error is not None:
        assert f"新浪在线日历{reason}，取得 AkShare 随包日历，覆盖至 2026-12-31" in messages[0].fields[0].text
    assert "沪深交易所2027年休市安排" in messages[-1].fields[0].text
    assert "覆盖至 2027-12-31" in messages[-1].fields[0].text


def test_exchange_conflict_rejects_source_and_preserves_only_a_same_day_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _supply_package(tmp_path, monkeypatch, ())
    messages: list[ProgressMessage] = []

    def conflict(days: tuple[date, ...], observed_on: date) -> tuple[date, ...]:
        raise ValueError("exchange_calendar_conflict")

    def fetch() -> tuple[date, ...]:
        return FetchAkshareCalendar(
            30, observed_on=_NOW.date(), report=messages.append,
            execute=lambda operation, timeout_seconds: "\n".join(day.isoformat() for day in _SHORT).encode("ascii"),
        )

    monkeypatch.setattr("trader.download.infra.akshare_calendar.ExtendPublishedCalendar", conflict)
    index = SQLiteReferenceIndex(tmp_path / "reference.sqlite3", sqlite_policy=SQLitePolicyFixture())
    with pytest.raises(ReferenceCalendarSourceError, match="exchange_calendar_conflict"):
        index.calendar(_NOW.date(), fetch=fetch, progress=None)
    prior = PreparedFixture(_NOW, open_dates=_SHORT)
    index.publish(prior, prior.st_evidence)
    assert index.calendar(_NOW.date(), fetch=fetch, progress=None) == _SHORT
    assert index.read() == prior
    assert len(messages) == 2 and all("冲突" in message.fields[0].text for message in messages)
