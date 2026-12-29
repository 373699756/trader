"""Whole-market factor downloads with a simulated supplier and an isolated SQLite database."""

import argparse
import json
from dataclasses import replace
from datetime import date, datetime, timedelta
from pathlib import Path
from unittest.mock import MagicMock, Mock
from zoneinfo import ZoneInfo

import pytest

from tests.helpers.shared.configuration import PROJECT_ROOT
from trader.download.entrypoints.v8_panel import AddPanelParser, ExecutePanel
from trader.download.infra.market_factors import FactorRow, MarketFactors
from trader.download.infra.v8_panel import DownloadFactorWindow
from trader.infra.http_contracts import HttpResponse, HttpTransport
from trader.infra.settings import LoadRuntimeSettings
from trader.infra.settings.models import TushareSettings
from trader.infra.sqlite_policy import SQLiteIoPolicy

_NOW = datetime(2026, 12, 29, 17, tzinfo=ZoneInfo("Asia/Shanghai"))
_DATES = tuple(
    day for day in (_NOW.date() - timedelta(days=i) for i in reversed(range(105))) if day.weekday() < 5
)[-69:]
_POLICY = SQLiteIoPolicy(2, 64, 64, "PASSIVE")
_SUPPLIER = TushareSettings(True, 2000, 6.0, token="test_only")
_TABLES = {
    "daily": (("pre_close", "pct_chg", "vol"), (10.0, -0.5, 200.0)),
    "daily_basic": (("turnover_rate_f", "volume_ratio", "pe_ttm", "pb", "ps_ttm", "circ_mv"),
                    (1.2, 1.3, 10.0, 2.0, 3.0, 12000.0)),
    "moneyflow": (("net_mf_amount", "buy_sm_amount", "buy_lg_amount", "buy_elg_amount"), (-4.0, 3.0, 1.0, 0.0)),
}


def _response(payload: object) -> HttpResponse:
    return HttpResponse(200, json.dumps(payload).encode())


def _batch(source: str, day: date) -> HttpResponse:
    fields, values = _TABLES[source]
    stamp = day.strftime("%Y%m%d")
    # Return a different column order and a second issuer missing one value.
    return _response({"code": 0, "data": {
        "fields": ["ts_code", *reversed(fields), "trade_date"],
        "items": [
            ["600001.SH", *reversed(values), stamp],
            ["000001.SZ", None, *reversed(values[:-1]), stamp],
        ],
    }})


def test_resume_by_source_then_fetch_only_one_new_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("trader.download.infra.v8_panel._MIN_ELIGIBLE", 1)
    path = tmp_path / "daily_factors.sqlite3"
    transport = Mock(spec=HttpTransport)
    pause = Mock()
    tencent = Mock(return_value=(FactorRow("600001", _TABLES["daily"][1]),))

    def run(days: tuple[date, ...], table: str | None = None) -> int:
        fetched = DownloadFactorWindow(
            MarketFactors(path, sqlite_policy=_POLICY), days, _SUPPLIER, transport,
            lambda: _NOW, tencent_close=tencent, monotonic=lambda: 0.0, sleep=pause, table=table,
        )
        assert type(fetched) is int
        return fetched

    window = _DATES[:-1]
    deliveries = [(source, day) for source in _TABLES for day in reversed(window)]
    transport.post.side_effect = [_batch(*deliveries[0]), OSError("interrupted")]
    with pytest.raises(OSError, match="interrupted"):
        run(window)
    assert transport.post.call_count == 2
    pause.assert_called_once_with(60.0 / 199)
    store = MarketFactors(path, sqlite_policy=_POLICY)
    assert store.has_batch(window[-1], "daily", as_of=_NOW)
    assert not store.has_batch(window[-2], "daily", as_of=_NOW)
    transport.reset_mock()
    transport.post.side_effect = [_batch(*item) for item in deliveries[1:]]
    assert run(window) == 203
    assert run(window) == 0
    for call, (source, day) in zip(transport.post.call_args_list, deliveries[1:], strict=True):
        fields, _ = _TABLES[source]
        assert call.args == ("https://api.tushare.pro",)
        assert call.kwargs["timeout"] == 6 and call.kwargs["max_response_bytes"] == 8 * 1024 * 1024
        assert call.kwargs["json"] == {
            "api_name": source, "token": _SUPPLIER.token, "params": {"trade_date": day.strftime("%Y%m%d")},
            "fields": ",".join(("trade_date", "ts_code", *fields)),
        }
    transport.reset_mock()
    tencent.assert_not_called()
    transport.post.side_effect = [_batch(source, _DATES[-1]) for source in ("daily_basic", "moneyflow")]
    assert run(_DATES[1:], "daily") == 1
    transport.post.assert_not_called()
    tencent.assert_called_once_with(_DATES[-1])
    assert not store.has_batch(_DATES[-1], "daily_basic", as_of=_NOW)
    assert run(_DATES[1:]) == 2
    assert transport.post.call_count == 2
    tencent.assert_called_once()
    for source, (_, values) in _TABLES.items():
        batch = store.read(_DATES[-1], source, as_of=_NOW)
        assert batch is not None and batch.observed_at == _NOW
        assert batch.provider == ("tencent" if source == "daily" else "tushare")
        assert batch.rows == (FactorRow("600001", values),)
    assert all(item.name.startswith(path.name) for item in tmp_path.iterdir())
    assert _SUPPLIER.token.encode() not in path.read_bytes()


@pytest.mark.parametrize(("case", "error"), (
    ("duplicate", "duplicate"), ("empty", "table_empty"), ("pagination", "schema_or_limit"),
    ("truncated", "schema_or_limit"), ("wrong_date", "row_invalid"), ("wrong_exchange", "stock_exchange_invalid"),
    ("missing", "coverage_short"), ("bool", "field_invalid"), ("nan", "number_invalid"),
    ("bad_json", "response_invalid"), ("clock", "clock_regressed"),
    ("权限不足", "permission"), ("每分钟访问次数超限", "rate_limit"),
))
def test_failed_source_does_not_publish_a_partial_batch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str, error: str,
) -> None:
    monkeypatch.setattr("trader.download.infra.v8_panel._MIN_ELIGIBLE", 1)
    stamp = _NOW.strftime("%Y%m%d")
    fields = ["trade_date", "ts_code", "pre_close", "pct_chg", "vol"]
    row: list[object] = [stamp, "600001.SH", "10", "-0.5", "200"]
    rows = [row]
    if case == "duplicate":
        rows.append([stamp, "600001", *row[2:]])
    elif case == "empty":
        rows.clear()
    elif case == "truncated":
        rows *= 6000
    elif case == "wrong_date":
        row[0] = "20261228"
    elif case == "wrong_exchange":
        row[1] = "600001.SZ"
    elif case in ("missing", "bool", "nan"):
        row[2] = {"missing": None, "bool": True, "nan": "NaN"}[case]
    response = _response({"code": 0, "data": {"fields": fields, "items": rows, "has_more": case == "pagination"}})
    if case == "bad_json":
        response = HttpResponse(200, b"{")
    elif not case.isascii():
        response = _response({"code": -1, "msg": case})
    transport = Mock(spec=HttpTransport)
    transport.post.return_value = response
    clock = Mock(side_effect=[_NOW + timedelta(days=1), _NOW])
    with pytest.raises(ValueError, match=error):
        DownloadFactorWindow(
            MarketFactors(tmp_path / "daily_factors.sqlite3", sqlite_policy=_POLICY),
            _DATES[1:], _SUPPLIER, transport, clock, tencent_close=Mock(), monotonic=lambda: 0.0, sleep=Mock(),
        )
    transport.post.assert_called_once()
    assert not tuple(tmp_path.iterdir())


def test_tencent_failure_cannot_trigger_a_second_supplier(tmp_path: Path) -> None:
    transport = Mock(spec=HttpTransport)
    tencent = Mock(side_effect=OSError("unavailable"))
    with pytest.raises(OSError, match="unavailable"):
        DownloadFactorWindow(
            MarketFactors(tmp_path / "daily_factors.sqlite3", sqlite_policy=_POLICY),
            _DATES[1:], replace(_SUPPLIER, enabled=False, token=""), transport, lambda: _NOW,
            tencent_close=tencent, monotonic=lambda: 0.0, sleep=Mock(),
        )
    tencent.assert_called_once_with(_DATES[-1])
    transport.post.assert_not_called()
    assert not tuple(tmp_path.iterdir())


def test_command_only_accepts_a_date_and_database_root_and_reports_safe_errors(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    parser = argparse.ArgumentParser()
    AddPanelParser(parser.add_subparsers(dest="command", required=True))
    day = _DATES[-2]
    options = ["v8-panel", "--date", day.isoformat(), "--root", str(tmp_path)]
    for flag in ("--source", "--securities", "--indicators", "--moneyflow", "--prepare"):
        with pytest.raises(SystemExit):
            parser.parse_args([*options, flag] if flag == "--prepare" else [*options, flag, "input.csv"])
    args = parser.parse_args(options)
    assert args.root == tmp_path
    runtime = LoadRuntimeSettings(PROJECT_ROOT / "config/runtime.json", offline=True)
    runtime = replace(runtime, market_data=replace(runtime.market_data, tushare=_SUPPLIER))
    transport = MagicMock(spec=HttpTransport)
    transport.__enter__.return_value = transport
    open_http = Mock(return_value=transport)

    def run(calendar: tuple[date, ...]) -> int:
        status = ExecutePanel(
            args, runtime, calendar, lambda: _NOW, open_http,
            factors_path=tmp_path / "daily_factors.sqlite3", sqlite_policy=_POLICY,
        )
        assert type(status) is int
        return status

    assert run(_DATES[1:]) == 1
    assert json.loads(capsys.readouterr().out)["failure"] == "v8_trade_calendar_short"
    assert run(tuple(reversed(_DATES))) == 1
    assert json.loads(capsys.readouterr().out)["failure"] == "v8_trade_calendar_invalid"
    open_http.assert_not_called()
    transport.post.side_effect = OSError(f"{_SUPPLIER.token} {tmp_path}")
    assert run(_DATES) == 1
    output = capsys.readouterr().out
    assert json.loads(output)["failure"] == "v8_factor_download_failed"
    assert str(tmp_path) not in output and _SUPPLIER.token not in output
    transport.__exit__.assert_called_once()
    download = Mock(return_value=3)
    monkeypatch.setattr("trader.download.entrypoints.v8_panel.DownloadFactorWindow", download)
    assert run(_DATES) == 0
    assert download.call_args.args[1:4] == (_DATES[:-1], _SUPPLIER, transport)
    assert json.loads(capsys.readouterr().out) == {
        "status": "downloaded", "trade_date": day.isoformat(), "trade_days": 68, "fetched_batches": 3, "table": "all",
    }
    assert not tuple(tmp_path.iterdir())
