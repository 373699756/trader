"""Explicit daily download into the history database. No model or board writes."""

from __future__ import annotations

import argparse
import json
import re
import sqlite3
import time
from collections.abc import Callable
from datetime import date, datetime
from pathlib import Path

from trader.download.infra.market_factors import FactorRow, MarketFactors
from trader.download.infra.reference_index import SQLiteReferenceIndex
from trader.download.infra.tencent_quotes import FetchTencentClose
from trader.download.infra.v8_panel import V8_PANEL_DAYS, DownloadFactorWindow
from trader.infra.http_contracts import HttpTransport
from trader.infra.settings import RuntimeSettings
from trader.infra.sqlite_policy import SQLiteIoPolicy


def AddPanelParser(subparsers: argparse._SubParsersAction) -> None:
    parser = subparsers.add_parser("v8-panel", help="Download missing daily factors into the history database.")
    parser.add_argument("--date", required=True, type=date.fromisoformat, metavar="YYYY-MM-DD")
    parser.add_argument("--table", choices=("daily", "daily_basic", "moneyflow"), help="Only download one table.")
    parser.add_argument("--root", type=Path, metavar="DIR", help="Use an isolated factor database under DIR.")


def ExecutePanel(
    args: argparse.Namespace,
    runtime: RuntimeSettings,
    open_dates: tuple[date, ...],
    now: Callable[[], datetime],
    open_http: Callable[[], HttpTransport],
    *,
    factors_path: Path,
    sqlite_policy: SQLiteIoPolicy,
) -> int:
    try:
        if tuple(sorted(set(open_dates))) != open_dates or args.date not in open_dates:
            raise ValueError("v8_trade_calendar_invalid")
        end = open_dates.index(args.date) + 1
        if end < V8_PANEL_DAYS:
            raise ValueError("v8_trade_calendar_short")
        store = MarketFactors(factors_path, sqlite_policy=sqlite_policy)
        with open_http() as transport:
            def tencent_close(day: date) -> tuple[FactorRow, ...]:
                reference = SQLiteReferenceIndex(runtime.data_paths.reference_database, sqlite_policy=sqlite_policy).read()
                if reference is None or day not in reference.open_dates:
                    raise ValueError("v8_tencent_reference_missing")
                return FetchTencentClose(
                    transport, codes=tuple(item.code for item in reference.eligible_universe),
                    day=day, now=now, timeout_seconds=runtime.market_data.candidate_timeout_seconds,
                )

            count = DownloadFactorWindow(
                store, open_dates[end - V8_PANEL_DAYS:end], runtime.market_data.tushare,
                transport, now, tencent_close=tencent_close, monotonic=time.monotonic,
                sleep=time.sleep, table=args.table,
            )
    except (OSError, RuntimeError, ValueError, sqlite3.Error) as error:
        reason = "v8_factor_download_failed"
        if isinstance(error, ValueError) and re.fullmatch(r"v8_[a-z0-9_]+(?::[a-z0-9_-]+)*", str(error)):
            reason = str(error)
        print(json.dumps({"status": "failed", "failure": reason, "category": type(error).__name__}))
        return 1
    print(json.dumps({
        "status": "downloaded", "trade_date": args.date.isoformat(), "fetched_batches": count,
        "trade_days": V8_PANEL_DAYS, "table": args.table or "all",
    }, sort_keys=True))
    return 0


__all__ = ["AddPanelParser", "ExecutePanel"]
