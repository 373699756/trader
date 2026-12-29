"""Explicit V8 daily import or supplier collection. No implicit network fallback."""

from __future__ import annotations

import argparse
import json
import re
from collections.abc import Callable
from datetime import date, datetime
from pathlib import Path

from trader.download.infra.v8_panel import (
    V8_PANEL_DAYS,
    FetchV8Panel,
    ImportV8Panel,
    ReadV8Securities,
    RequireV8Coverage,
    V8PanelReceipt,
)
from trader.infra.http_contracts import HttpTransport
from trader.infra.settings import RuntimeSettings


def _parse_day(value: str) -> date:
    day = date.fromisoformat(value)
    if day.isoformat() != value:
        raise argparse.ArgumentTypeError("expected YYYY-MM-DD")
    return day


def AddPanelParser(subparsers: argparse._SubParsersAction) -> None:
    parser = subparsers.add_parser("v8-panel", help="Publish an immutable daily M-2-M input panel.")
    parser.add_argument("--date", required=True, type=_parse_day, metavar="YYYY-MM-DD")
    inputs = parser.add_mutually_exclusive_group(required=True)
    inputs.add_argument("--source", type=Path, metavar="CSV", help="Import complete local daily bars without HTTP.")
    inputs.add_argument(
        "--securities",
        type=Path,
        metavar="CSV",
        help="Fetch Tushare daily, daily_basic and moneyflow for a code,industry CSV (up to 204 requests).",
    )
    parser.add_argument("--root", type=Path, metavar="DIR", help="Output root, defaults to data/research/candidates.")


def PanelPath(root: Path, day: date) -> Path:
    return root / "panels" / f"{day.isoformat()}.panel"


def _publish(
    args: argparse.Namespace,
    runtime: RuntimeSettings,
    open_dates: tuple[date, ...],
    now: Callable[[], datetime],
    open_http: Callable[[], HttpTransport],
    eligible_codes: frozenset[str],
) -> V8PanelReceipt:
    day: date = args.date
    root: Path = args.root or runtime.data_paths.root / "research" / "candidates"
    destination = PanelPath(root, day)
    if destination.exists() or destination.is_symlink():
        raise FileExistsError("v8_destination_exists")
    if tuple(sorted(set(open_dates))) != open_dates or day not in open_dates:
        raise ValueError("v8_trade_calendar_invalid")
    end = open_dates.index(day) + 1
    if end < V8_PANEL_DAYS:
        raise ValueError("v8_trade_calendar_short")
    trade_dates = open_dates[end - V8_PANEL_DAYS:end]
    if args.source is not None:
        return ImportV8Panel(
            args.source,
            destination,
            trade_dates=trade_dates,
            observed_at=now(),
            eligible_codes=eligible_codes,
        )
    supplier = runtime.market_data.tushare
    if not supplier.enabled or not supplier.token.strip():
        raise ValueError("v8_tushare_not_configured")
    securities = ReadV8Securities(args.securities)
    RequireV8Coverage(frozenset(security.code for security in securities), eligible_codes)
    with open_http() as transport:
        return FetchV8Panel(
            destination,
            trade_dates=trade_dates,
            securities=securities,
            token=supplier.token,
            transport=transport,
            now=now,
            timeout_seconds=supplier.timeout_seconds,
            eligible_codes=eligible_codes,
        )


def ExecutePanel(
    args: argparse.Namespace,
    runtime: RuntimeSettings,
    open_dates: tuple[date, ...],
    now: Callable[[], datetime],
    open_http: Callable[[], HttpTransport],
    *,
    eligible_codes: frozenset[str],
) -> int:
    try:
        receipt = _publish(args, runtime, open_dates, now, open_http, eligible_codes)
    except (OSError, RuntimeError, ValueError) as error:
        reason = "v8_panel_failed"
        if isinstance(error, FileExistsError):
            reason = "v8_destination_exists"
        elif isinstance(error, ValueError) and re.fullmatch(r"v8_[a-z_]+(?::[a-z0-9_-]+)*", str(error)):
            reason = str(error)
        print(json.dumps({"status": "failed", "failure": reason, "category": type(error).__name__}))
        return 1
    print(json.dumps({
        "status": "published",
        "trade_date": receipt.trade_date.isoformat(),
        "observed_at": receipt.observed_at.isoformat(),
        "source_hash": receipt.source_hash,
        "row_count": receipt.row_count,
        "stock_count": receipt.stock_count,
    }, sort_keys=True))
    return 0


__all__ = [
    "AddPanelParser",
    "ExecutePanel",
    "PanelPath",
]
