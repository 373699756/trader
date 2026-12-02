"""AkShare calendar SDK and DataFrame decoding have one owner."""

from __future__ import annotations

import json
from collections.abc import Callable
from datetime import date
from importlib.metadata import PackageNotFoundError, distribution
from pathlib import Path

from trader.download.application.progress_message import ProgressField, ProgressLevel, ProgressMessage, ProgressTask
from trader.infra.isolated_call import IsolatedCall


class AkshareCalendarTimeoutError(TimeoutError):
    """Identify the bounded calendar preparation call without exposing SDK details."""

    def __init__(self, timeout_seconds: float) -> None:
        super().__init__("akshare_sina_calendar_timeout")
        self.timeout_seconds = timeout_seconds


def FetchAkshareCalendar(
    timeout_seconds: float,
    *,
    observed_on: date,
    execute: IsolatedCall,
    report: Callable[[ProgressMessage], None] | None = None,
) -> tuple[date, ...]:
    try:
        payload = execute(_read_calendar, timeout_seconds)
        return tuple(date.fromisoformat(value) for value in payload.decode("ascii").splitlines())
    except TimeoutError as exc:
        days = _packaged_calendar(observed_on)
        if not days:
            raise AkshareCalendarTimeoutError(timeout_seconds) from exc
        if report is not None:
            report(ProgressMessage(
                (ProgressField(f"新浪在线日历超时，采用 AkShare 随包日历，覆盖至 {days[-1]}", ProgressLevel.WARNING),),
                task=ProgressTask("参考", "交易日历", "交易日历"), immediate=True,
            ))
        return days


def _packaged_calendar(observed_on: date) -> tuple[date, ...]:
    try:
        resource = distribution("akshare").locate_file("akshare/file_fold/calendar.json")
        if not isinstance(resource, Path):
            return ()
        with resource.open("rb") as stream:
            # The vendor file contains one quoted YYYYMMDD per session.
            payload = stream.read(512_001)
        if len(payload) > 512_000:
            return ()
        values = json.loads(payload)
        if not isinstance(values, list) or not 1 <= len(values) <= 20_000:
            return ()
        days = []
        for value in values:
            if not isinstance(value, str) or len(value) != 8 or not value.isascii() or not value.isdigit():
                return ()
            days.append(date(int(value[:4]), int(value[4:6]), int(value[6:])))
    except (OSError, PackageNotFoundError, ValueError):
        return ()
    if days != sorted(set(days)) or days[0] != date(1990, 12, 19) or not days[0] <= observed_on <= days[-1]:
        return ()
    return tuple(days)


def _read_calendar() -> bytes:
    import akshare

    frame = akshare.tool_trade_date_hist_sina()
    if "trade_date" not in frame.columns:
        raise ValueError("calendar_schema_invalid")
    days = sorted({date.fromisoformat(str(value)[:10]) for value in frame["trade_date"]})
    return "\n".join(day.isoformat() for day in days).encode("ascii")


__all__ = ["AkshareCalendarTimeoutError", "FetchAkshareCalendar"]
