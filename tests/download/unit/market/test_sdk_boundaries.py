"""Supplier parsing and cleanup stay behind the injected SDK operation boundary."""

import json
import sys
from concurrent.futures import CancelledError
from datetime import date
from types import SimpleNamespace

import pytest

from trader.download.infra.akshare_calendar import AkshareCalendarTimeoutError, FetchAkshareCalendar


def test_akshare_column_normalization_and_timeout_are_owned_by_adapter(monkeypatch):
    frame = {"trade_date": ["2026-10-16", "2026-10-15", "2026-10-16"]}

    class Frame:
        columns = tuple(frame)

        def __getitem__(self, key):
            return frame[key]

    monkeypatch.setitem(sys.modules, "akshare", SimpleNamespace(tool_trade_date_hist_sina=Frame))
    timeouts = []

    def execute(operation, timeout):
        timeouts.append(timeout)
        return operation()

    assert FetchAkshareCalendar(3, observed_on=date(2026, 10, 16), execute=execute) == (
        date(2026, 10, 15), date(2026, 10, 16),
    )
    assert timeouts == [3]


@pytest.mark.parametrize("contents", [None, "{", '["19901219","20261014"]', '["19901219","20261301"]',
                                      '["19901219","20261016","20261016"]', '["20261016"]'])
def test_calendar_timeout_keeps_cause_when_package_calendar_unusable(monkeypatch, tmp_path, contents):
    cause = TimeoutError("private supplier details")
    resource = tmp_path / "calendar.json"
    if contents is not None:
        resource.write_text(contents)
    monkeypatch.setattr("trader.download.infra.akshare_calendar.distribution",
                        lambda _: SimpleNamespace(locate_file=lambda _: resource))

    def execute(_operation, _timeout):
        raise cause

    with pytest.raises(AkshareCalendarTimeoutError) as caught:
        FetchAkshareCalendar(30, observed_on=date(2026, 10, 16), execute=execute)

    assert caught.value.timeout_seconds == 30
    assert caught.value.__cause__ is cause
    assert str(caught.value) == "akshare_sina_calendar_timeout"


def test_calendar_timeout_uses_covered_package_and_reports_source(monkeypatch, tmp_path):
    resource = tmp_path / "calendar.json"
    resource.write_text(json.dumps(["19901219", "19901220", "19901221"]))
    monkeypatch.setattr("trader.download.infra.akshare_calendar.distribution",
                        lambda _: SimpleNamespace(locate_file=lambda _: resource))
    messages = []

    def timeout(_operation, _timeout):
        raise TimeoutError

    assert FetchAkshareCalendar(30, observed_on=date(1990, 12, 21), execute=timeout, report=messages.append) == (
        date(1990, 12, 19), date(1990, 12, 20), date(1990, 12, 21),
    )
    assert "AkShare 随包日历，覆盖至 1990-12-21" in messages[0].fields[0].text


def test_calendar_cancellation_is_not_reported_as_timeout():
    cause = CancelledError("sdk_cancelled")

    def execute(_operation, _timeout):
        raise cause

    with pytest.raises(CancelledError) as caught:
        FetchAkshareCalendar(30, observed_on=date(2026, 10, 16), execute=execute)

    assert caught.value is cause
