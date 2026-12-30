"""Download missing market facts and join them to the published history in memory."""

from __future__ import annotations

import hashlib
import math
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import date, datetime, time
from pathlib import Path

from trader.download.infra.market_factors import FactorBatch, FactorRow, MarketFactors, ValidateFactorRow
from trader.download.infra.market_history_inputs import MarketPrice, ReadMarketHistory
from trader.download.infra.tushare import TushareQuotaLimits
from trader.infra.clock.shanghai import InShanghaiTime
from trader.infra.http_contracts import HttpTransport
from trader.infra.serialization.canonical_codec import CanonicalText
from trader.infra.settings.models import TushareSettings
from trader.infra.sqlite_policy import SQLiteIoPolicy

V8_PANEL_DAYS = 68
_MIN_ELIGIBLE = 1_000
_MAX_SECURITIES = 6_000
_SYMBOL = re.compile(r"([0-9]{6})(?:\.(SH|SZ|BJ))?")
_SOURCES = ("daily", "daily_basic", "moneyflow")


@dataclass(frozen=True, slots=True)
class V8PanelReceipt:
    trade_date: date
    observed_at: datetime
    source_hash: str
    stock_count: int


@dataclass(frozen=True, slots=True)
class V8DailyRow:
    trade_date: date
    ts_code: str
    open: float
    high: float
    low: float
    close: float
    pre_close: float
    pct_chg: float
    vol: float
    amount: float
    vwap: float
    turnover_rate: float
    turnover_rate_f: float
    volume_ratio: float
    pe_ttm: float
    pb: float
    ps_ttm: float
    net_mf_amount: float
    buy_sm_amount: float
    buy_lg_amount: float
    buy_elg_amount: float
    industry: str
    float_market_cap: float
    available_at: datetime


def _validate_window(trade_dates: tuple[date, ...], observed_at: datetime, *, intraday: bool = False) -> None:
    if (
        len(trade_dates) != (V8_PANEL_DAYS - 1 if intraday else V8_PANEL_DAYS)
        or any(type(day) is not date or day.weekday() >= 5 for day in trade_dates)
        or (intraday and trade_dates[-1] >= observed_at.date())
        or tuple(sorted(set(trade_dates))) != trade_dates
    ):
        raise ValueError("v8_trade_calendar_invalid")
    if observed_at < datetime.combine(trade_dates[-1], time(15), observed_at.tzinfo):
        raise ValueError("v8_market_not_closed")


def _code(value: str) -> str:
    match = _SYMBOL.fullmatch(value)
    if not match:
        raise ValueError("v8_stock_code_invalid")
    code, exchange = match.groups()
    if exchange and not (
        (exchange == "SH" and code.startswith("6"))
        or (exchange == "SZ" and code.startswith(("0", "3")))
        or (exchange == "BJ" and code.startswith(("4", "8", "9")))
    ):
        raise ValueError("v8_stock_exchange_invalid")
    return code


def _fields(source: str) -> tuple[str, ...]:
    if source == "daily":
        return ("pre_close", "pct_chg", "vol")
    if source == "daily_basic":
        return ("turnover_rate_f", "volume_ratio", "pe_ttm", "pb", "ps_ttm", "circ_mv")
    if source == "moneyflow":
        return ("net_mf_amount", "buy_sm_amount", "buy_lg_amount", "buy_elg_amount")
    raise ValueError("v8_factor_source_invalid")


def _request(
    transport: HttpTransport, supplier: TushareSettings, endpoint: str, trade_date: date,
) -> tuple[FactorRow, ...]:
    names = _fields(endpoint)
    day = trade_date.strftime("%Y%m%d")
    token = supplier.token
    timeout_seconds = supplier.timeout_seconds
    if not supplier.enabled or not token.strip():
        raise ValueError("v8_tushare_not_configured")
    if not math.isfinite(timeout_seconds) or timeout_seconds <= 0:
        raise ValueError("v8_provider_configuration_invalid")
    fields = ("trade_date", "ts_code", *names)
    response = transport.post(
        "https://api.tushare.pro",
        timeout=timeout_seconds,
        max_response_bytes=8 * 1024 * 1024,
        json={
            "api_name": endpoint,
            "token": token,
            "params": {"trade_date": day},
            "fields": ",".join(fields),
        },
    )
    response.raise_for_status()
    try:
        result = response.json()
    except ValueError:
        raise ValueError(f"v8_provider_response_invalid:{endpoint}:{day}") from None
    if not isinstance(result, Mapping) or type(result.get("code")) is not int or result["code"] != 0:
        message = result.get("msg") if isinstance(result, Mapping) else None
        if isinstance(message, str):
            if any(marker in message for marker in ("每分钟", "每小时", "每天最多", "频次", "频率")):
                raise ValueError(f"v8_provider_rate_limit:{endpoint}:{day}")
            if any(marker in message for marker in ("权限", "无权", "未开通", "积分不足")):
                raise ValueError(f"v8_provider_permission:{endpoint}:{day}")
        raise ValueError(f"v8_provider_refused:{endpoint}:{day}")
    table = result.get("data")
    if not isinstance(table, Mapping):
        raise ValueError(f"v8_provider_table_invalid:{endpoint}:{day}")
    columns, records = table.get("fields"), table.get("items")
    if (
        not isinstance(columns, list)
        or not all(isinstance(field, str) for field in columns)
        or len(columns) != len(fields)
        or set(columns) != set(fields)
        or not isinstance(records, list)
        or len(records) >= _MAX_SECURITIES
        or table.get("has_more")
    ):
        raise ValueError(f"v8_provider_schema_or_limit:{endpoint}:{day}")
    if not records:
        raise ValueError(f"v8_provider_table_empty:{endpoint}:{day}")
    date_index, code_index = columns.index("trade_date"), columns.index("ts_code")
    indices = tuple(columns.index(name) for name in names)
    selected: list[FactorRow] = []
    seen: set[str] = set()
    for record in records:
        if (
            not isinstance(record, list) or len(record) != len(fields) or record[date_index] != day
            or not isinstance(record[code_index], str)
        ):
            raise ValueError(f"v8_provider_row_invalid:{endpoint}:{day}")
        code = _code(record[code_index])
        if code in seen:
            raise ValueError(f"v8_provider_duplicate:{endpoint}:{day}:{code}")
        seen.add(code)
        values: list[float] = []
        for index in indices:
            value = record[index]
            if value is None or value == "":
                continue
            if type(value) not in (int, float, str) or "_" in str(value):
                raise ValueError(f"v8_provider_field_invalid:{endpoint}:{day}:{code}")
            try:
                number = float(value)
            except (ValueError, OverflowError):
                raise ValueError(f"v8_provider_number_invalid:{endpoint}:{day}:{code}") from None
            if not math.isfinite(number):
                raise ValueError(f"v8_provider_number_invalid:{endpoint}:{day}:{code}")
            values.append(number)
        # A missing multiple (e.g. for a loss-making issuer) is not a zero.
        if len(values) != len(names):
            continue
        row = FactorRow(code, tuple(values))
        ValidateFactorRow(endpoint, row)
        selected.append(row)
    if len(selected) < _MIN_ELIGIBLE:
        raise ValueError(f"v8_provider_coverage_short:{endpoint}:{day}")
    return tuple(selected)


def DownloadFactorWindow(
    store: MarketFactors, trade_dates: tuple[date, ...], supplier: TushareSettings,
    transport: HttpTransport, now: Callable[[], datetime],
    *, tencent_close: Callable[[date], tuple[FactorRow, ...]], monotonic: Callable[[], float],
    sleep: Callable[[float], None], table: str | None = None,
) -> int:
    """Commit one market session per source. A retry never rewrites a committed batch."""
    observed = InShanghaiTime(now())
    _validate_window(trade_dates, observed)
    today = observed.date()
    interval = 60.0 / (TushareQuotaLimits(supplier.points)[0] - 1)
    earliest = monotonic()
    fetched = 0
    if table is not None and table not in _SOURCES:
        raise ValueError("v8_factor_source_invalid")
    for source in _SOURCES if table is None else (table,):
        for day in reversed(trade_dates):
            if store.read(day, source, as_of=observed) is not None:
                continue
            if source == "daily" and day == today:
                provider = "tencent"
                rows = tencent_close(day)
                if len(rows) < _MIN_ELIGIBLE:
                    raise ValueError(f"v8_tencent_coverage_short:{day}")
            else:
                provider = "tushare"
                wait = earliest - monotonic()
                if wait > 0:
                    sleep(wait)
                earliest = monotonic() + interval
                rows = _request(transport, supplier, source, day)
            received = InShanghaiTime(now())
            if received < observed:
                raise ValueError("v8_provider_clock_regressed")
            observed = received
            if not store.publish(FactorBatch(day, source, observed, rows, provider)):
                if store.read(day, source, as_of=observed) is None:
                    raise ValueError("v8_factor_publication_missing")
            fetched += 1
    return fetched


def _row(
    price: MarketPrice, industry: str, daily: FactorRow, basic: FactorRow, flow: FactorRow, observed_at: datetime,
) -> V8DailyRow:
    previous, change, volume = daily.values
    free_turnover, ratio, pe, pb, ps, cap = basic.values
    net, small, large, extra_large = flow.values
    amount = price.amount / 1_000
    vwap = amount * 10 / volume
    if not price.low - 0.01 <= vwap <= price.high + 0.01:
        raise ValueError(f"v8_volume_unit_invalid:{price.trade_date}:{price.code}")
    if not math.isclose((price.close / previous - 1) * 100, change, abs_tol=0.01):
        raise ValueError(f"v8_history_close_mismatch:{price.trade_date}:{price.code}")
    return V8DailyRow(
        price.trade_date, price.code, price.open, price.high, price.low, price.close, previous, change,
        volume, amount, vwap, price.turnover_rate, free_turnover, ratio, pe, pb, ps,
        net, small, large, extra_large, industry, cap, observed_at,
    )


def _batch(
    store: MarketFactors, day: date, source: str, as_of: datetime,
) -> FactorBatch:
    result = store.read(day, source, as_of=as_of)
    if result is None:
        raise ValueError(f"v8_factor_missing:{source}:{day}")
    return result


class V8MissingBatches(ValueError):
    def __init__(self, missing: tuple[tuple[date, str], ...]) -> None:
        day, first = missing[0]
        self.days = tuple((name, sum(source == name for _, source in missing)) for name in _SOURCES)
        super().__init__(f"v8_{first}_missing:{day}")


def RequireV8Batches(store: MarketFactors, trade_dates: tuple[date, ...], as_of: datetime) -> None:
    missing = store.missing_batches(tuple(reversed(trade_dates)), _SOURCES, as_of=as_of)
    if missing:
        raise V8MissingBatches(missing)


def ReadV8DailyPanel(
    history_root: Path, *, factors_path: Path, sqlite_policy: SQLiteIoPolicy,
    trade_dates: tuple[date, ...], as_of: datetime, industries: tuple[tuple[str, str], ...],
    intraday: bool = False,
) -> tuple[V8PanelReceipt, tuple[V8DailyRow, ...]]:
    """Join exact stock-days only. Never backdate the first observation of a reconstructed window."""
    as_of = InShanghaiTime(as_of)
    _validate_window(trade_dates, as_of, intraday=intraday)
    sectors = dict(industries)
    if len(sectors) != len(industries) or any(
        _code(code) != code or not name.strip() or not name.isprintable() for code, name in industries
    ):
        raise ValueError("v8_qualification_invalid")
    if not _MIN_ELIGIBLE <= len(sectors) <= _MAX_SECURITIES:
        raise ValueError("v8_universe_incomplete")
    store = MarketFactors(factors_path, sqlite_policy=sqlite_policy)
    # Avoid scanning years of published history while a supplier has yet to deliver today's data.
    RequireV8Batches(store, trade_dates, as_of)
    history = ReadMarketHistory(
        history_root, trade_dates=trade_dates, codes=frozenset(sectors), sqlite_policy=sqlite_policy,
    )
    if history.observed_at > as_of:
        raise ValueError("v8_history_not_visible")
    prices = {(item.trade_date, item.code): item for item in history.rows}
    complete = frozenset(code for code in sectors if all((day, code) in prices for day in trade_dates))
    digest = hashlib.sha256(history.source_hash.encode("ascii"))
    rows: list[V8DailyRow] = []
    for day in trade_dates:
        daily = _batch(store, day, "daily", as_of)
        basic = _batch(store, day, "daily_basic", as_of)
        flow = _batch(store, day, "moneyflow", as_of)
        for batch in (daily, basic, flow):
            digest.update(CanonicalText((day, batch.source, batch.provider, batch.observed_at)).encode("ascii"))
        daily_by_code = {item.code: item for item in daily.rows}
        basic_by_code = {item.code: item for item in basic.rows}
        flow_by_code = {item.code: item for item in flow.rows}
        complete = complete.intersection(daily_by_code, basic_by_code, flow_by_code)
        if len(complete) < _MIN_ELIGIBLE:
            raise ValueError(f"v8_eligible_coverage_short:{len(complete)}")
        observed = max(history.observed_at, daily.observed_at, basic.observed_at, flow.observed_at)
        for code in sorted(complete):
            rows.append(_row(
                prices[day, code], sectors[code], daily_by_code[code], basic_by_code[code],
                flow_by_code[code], observed,
            ))
    retained = tuple(item for item in rows if item.ts_code in complete)
    for item in retained:
        digest.update(CanonicalText(item).encode("utf-8"))
    return V8PanelReceipt(trade_dates[-1], as_of, digest.hexdigest(), len(complete)), retained


__all__ = [
    "DownloadFactorWindow", "ReadV8DailyPanel", "RequireV8Batches", "V8DailyRow", "V8MissingBatches",
    "V8PanelReceipt", "V8_PANEL_DAYS",
]
