"""Single Tencent daily wire protocol, including proven neutral adjustments."""

from __future__ import annotations

import json
import math
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from datetime import date, datetime, time
from decimal import Decimal, InvalidOperation
from time import monotonic as monotonic_seconds
from typing import Literal

from trader.download.domain.price_review import PriceReviewRequestBudgetPort
from trader.infra.http_contracts import HttpCancelled, HttpTransport

_ENDPOINTS = {
    "proxy": "https://proxy.finance.qq.com/ifzqgtimg/appstock/app/newfqkline/get",
    "direct": "https://web.ifzq.gtimg.cn/appstock/app/newfqkline/get",
}


@dataclass(frozen=True)
class TencentDailyQuery:
    symbol: str
    start: date
    end: date
    mode: Literal["bfq", "qfq"]
    count: int


@dataclass(frozen=True)
class TencentDailyRow:
    day: date
    open_price: float | None
    close: float | None
    high: float | None
    low: float | None
    volume: float | None
    amount: float | None
    turnover_rate: float | None
    turnover_valid: bool
    preclose: float | None = None
    pct_change: float | None = None
    requires_raw_match: bool = False

    def has_price_evidence(self, raw: tuple[float | None, ...] | None) -> bool:
        """A neutral day substitutes for qfqday only with matching raw OHLC."""
        return not self.requires_raw_match or (
            raw is not None and None not in raw and raw == (self.open_price, self.close, self.high, self.low)
        )

    def prices(self) -> tuple[float, float, float, float]:
        if self.open_price is None or self.close is None or self.high is None or self.low is None:
            raise ValueError("tencent_daily_row_fields_missing")
        return self.open_price, self.close, self.high, self.low


def TencentSharesPerUnit(symbol: str) -> float:
    """Convert Tencent day[5], qfqday[5] and quote[6] to shares for one exchange symbol."""
    return 1.0 if symbol.startswith(("sh688", "sh689")) else 100.0


def TencentDailyRequest(query: TencentDailyQuery, host: str) -> tuple[str, dict[str, str]]:
    if host not in _ENDPOINTS:
        raise ValueError("Tencent history host must be proxy or direct")
    return _ENDPOINTS[host], {
        "_var": f"kline_day{query.mode}{query.end.year}",
        "param": f"{query.symbol},day,{query.start.isoformat()},{query.end.isoformat()},{query.count},{query.mode}",
    }


def DecodeTencentDailyPayload(text: str) -> object:
    marker = text.find("={")
    return json.loads(text[marker + 1 :] if marker >= 0 else text)


def FetchTencentDailyRows(
    transport: HttpTransport,
    query: TencentDailyQuery,
    *,
    host: str,
    timeout_seconds: float,
    cancel_requested: Callable[[], bool] | None = None,
    observe_suspension: Callable[[date], None] | None = None,
    request_budget: PriceReviewRequestBudgetPort | None = None,
    observe_request: Callable[[float, bool], None] | None = None,
    monotonic: Callable[[], float] = monotonic_seconds,
) -> tuple[TencentDailyRow, ...]:
    """Report the HTTP call and status check before decoding qualified rows."""
    url, params = TencentDailyRequest(query, host)
    if request_budget is not None:
        timeout_seconds = request_budget.reserve_request(timeout_seconds)
    try:
        started = monotonic() if observe_request is not None else None
        succeeded = False
        try:
            response = transport.get(
                url,
                params=params,
                timeout=timeout_seconds,
                headers={"User-Agent": "Mozilla/5.0", "Referer": "https://gu.qq.com/"},
                cancel_requested=cancel_requested,
            )
            response.raise_for_status()
            succeeded = True
        finally:
            if observe_request is not None and started is not None:
                observe_request(monotonic() - started, succeeded)
        payload = DecodeTencentDailyPayload(response.text)
        rows = _daily_rows(payload, query)
        if observe_suspension is not None and not any(row.day == query.end for row in rows):
            day = _suspended_day(payload, query)
            if day is not None:
                observe_suspension(day)
    except HttpCancelled:
        raise
    except (OSError, ValueError):
        if request_budget is not None:
            request_budget.check_deadline()
        raise
    if request_budget is not None:
        request_budget.check_deadline()
    return rows


def _suspended_day(payload: object, query: TencentDailyQuery) -> date | None:
    if not isinstance(payload, Mapping):
        return None
    quotes_by_symbol = payload.get("data")
    stock = quotes_by_symbol.get(query.symbol) if isinstance(quotes_by_symbol, Mapping) else None
    quotes = stock.get("qt") if isinstance(stock, Mapping) else None
    fields = quotes.get(query.symbol) if isinstance(quotes, Mapping) else None
    if (
        not isinstance(fields, list)
        or len(fields) <= 40
        or fields[2] != query.symbol[2:]
        or fields[40] != "S"
        or not isinstance(fields[30], str)
        or len(fields[30]) != 14
        or not fields[30].isdigit()
    ):
        return None
    try:
        observed = datetime.strptime(fields[30], "%Y%m%d%H%M%S")
        no_trades = all(Decimal(str(fields[index])).is_zero() for index in (5, 6, 33, 34, 37))
    except (ValueError, InvalidOperation):
        return None
    # Tencent's own quote page maps full-quote field 40, S, to 停牌. A current
    # halt alone does not establish a full historical session or an intraday bar.
    return query.end if observed.date() == query.end and observed.time() >= time(15) and no_trades else None


def DecodeTencentDailyRows(text: str, query: TencentDailyQuery) -> tuple[TencentDailyRow, ...]:
    return _daily_rows(DecodeTencentDailyPayload(text), query)


def _daily_rows(payload: object, query: TencentDailyQuery) -> tuple[TencentDailyRow, ...]:
    values, requires_raw_match = _rows(payload, query)
    shares_per_unit = TencentSharesPerUnit(query.symbol)
    rows = tuple(_row(row, requires_raw_match, shares_per_unit) for row in values)
    if query.mode != "bfq" or not isinstance(payload, Mapping):
        return rows
    quotes_by_symbol = payload.get("data")
    stock = quotes_by_symbol.get(query.symbol) if isinstance(quotes_by_symbol, Mapping) else None
    quotes = stock.get("qt") if isinstance(stock, Mapping) else None
    fields = quotes.get(query.symbol) if isinstance(quotes, Mapping) else None
    if (
        not isinstance(fields, list)
        or len(fields) <= 40
        or fields[2] != query.symbol[2:]
        or fields[40] == "S"
        or not isinstance(fields[30], str)
        or len(fields[30]) != 14
        or not fields[30].isdigit()
    ):
        return rows
    try:
        observed = datetime.strptime(fields[30], "%Y%m%d%H%M%S")
    except ValueError:
        return rows
    if observed.date() != query.end or observed.time() < time(15):
        return rows
    preclose, pct_change = _number(fields[4]), _number(fields[32])
    if preclose is None or preclose <= 0 or pct_change is None:
        return rows
    result = []
    for row in rows:
        prices = (row.close, row.open_price, row.high, row.low)
        if (
            row.day != observed.date()
            or row.close is None
            or row.close <= 0
            or row.volume is None
            or row.volume <= 0
            or len(set(prices)) != 1
            or prices != tuple(_number(fields[index]) for index in (3, 5, 33, 34))
            or row.volume != _number(fields[6], shares_per_unit)
            or not math.isclose(pct_change, (row.close / preclose - 1.0) * 100.0, rel_tol=0.0, abs_tol=0.01)
        ):
            result.append(row)
            continue
        # These are the source's same-session raw facts, never an inferred
        # previous bar or an adjustment of a qfq price. Older days stay unknown.
        result.append(replace(row, preclose=preclose, pct_change=pct_change))
    return tuple(result)


def _rows(payload: object, query: TencentDailyQuery) -> tuple[list[object], bool]:
    if not isinstance(payload, Mapping) or payload.get("code", 0) != 0:
        raise ValueError("tencent_daily_response_rejected")
    quotes_by_symbol = payload.get("data")
    stock = quotes_by_symbol.get(query.symbol) if isinstance(quotes_by_symbol, Mapping) else None
    if not isinstance(stock, Mapping):
        raise ValueError("tencent_daily_stock_data_missing")
    rows = stock.get("qfqday" if query.mode == "qfq" else "day")
    requires_raw_match = query.mode == "qfq" and rows is None
    if requires_raw_match:
        neutral = stock.get("day")
        if isinstance(neutral, list) and neutral and all(_neutral_adjustment(row) for row in neutral):
            rows = neutral
        elif neutral is not None:
            raise ValueError("tencent_daily_qualified_rows_missing")
    if not isinstance(rows, list) or len(rows) > query.count + 1:
        raise ValueError("tencent_daily_response_shape_invalid")
    return rows, requires_raw_match


def _neutral_adjustment(row: object) -> bool:
    return (
        isinstance(row, list)
        and len(row) >= 11
        and isinstance(row[6], Mapping)
        and not row[6]
        and _finite_zero(row[9])
        and _finite_zero(row[10])
    )


def _finite_zero(value: object) -> bool:
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        return False
    try:
        number = Decimal(str(value))
    except InvalidOperation:
        return False
    return number.is_finite() and number.is_zero()


def _number(value: object, scale: float = 1.0) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        return None
    try:
        number = float(value) * scale
    except ValueError:
        return None
    return number if math.isfinite(number) else None


def _row(value: object, requires_raw_match: bool, shares_per_unit: float) -> TencentDailyRow:
    if not isinstance(value, list) or not value or not isinstance(value[0], str):
        raise ValueError("tencent_daily_row_invalid")
    day = date.fromisoformat(value[0])
    if len(value) < 9:
        return TencentDailyRow(day, None, None, None, None, None, None, None, False)
    turnover = _number(value[7])
    return TencentDailyRow(
        day,
        _number(value[1]),
        _number(value[2]),
        _number(value[3]),
        _number(value[4]),
        _number(value[5], shares_per_unit),
        _number(value[8], 10000.0),
        turnover,
        value[7] in (None, "") or turnover is not None,
        requires_raw_match=requires_raw_match,
    )


__all__ = [
    "DecodeTencentDailyPayload",
    "DecodeTencentDailyRows",
    "FetchTencentDailyRows",
    "TencentDailyQuery",
    "TencentDailyRequest",
    "TencentDailyRow",
    "TencentSharesPerUnit",
]
