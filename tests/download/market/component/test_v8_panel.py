"""Point-in-time import, isolated HTTP fixtures and consumption of a completed V8 panel."""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
from dataclasses import replace
from datetime import date, datetime, timedelta
from pathlib import Path
from unittest.mock import Mock
from zoneinfo import ZoneInfo

import pytest

from tests.helpers.shared.configuration import PROJECT_ROOT
from trader.download.entrypoints.v8_panel import AddPanelParser, ExecutePanel, PanelPath
from trader.download.infra.v8_panel import (
    V8_PANEL_FIELDS,
    FetchV8Panel,
    ImportV8Panel,
    ReadV8DailyPanel,
    ReadV8Securities,
    V8Security,
)
from trader.infra.http_contracts import HttpResponse, HttpTransport
from trader.infra.settings import LoadRuntimeSettings
from trader.recommendation.infra.v8_panel import ReadV8Panel

_CLOCK = ZoneInfo("Asia/Shanghai")
_OBSERVED = datetime(2026, 12, 28, 17, 30, tzinfo=_CLOCK)
_CODES = frozenset(str(600000 + i) for i in range(1_000))
_CALENDAR = tuple(
    day
    for day in (_OBSERVED.date() - timedelta(days=offset) for offset in range(99, -1, -1))
    if day.weekday() < 5
)[-68:]


def _row(day: date) -> list[str]:
    return [
        day.strftime("%Y%m%d"), "000001.SZ", "10", "11", "9", "10", "10", "0", "1800", "1800", "10",
        "1.1", "1.2", "1.3", "20", "3", "4", "-5", "6", "7", "8", "银行", "150000", _OBSERVED.isoformat(),
    ]


def _csv(path: Path, rows: list[list[str]]) -> None:
    with path.open("w", encoding="utf-8", newline="") as stream:
        writer = csv.writer(stream)
        writer.writerow(V8_PANEL_FIELDS)
        writer.writerows(rows)


def test_v8_publication_preserves_caps_units_receipt_and_point_in_time(tmp_path: Path) -> None:
    source, target = tmp_path / "bars.csv", tmp_path / "out" / "bars.panel"
    _csv(source, [_row(day) for day in _CALENDAR])
    receipt = ImportV8Panel(source, target, trade_dates=_CALENDAR, observed_at=_OBSERVED)
    assert receipt.row_count == 68 and receipt.stock_count == 1
    assert receipt.source_hash == hashlib.sha256(source.read_bytes()).hexdigest()
    with pytest.raises(FileExistsError):
        ImportV8Panel(source, target, trade_dates=_CALENDAR, observed_at=_OBSERVED)
    with pytest.raises(ValueError, match="not_yet_visible"):
        ReadV8Panel(target, trade_dates=_CALENDAR, as_of=_OBSERVED - timedelta(seconds=1))
    result = ReadV8Panel(target, trade_dates=_CALENDAR, as_of=_OBSERVED)
    assert (result.trade_date, result.source_hash, result.observed_at) == (
        _CALENDAR[-1], receipt.source_hash, _OBSERVED,
    )
    last = result.rows[-1]
    assert last.ts_code == "000001" and last.industry == "银行"
    assert (last.vol, last.amount, last.vwap) == (1800, 1800, 10)
    assert (last.net_mf_amount, last.float_market_cap) == (-5, 150000)
    target.write_bytes(target.read_bytes().replace(b"150000", b"160000", 1))
    with pytest.raises(ValueError, match="checksum"):
        ReadV8Panel(target, trade_dates=_CALENDAR, as_of=_OBSERVED)


@pytest.mark.parametrize(
    ("field", "value", "error"),
    [
        ("trade_date", "20261229", "day_outside_calendar"),
        ("ts_code", "000001.SH", "stock_exchange_invalid"),
        ("close", "nan", "number_invalid"),
        ("pre_close", "0", "daily_values_invalid"),
        ("amount", "1800000", "daily_values_invalid"),
        ("buy_lg_amount", "", "missing_field"),
        ("industry", " ", "industry_invalid"),
        ("available_at", "2026-12-28T14:59:59+08:00", "visibility_invalid"),
        ("available_at", "2026-12-28T17:30:01+08:00", "visibility_invalid"),
        ("available_at", "2026-12-28T15:01:02", "available_at_invalid"),
    ],
)
def test_v8_rejects_unusable_daily_field(tmp_path: Path, field: str, value: str, error: str) -> None:
    source, target = tmp_path / "bars.csv", tmp_path / "bars.panel"
    rows = [_row(day) for day in _CALENDAR]
    rows[-1][V8_PANEL_FIELDS.index(field)] = value
    _csv(source, rows)
    with pytest.raises(ValueError, match=error):
        ImportV8Panel(source, target, trade_dates=_CALENDAR, observed_at=_OBSERVED)
    assert not target.exists()


def test_v8_requires_every_calendar_day_exactly_once_per_security(tmp_path: Path) -> None:
    source, target = tmp_path / "bars.csv", tmp_path / "bars.panel"
    rows = [_row(day) for day in _CALENDAR]
    _csv(source, rows[:-1])
    with pytest.raises(ValueError, match="missing_daily_row:2026-12-28:000001"):
        ImportV8Panel(source, target, trade_dates=_CALENDAR, observed_at=_OBSERVED)
    duplicate = _row(_CALENDAR[-1])
    duplicate[1] = "000001"
    _csv(source, [*rows, duplicate])
    with pytest.raises(ValueError, match="duplicate_daily_row"):
        ImportV8Panel(source, target, trade_dates=_CALENDAR, observed_at=_OBSERVED)
    with pytest.raises(ValueError, match="calendar_invalid"):
        ImportV8Panel(source, target, trade_dates=tuple(reversed(_CALENDAR)), observed_at=_OBSERVED)
    assert not target.exists()


def _supplier(day: date, *, missing: bool = False) -> list[HttpResponse]:
    key = day.strftime("%Y%m%d")
    rows = (
        ("open,high,low,close,pre_close,pct_chg,vol,amount", [10, 11, 9, 10, 10, 0, 230, 230]),
        ("turnover_rate,turnover_rate_f,volume_ratio,pe_ttm,pb,ps_ttm,circ_mv", [1, 2, 3, 4, 5, 6, 12345]),
        ("net_mf_amount,buy_sm_amount,buy_lg_amount,buy_elg_amount", [-8, 2, 3, None if missing else 5]),
    )
    responses: list[HttpResponse] = []
    for fields, values in rows:
        table = {"fields": ["ts_code", "trade_date", *fields.split(",")], "items": [["600001.SH", key, *values]]}
        responses.append(HttpResponse(200, json.dumps({"code": 0, "data": table}).encode()))
    return responses


def test_v8_tushare_collection_uses_release_time_and_does_not_fill_gaps(tmp_path: Path) -> None:
    source, target = tmp_path / "universe.csv", tmp_path / "bars.panel"
    source.write_text("code,industry\n600001.SH,银行\n", encoding="utf-8")
    securities = ReadV8Securities(source)
    assert securities == (V8Security("600001", "银行"),)
    transport = Mock(spec=HttpTransport)

    def collect() -> None:
        FetchV8Panel(
            target,
            trade_dates=_CALENDAR,
            securities=securities,
            token="test_only",
            transport=transport,
            now=lambda: _OBSERVED,
            timeout_seconds=6.0,
        )

    transport.post.side_effect = _supplier(_CALENDAR[0], missing=True)
    with pytest.raises(ValueError, match="missing_field:moneyflow:.*:600001:buy_elg_amount"):
        collect()
    assert transport.post.call_count == 3 and not target.exists()
    transport.reset_mock()
    transport.post.side_effect = [response for day in _CALENDAR for response in _supplier(day)]
    collect()
    calls = transport.post.call_args_list
    assert [call.kwargs["json"]["api_name"] for call in calls] == ["daily", "daily_basic", "moneyflow"] * 68
    assert all(call.kwargs["timeout"] == 6 and call.kwargs["max_response_bytes"] > 0 for call in calls)
    assert calls[-1].kwargs["json"]["params"] == {"trade_date": "20261228"}
    assert b"test_only" not in target.read_bytes()
    receipt, rows = ReadV8DailyPanel(target, trade_dates=_CALENDAR, as_of=_OBSERVED)
    assert rows[0].available_at == receipt.observed_at == _OBSERVED
    assert (rows[0].vwap, rows[0].net_mf_amount, rows[0].float_market_cap) == (10, -8, 12345)
    with pytest.raises(FileExistsError):
        collect()
    assert transport.post.call_count == 204


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser()
    AddPanelParser(parser.add_subparsers(dest="command", required=True))
    return parser


def test_v8_panel_command_requires_one_source_and_no_http_for_import(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    parser = _parser()
    base = ["v8-panel", "--date", _OBSERVED.date().isoformat()]
    for options in ([], ["--source", "a", "--securities", "b"]):
        with pytest.raises(SystemExit):
            parser.parse_args([*base, *options])
    source = tmp_path / "private.csv"
    _csv(source, [_row(day) for day in _CALENDAR])
    args = parser.parse_args([*base, "--source", str(source), "--root", str(tmp_path)])
    runtime = LoadRuntimeSettings(PROJECT_ROOT / "config/runtime.json", offline=True)
    http = Mock(side_effect=AssertionError("must not access provider"))

    def run(calendar: tuple[date, ...]) -> int:
        return ExecutePanel(args, runtime, calendar, lambda: _OBSERVED, http, eligible_codes=_CODES)

    assert run(_CALENDAR[:-1]) == 1
    assert json.loads(capsys.readouterr().out)["failure"] == "v8_trade_calendar_invalid"
    extended = (_CALENDAR[0] - timedelta(days=7), *_CALENDAR, _CALENDAR[-1] + timedelta(days=1))
    assert run(extended) == 1
    assert json.loads(capsys.readouterr().out)["failure"] == "v8_eligible_coverage_short:0"
    assert not PanelPath(tmp_path, _CALENDAR[-1]).exists()
    with source.open("w", encoding="utf-8", newline="") as stream:
        writer = csv.writer(stream)
        writer.writerow(V8_PANEL_FIELDS)
        for day in _CALENDAR:
            row = _row(day)
            for code in sorted(_CODES):
                row[1] = code
                writer.writerow(row)
    assert run(extended) == 0
    daily = ReadV8Panel(PanelPath(tmp_path, _CALENDAR[-1]), trade_dates=_CALENDAR, as_of=_OBSERVED)
    assert len(daily.rows) == 68_000
    assert {bar.ts_code for bar in daily.rows} == _CODES
    out = capsys.readouterr().out
    assert json.loads(out)["row_count"] == 68_000 and str(tmp_path) not in out
    assert run(extended) == 1
    assert json.loads(capsys.readouterr().out)["failure"] == "v8_destination_exists"


def test_v8_panel_command_requires_supplier_configuration_and_hides_failure_details(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    source = tmp_path / "universe.csv"
    source.write_text("code,industry\n600001,银行\n", encoding="utf-8")
    args = _parser().parse_args(["v8-panel", "--date", "2026-12-28", "--securities", str(source)])
    runtime = LoadRuntimeSettings(PROJECT_ROOT / "config/runtime.json", offline=True)
    runtime = replace(runtime, data_paths=replace(runtime.data_paths, root=tmp_path))
    http = Mock()
    assert ExecutePanel(args, runtime, _CALENDAR, lambda: _OBSERVED, http, eligible_codes=_CODES) == 1
    assert json.loads(capsys.readouterr().out)["failure"] == "v8_tushare_not_configured"
    http.assert_not_called()
    supplier = replace(runtime.market_data.tushare, enabled=True, token="test_only")
    runtime = replace(runtime, market_data=replace(runtime.market_data, tushare=supplier))
    source.write_text("code,industry\n" + "".join(f"{code},银行\n" for code in sorted(_CODES)), encoding="utf-8")
    assert ExecutePanel(args, runtime, _CALENDAR, lambda: _OBSERVED, http, eligible_codes=_CODES - {"600001"}) == 1
    assert json.loads(capsys.readouterr().out)["failure"] == "v8_eligible_coverage_short:999"
    http.assert_not_called()
    transport = Mock(spec=HttpTransport)
    http.return_value = transport
    transport.__enter__ = Mock(return_value=transport)
    transport.__exit__ = Mock(return_value=False)
    transport.post.side_effect = OSError(f"test_only {source}")
    assert ExecutePanel(args, runtime, _CALENDAR, lambda: _OBSERVED, http, eligible_codes=_CODES) == 1
    transport.__exit__.assert_called_once()
    out = capsys.readouterr().out
    assert json.loads(out)["failure"] == "v8_panel_failed"
    assert str(tmp_path) not in out and "test_only" not in out
