"""Shared Tencent quote protocol and same-session closing observations."""

from __future__ import annotations

import math
import re
from collections.abc import Callable, Iterator, Mapping
from datetime import date, datetime, time
from zoneinfo import ZoneInfo

from trader.download.infra.market_factors import FactorRow, ValidateFactorRow
from trader.download.infra.tencent_daily import TencentSharesPerUnit
from trader.infra.clock.shanghai import InShanghaiTime
from trader.infra.http_contracts import HttpTransport

_SHANGHAI = ZoneInfo("Asia/Shanghai")
_SHARD_SIZE = 120
_RECORD = re.compile(r'(?:\A|(?<=;))\s*v_((?:sh|sz)[0-9]{6})="([^"]*)";')


def TencentSymbol(code: str) -> str:
    return ("sh" if code.startswith("6") else "sz") + code


def TencentQuoteShards(codes: tuple[str, ...]) -> tuple[tuple[str, ...], ...]:
    return tuple(codes[start : start + _SHARD_SIZE] for start in range(0, len(codes), _SHARD_SIZE))


def RequestTencentQuotes(
    transport: HttpTransport,
    codes: tuple[str, ...],
    *,
    timeout_seconds: float,
    deadline: float | None = None,
    cancel_requested: Callable[[], bool] | None = None,
) -> bytes:
    """Issue exactly one bounded request on the caller's transport."""
    if not 1 <= len(codes) <= _SHARD_SIZE or any(re.fullmatch(r"[0-9]{6}", code) is None for code in codes):
        raise ValueError("v8_tencent_shard_invalid")
    response = transport.get(
        "https://qt.gtimg.cn/q=" + ",".join(TencentSymbol(code) for code in codes),
        headers={"User-Agent": "Mozilla/5.0", "Referer": "https://gu.qq.com/"},
        timeout=timeout_seconds,
        deadline=deadline,
        cancel_requested=cancel_requested,
        max_response_bytes=1024 * 1024,
    )
    response.raise_for_status()
    return response.content


def TencentQuoteRows(
    payload: bytes, codes: tuple[str, ...], *, require_all: bool = False,
) -> Iterator[Mapping[str, str]]:
    """Match outer and inner symbols before projecting the supplier's numbered fields."""
    requested = {TencentSymbol(code): code for code in codes}
    text = payload.decode("gb18030", errors="replace")
    seen: set[str] = set()
    end = 0
    for match in _RECORD.finditer(text):
        fields = match[2].split("~")
        if len(fields) < 50 or requested.get(match[1]) != fields[2]:
            if require_all:
                raise ValueError("v8_tencent_row_invalid")
            continue
        if require_all:
            if match.start() != end:
                raise ValueError("v8_tencent_response_invalid")
            if fields[2] in seen:
                raise ValueError("v8_tencent_duplicate")
            seen.add(fields[2])
            end = match.end()
        yield {str(index): value for index, value in enumerate(fields)}
    if require_all and (len(seen) != len(codes) or text[end:].strip()):
        raise ValueError("v8_tencent_response_incomplete")


def TencentQuoteTime(raw: str) -> datetime | None:
    raw = raw.strip()
    if re.fullmatch(r"[0-9]{14}", raw) is None:
        return None
    try:
        parsed = datetime.strptime(raw, "%Y%m%d%H%M%S")
    except ValueError:
        return None
    return parsed.replace(tzinfo=_SHANGHAI)


def _number(raw: str) -> float:
    if not raw or raw.strip() != raw or "_" in raw:
        raise ValueError("v8_tencent_number_invalid")
    try:
        value = float(raw)
    except ValueError:
        raise ValueError("v8_tencent_number_invalid") from None
    if not math.isfinite(value):
        raise ValueError("v8_tencent_number_invalid")
    return value


def _closing_row(fields: Mapping[str, str], close: datetime, received_at: datetime) -> FactorRow | None:
    if fields["40"] == "S":
        return None
    source = TencentQuoteTime(fields["30"])
    if source is None:
        raise ValueError("v8_tencent_time_invalid")
    if source.date() != close.date() or not close <= source <= received_at:
        return None
    # The first two ticks may carry pre-auction prices until a fresh receipt at +30s.
    if (source - close).total_seconds() < 2 and (received_at - close).total_seconds() < 30:
        return None
    code = fields["2"]
    price = _number(fields["3"])
    previous = _number(fields["4"])
    change = _number(fields["32"])
    shares = _number(fields["6"]) * TencentSharesPerUnit(TencentSymbol(code))
    volume = shares / 100
    row = FactorRow(code, (previous, change, volume))
    ValidateFactorRow("daily", row)
    if price <= 0 or not math.isclose((price / previous - 1) * 100, change, rel_tol=0.0, abs_tol=0.01):
        raise ValueError("v8_tencent_change_mismatch")
    return row


def FetchTencentClose(
    transport: HttpTransport,
    *,
    codes: tuple[str, ...],
    day: date,
    now: Callable[[], datetime],
    timeout_seconds: float,
) -> tuple[FactorRow, ...]:
    """Collect visible close rows in code order. Never carry a stale quote into a later day."""
    if (
        not 1 <= len(codes) <= 10_000
        or any(re.fullmatch(r"[036][0-9]{5}", code) is None for code in codes)
        or len(frozenset(codes)) != len(codes)
    ):
        raise ValueError("v8_tencent_codes_invalid")
    if type(day) is not date or day.weekday() >= 5:
        raise ValueError("v8_tencent_day_invalid")
    if not math.isfinite(timeout_seconds) or timeout_seconds <= 0:
        raise ValueError("v8_tencent_timeout_invalid")
    close = datetime.combine(day, time(15), tzinfo=_SHANGHAI)
    observed = InShanghaiTime(now())
    if observed < close:
        raise ValueError("v8_market_not_closed")
    if observed.date() != day:
        raise ValueError("v8_tencent_day_invalid")
    rows: list[FactorRow] = []
    for shard in TencentQuoteShards(tuple(sorted(codes))):
        payload = RequestTencentQuotes(transport, shard, timeout_seconds=timeout_seconds)
        received = InShanghaiTime(now())
        if received < observed:
            raise ValueError("v8_provider_clock_regressed")
        if received.date() != day:
            raise ValueError("v8_tencent_day_invalid")
        observed = received
        for fields in TencentQuoteRows(payload, shard, require_all=True):
            row = _closing_row(fields, close, received)
            if row is not None:
                rows.append(row)
    return tuple(sorted(rows, key=lambda item: item.code))


__all__ = [
    "FetchTencentClose",
    "RequestTencentQuotes",
    "TencentQuoteRows",
    "TencentQuoteShards",
    "TencentQuoteTime",
    "TencentSymbol",
]
