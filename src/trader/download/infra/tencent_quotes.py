"""Tencent full-market and targeted quote protocol."""

from __future__ import annotations

import re
from collections.abc import Callable, Iterator, Mapping
from datetime import datetime
from zoneinfo import ZoneInfo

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
        raise ValueError("tencent_quote_shard_invalid")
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


def TencentQuoteRows(payload: bytes, codes: tuple[str, ...]) -> Iterator[Mapping[str, str]]:
    """Match outer and inner symbols before projecting the supplier's numbered fields."""
    requested = {TencentSymbol(code): code for code in codes}
    text = payload.decode("gb18030", errors="replace")
    for match in _RECORD.finditer(text):
        fields = match[2].split("~")
        if len(fields) < 50 or requested.get(match[1]) != fields[2]:
            continue
        yield {str(index): value for index, value in enumerate(fields)}


def TencentQuoteTime(raw: str) -> datetime | None:
    raw = raw.strip()
    if re.fullmatch(r"[0-9]{14}", raw) is None:
        return None
    try:
        parsed = datetime.strptime(raw, "%Y%m%d%H%M%S")
    except ValueError:
        return None
    return parsed.replace(tzinfo=_SHANGHAI)


__all__ = [
    "RequestTencentQuotes",
    "TencentQuoteRows",
    "TencentQuoteShards",
    "TencentQuoteTime",
    "TencentSymbol",
]
