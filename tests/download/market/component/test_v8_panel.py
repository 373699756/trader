"""Join one published price window with verified supplemental batches in SQLite."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import Mock
from zoneinfo import ZoneInfo

import pytest

from trader.download.infra import v8_panel
from trader.download.infra.market_factors import FactorBatch, FactorRow, MarketFactors
from trader.download.infra.market_history_inputs import MarketHistory, MarketPrice
from trader.download.infra.v8_panel import V8_PANEL_DAYS, ReadV8DailyPanel
from trader.infra.sqlite_policy import SQLiteIoPolicy

_OBSERVED = datetime(2026, 12, 28, 18, 20, tzinfo=ZoneInfo("Asia/Shanghai"))
_CALENDAR = tuple(
    day for day in (_OBSERVED.date() - timedelta(days=offset) for offset in range(99, -1, -1))
    if day.weekday() < 5
)[-V8_PANEL_DAYS:]
_POLICY = SQLiteIoPolicy(2, 128, 128, "PASSIVE")
_INDUSTRIES = (("688001", "科技"), ("600001", "银行"), ("000001", "银行"))


def _history() -> MarketHistory:
    rows = tuple(
        MarketPrice(day, code, 10.0, 11.0, 9.0, 10.0, 210_000, 1.3)
        for code, _ in _INDUSTRIES for day in _CALENDAR
    )
    return MarketHistory(_OBSERVED - timedelta(hours=1), "a" * 64, rows)


def _populate(path: Path) -> None:
    factors = MarketFactors(path, sqlite_policy=_POLICY)
    for day in _CALENDAR:
        for source, values in (
            ("daily", (10.0, 0.0, 200.0)),
            ("daily_basic", (1.5, 1.1, -3.0, 4.0, 5.0, 120000.0)),
            ("moneyflow", (-50.0, 10.0, 20.0, 50.0)),
        ):
            rows = tuple(
                FactorRow(code, values) for code, _ in _INDUSTRIES
                if (day, source, code) != (_CALENDAR[-1], "daily_basic", "600001")
            )
            assert factors.publish(FactorBatch(day, source, _OBSERVED, rows))


def test_database_join_uses_one_complete_intersection_and_never_rewrites_inputs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = tmp_path / "daily_factors.sqlite3"
    lookup = Mock(return_value=_history())
    monkeypatch.setattr(v8_panel, "ReadMarketHistory", lookup)
    monkeypatch.setattr(v8_panel, "_MIN_ELIGIBLE", 2)
    observed = _OBSERVED + timedelta(minutes=1)

    def read() -> tuple[v8_panel.V8PanelReceipt, tuple[v8_panel.V8DailyRow, ...]]:
        return ReadV8DailyPanel(
            tmp_path, factors_path=path, sqlite_policy=_POLICY, trade_dates=_CALENDAR,
            as_of=observed, industries=_INDUSTRIES,
        )

    with pytest.raises(ValueError, match="v8_daily_missing"):
        read()
    assert not path.exists()
    lookup.assert_not_called()
    _populate(path)
    original = path.read_bytes()
    receipt, rows = read()
    lookup.assert_called_once_with(
        tmp_path, trade_dates=_CALENDAR, codes=frozenset(code for code, _ in _INDUSTRIES), sqlite_policy=_POLICY,
    )
    assert len(rows) == 2 * V8_PANEL_DAYS and receipt.stock_count == 2
    assert {row.ts_code for row in rows} == {"688001", "000001"}
    assert receipt.observed_at == observed and rows[-1].available_at == _OBSERVED
    assert rows[-1].industry == "科技"
    assert (rows[-1].vol, rows[-1].amount, rows[-1].vwap) == (200, 210, 10.5)
    assert (rows[-1].turnover_rate, rows[-1].turnover_rate_f, rows[-1].net_mf_amount) == (1.3, 1.5, -50)
    assert read() == (receipt, rows)
    prior, completed = ReadV8DailyPanel(
        tmp_path, factors_path=path, sqlite_policy=_POLICY, trade_dates=_CALENDAR[:-1],
        as_of=observed, industries=_INDUSTRIES, intraday=True,
    )
    assert prior.trade_date == _CALENDAR[-2] and prior.stock_count == 3
    assert len(completed) == 3 * (V8_PANEL_DAYS - 1)
    assert all(row.trade_date < observed.date() for row in completed)
    with pytest.raises(ValueError, match="v8_trade_calendar_invalid"):
        ReadV8DailyPanel(
            tmp_path, factors_path=path, sqlite_policy=_POLICY, trade_dates=_CALENDAR[1:],
            as_of=observed, industries=_INDUSTRIES, intraday=True,
        )
    history = _history()
    lookup.return_value = replace(history, source_hash="b" * 64)
    assert read()[0].source_hash != receipt.source_hash
    lookup.return_value = replace(history, observed_at=observed + timedelta(seconds=1))
    with pytest.raises(ValueError, match="v8_history_not_visible"):
        read()
    lookup.return_value = replace(history, rows=history.rows[1:])
    with pytest.raises(ValueError, match="v8_eligible_coverage_short:1"):
        read()
    observed = _OBSERVED - timedelta(seconds=1)
    with pytest.raises(ValueError, match="v8_factor_not_visible"):
        read()
    assert path.read_bytes() == original


def test_join_rejects_inconsistent_lots_and_preclose() -> None:
    price = _history().rows[0]
    basic = FactorRow(price.code, (1.5, 1.1, -3.0, 4.0, 5.0, 120000.0))
    flow = FactorRow(price.code, (-50.0, 10.0, 20.0, 50.0))
    for daily, error in (
        ((10.0, 0.0, 20000.0), "v8_volume_unit_invalid"),
        ((9.0, 0.0, 200.0), "v8_history_close_mismatch"),
    ):
        with pytest.raises(ValueError, match=error):
            v8_panel._row(price, "科技", FactorRow(price.code, daily), basic, flow, _OBSERVED)


def test_calendar_and_universe_rejected_before_io(tmp_path: Path) -> None:
    for dates, industries, failure in (
        (_CALENDAR[:-1], _INDUSTRIES, "v8_trade_calendar_invalid"),
        (tuple(reversed(_CALENDAR)), _INDUSTRIES, "v8_trade_calendar_invalid"),
        (_CALENDAR, (*_INDUSTRIES, _INDUSTRIES[0]), "v8_qualification_invalid"),
        (_CALENDAR, _INDUSTRIES, "v8_universe_incomplete"),
    ):
        with pytest.raises(ValueError, match=failure):
            ReadV8DailyPanel(
                tmp_path, factors_path=tmp_path / "factors.sqlite3", sqlite_policy=_POLICY,
                trade_dates=dates, as_of=_OBSERVED, industries=industries,
            )
    assert not tuple(tmp_path.iterdir())
