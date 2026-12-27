"""AkShare calendar SDK and DataFrame decoding have one owner."""

from __future__ import annotations

import json
from collections.abc import Callable
from datetime import date
from importlib.metadata import PackageNotFoundError, distribution
from pathlib import Path

from trader.download.application.prepare_reference import ReferenceCalendarSourceError
from trader.download.application.progress_message import ProgressField, ProgressLevel, ProgressMessage, ProgressTask
from trader.download.domain.exchange_calendar import (
    PREDICTION_CALENDAR_SESSIONS,
    ExtendPublishedCalendar,
    FutureSessionCount,
    PreservesCalendar,
)
from trader.infra.isolated_call import IsolatedCall

# RunIsolatedCall passes the worker's exception type, never a supplier response.
_SDK_TIMEOUTS = frozenset({
    "sdk_failed_TimeoutError", "sdk_failed_Timeout", "sdk_failed_ConnectTimeout", "sdk_failed_ReadTimeout",
})
_SDK_CONNECTION_FAILURES = frozenset({
    "sdk_failed_ConnectionError", "sdk_failed_ConnectionAbortedError", "sdk_failed_ConnectionRefusedError",
    "sdk_failed_ConnectionResetError", "sdk_failed_ProxyError",
})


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
    except (TimeoutError, ConnectionError, RuntimeError) as exc:
        timeout = isinstance(exc, TimeoutError) or str(exc) in _SDK_TIMEOUTS
        if not timeout and not isinstance(exc, ConnectionError) and str(exc) not in _SDK_CONNECTION_FAILURES:
            raise
        fallback = _covered_calendar(
            _packaged_calendar(), observed_on, report, package_reason="超时" if timeout else "连接失败",
        )
        if fallback:
            return fallback
        if timeout:
            raise AkshareCalendarTimeoutError(timeout_seconds) from exc
        raise ReferenceCalendarSourceError("calendar_connection_failed") from exc
    try:
        online = tuple(date.fromisoformat(value) for value in payload.decode("ascii").splitlines())
    except ValueError as exc:
        raise ReferenceCalendarSourceError("calendar_schema_invalid") from exc
    if not online or len(online) > 20_000 or online[0] > observed_on or online != tuple(sorted(set(online))):
        raise ReferenceCalendarSourceError("calendar_schema_invalid")
    if FutureSessionCount(online, observed_on) >= PREDICTION_CALENDAR_SESSIONS:
        return online
    package = _packaged_calendar()
    selected = online
    reason = None
    if package and package[0] == online[0] and package[-1] > online[-1] and PreservesCalendar(package, online):
        selected = package
        reason = f"仅覆盖至 {online[-1]}"
    result = _covered_calendar(selected, observed_on, report, package_reason=reason)
    if not result:
        raise ReferenceCalendarSourceError("calendar_coverage_expired")
    return result


def _covered_calendar(
    days: tuple[date, ...], observed_on: date, report: Callable[[ProgressMessage], None] | None, *,
    package_reason: str | None,
) -> tuple[date, ...]:
    if not days or days[0] > observed_on:
        return ()
    try:
        extended = ExtendPublishedCalendar(days, observed_on)
    except ValueError as exc:
        if str(exc) != "exchange_calendar_conflict":
            raise
        _warn(report, "交易日历与已公布的交易所安排冲突，拒绝本次刷新")
        raise ReferenceCalendarSourceError("exchange_calendar_conflict") from exc
    if extended[-1] < observed_on:
        return ()
    if package_reason:
        _warn(report, f"新浪在线日历{package_reason}，取得 AkShare 随包日历，覆盖至 {days[-1]}")
    if len(extended) > len(days):
        _warn(report, f"按沪深交易所2027年休市安排补齐交易日历，覆盖至 {extended[-1]}")
    return extended


def _warn(report: Callable[[ProgressMessage], None] | None, text: str) -> None:
    if report is not None:
        report(ProgressMessage(
            (ProgressField(text, ProgressLevel.WARNING),),
            task=ProgressTask("参考", "交易日历", "交易日历"), immediate=True,
        ))


def _packaged_calendar() -> tuple[date, ...]:
    # Check the observation date only after applying any published exchange extension.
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
    if days != sorted(set(days)) or days[0] != date(1990, 12, 19):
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
