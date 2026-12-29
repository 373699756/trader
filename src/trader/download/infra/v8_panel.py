"""Import or collect a closed, point-in-time daily panel for M-2-M inference.

The input is a UTF-8 CSV in Tushare units. A published file contains its exact
CSV bytes, the local receipt time and a checksum covering both. A requested
window must come from the market calendar, never from the candidate file.
"""

from __future__ import annotations

import csv
import hashlib
import io
import math
import re
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass
from datetime import date, datetime, time
from pathlib import Path
from zoneinfo import ZoneInfo

from trader.infra.atomic_files.json import SyncDirectory
from trader.infra.http_contracts import HttpTransport
from trader.infra.regular_file import ReadRegularFile
from trader.infra.serialization.sealing import PublishImmutable

_SHANGHAI = ZoneInfo("Asia/Shanghai")
V8_PANEL_DAYS = 68
_MIN_ELIGIBLE = 1_000
_MAX_SECURITIES = 6_000
_MAX_CSV_BYTES = 128 * 1024 * 1024
_SYMBOL = re.compile(r"([0-9]{6})(?:\.(SH|SZ|BJ))?")
_DAILY = ("open", "high", "low", "close", "pre_close", "pct_chg", "vol", "amount")
_BASIC = ("turnover_rate", "turnover_rate_f", "volume_ratio", "pe_ttm", "pb", "ps_ttm")
_MONEY = ("net_mf_amount", "buy_sm_amount", "buy_lg_amount", "buy_elg_amount")
V8_PANEL_FIELDS = (
    "trade_date", "ts_code", *_DAILY, "vwap", *_BASIC, *_MONEY, "industry", "float_market_cap", "available_at",
)


@dataclass(frozen=True, slots=True)
class V8Security:
    code: str
    industry: str


@dataclass(frozen=True, slots=True)
class V8PanelReceipt:
    path: Path
    trade_date: date
    observed_at: datetime
    source_hash: str
    row_count: int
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


def _local(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("v8_timezone_required")
    return value.astimezone(_SHANGHAI)


def _validate_window(trade_dates: tuple[date, ...], observed_at: datetime) -> None:
    if (
        len(trade_dates) != V8_PANEL_DAYS
        or any(type(day) is not date or day.weekday() >= 5 for day in trade_dates)
        or tuple(sorted(set(trade_dates))) != trade_dates
    ):
        raise ValueError("v8_trade_calendar_invalid")
    if _local(observed_at) < datetime.combine(trade_dates[-1], time(15), _SHANGHAI):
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


def _industry(value: str) -> str:
    if not value or value.strip() != value or not value.isprintable() or len(value) > 100:
        raise ValueError("v8_industry_invalid")
    return value


def _csv_rows(raw: bytes, fields: tuple[str, ...]) -> Iterator[Mapping[str, str]]:
    try:
        with io.TextIOWrapper(io.BytesIO(raw), encoding="utf-8-sig", newline="") as text:
            reader = csv.reader(text, strict=True)
            header = next(reader, [])
            if len(header) != len(fields) or set(header) != set(fields):
                raise ValueError("v8_csv_header_invalid")
            for row in reader:
                if len(row) != len(header):
                    raise ValueError(f"v8_csv_width_invalid:{reader.line_num}")
                yield dict(zip(header, row, strict=True))
    except (csv.Error, UnicodeDecodeError) as exc:
        raise ValueError("v8_csv_invalid") from exc


def _validate_securities(securities: tuple[V8Security, ...]) -> None:
    if not 1 <= len(securities) <= _MAX_SECURITIES:
        raise ValueError("v8_security_count_invalid")
    seen: set[str] = set()
    for security in securities:
        code = _code(security.code)
        _industry(security.industry)
        if code != security.code or code in seen:
            raise ValueError(f"v8_security_invalid_or_duplicate:{code}")
        seen.add(code)


def ReadV8Securities(path: Path) -> tuple[V8Security, ...]:
    """Read the caller's eligible security list for the selected signal day."""
    records = _csv_rows(ReadRegularFile(path, maximum_bytes=2 * 1024 * 1024), ("code", "industry"))
    securities = tuple(V8Security(_code(row["code"]), row["industry"]) for row in records)
    _validate_securities(securities)
    return securities


def RequireV8Coverage(codes: frozenset[str], eligible_codes: frozenset[str]) -> None:
    """A daily publication needs a full eligible cross-section, not just 1,000 rows."""
    count = len(codes & eligible_codes)
    if count < _MIN_ELIGIBLE:
        raise ValueError(f"v8_eligible_coverage_short:{count}")


def _number(value: str, field: str, day: str, code: str) -> float:
    if not value or value.strip() != value or "_" in value:
        raise ValueError(f"v8_missing_field:panel:{day}:{code}:{field}")
    try:
        number = float(value)
    except ValueError:
        raise ValueError(f"v8_number_invalid:{day}:{code}:{field}") from None
    if not math.isfinite(number):
        raise ValueError(f"v8_number_invalid:{day}:{code}:{field}")
    return number


def _row(
    record: Mapping[str, str],
    day: date,
    code: str,
    observed_at: datetime,
) -> V8DailyRow:
    day_key = record["trade_date"]
    try:
        available = _local(datetime.fromisoformat(record["available_at"]))
    except ValueError:
        raise ValueError(f"v8_available_at_invalid:{day_key}:{code}") from None
    if not datetime.combine(day, time(15), _SHANGHAI) <= available <= observed_at:
        raise ValueError(f"v8_visibility_invalid:{day_key}:{code}")

    def number(field: str) -> float:
        return _number(record[field], field, day_key, code)

    row = V8DailyRow(
        day,
        code,
        number("open"),
        number("high"),
        number("low"),
        number("close"),
        number("pre_close"),
        number("pct_chg"),
        number("vol"),
        number("amount"),
        number("vwap"),
        number("turnover_rate"),
        number("turnover_rate_f"),
        number("volume_ratio"),
        number("pe_ttm"),
        number("pb"),
        number("ps_ttm"),
        number("net_mf_amount"),
        number("buy_sm_amount"),
        number("buy_lg_amount"),
        number("buy_elg_amount"),
        _industry(record["industry"]),
        number("float_market_cap"),
        available,
    )
    if (
        min(row.low, row.pre_close, row.vwap, row.float_market_cap) <= 0
        or min(row.vol, row.amount) < 0
        or (row.vol == 0) != (row.amount == 0)
        or not row.low <= row.open <= row.high
        or not row.low <= row.close <= row.high
        or min(row.turnover_rate, row.turnover_rate_f, row.volume_ratio) < 0
        or min(row.buy_sm_amount, row.buy_lg_amount, row.buy_elg_amount) < 0
        or (row.vol > 0 and not math.isclose(row.vwap, row.amount * 10 / row.vol, abs_tol=0.01))
    ):
        raise ValueError(f"v8_daily_values_invalid:{day_key}:{code}")
    return row


def _parse_panel(
    raw: bytes,
    trade_dates: tuple[date, ...],
    observed_at: datetime,
    *,
    collect: bool,
) -> tuple[tuple[V8DailyRow, ...], frozenset[str]]:
    _validate_window(trade_dates, observed_at)
    calendar = {day.strftime("%Y%m%d"): (i, day) for i, day in enumerate(trade_dates)}
    coverage: dict[str, int] = {}
    rows: list[V8DailyRow] = []
    for values in _csv_rows(raw, V8_PANEL_FIELDS):
        entry = calendar.get(values["trade_date"])
        if entry is None:
            raise ValueError("v8_day_outside_calendar")
        index, day = entry
        code = _code(values["ts_code"])
        bit = 1 << index
        previous = coverage.get(code, 0)
        if previous & bit:
            raise ValueError(f"v8_duplicate_daily_row:{day}:{code}")
        coverage[code] = previous | bit
        if len(coverage) > _MAX_SECURITIES:
            raise ValueError("v8_security_count_invalid")
        row = _row(values, day, code, observed_at)
        if collect:
            rows.append(row)
    if not coverage:
        raise ValueError("v8_empty_panel")
    for code, days in coverage.items():
        if days != (1 << V8_PANEL_DAYS) - 1:
            missing = next(day for i, day in enumerate(trade_dates) if not days & (1 << i))
            raise ValueError(f"v8_missing_daily_row:{missing}:{code}")
    return tuple(rows), frozenset(coverage)


def _checksum(stamp: bytes, raw: bytes) -> bytes:
    digest = hashlib.sha256(stamp + b"\n")
    digest.update(raw)
    return digest.hexdigest().encode("ascii")


def _publish(
    raw: bytes,
    destination: Path,
    trade_dates: tuple[date, ...],
    observed_at: datetime,
    *,
    eligible_codes: frozenset[str] | None,
) -> V8PanelReceipt:
    if len(raw) > _MAX_CSV_BYTES:
        raise ValueError("v8_csv_too_large")
    observed_at = _local(observed_at)
    _, codes = _parse_panel(raw, trade_dates, observed_at, collect=False)
    if eligible_codes is not None:
        RequireV8Coverage(codes, eligible_codes)
    count = len(codes)
    stamp = observed_at.isoformat().encode("ascii")
    content = _checksum(stamp, raw) + b"\n" + stamp + b"\n" + raw
    if not PublishImmutable(destination, content):
        raise FileExistsError("v8_destination_exists")
    SyncDirectory(destination.parent)
    return V8PanelReceipt(
        destination,
        trade_dates[-1],
        observed_at,
        hashlib.sha256(raw).hexdigest(),
        count * V8_PANEL_DAYS,
        count,
    )


def ImportV8Panel(
    source: Path,
    destination: Path,
    *,
    trade_dates: tuple[date, ...],
    observed_at: datetime,
    eligible_codes: frozenset[str] | None = None,
) -> V8PanelReceipt:
    """Validate the complete CSV before publishing to a new, caller-provided path."""
    raw = ReadRegularFile(source, maximum_bytes=_MAX_CSV_BYTES)
    return _publish(raw, destination, trade_dates, observed_at, eligible_codes=eligible_codes)


def ReadV8DailyPanel(
    path: Path,
    *,
    trade_dates: tuple[date, ...],
    as_of: datetime,
) -> tuple[V8PanelReceipt, tuple[V8DailyRow, ...]]:
    """Verify content and visibility again before projecting into the model."""
    content = ReadRegularFile(path, maximum_bytes=_MAX_CSV_BYTES + 128)
    parts = content.split(b"\n", 2)
    if len(parts) != 3 or len(parts[1]) > 40 or len(parts[2]) > _MAX_CSV_BYTES:
        raise ValueError("v8_panel_invalid")
    checksum, stamp, raw = parts
    del parts, content
    if _checksum(stamp, raw) != checksum:
        raise ValueError("v8_panel_checksum_mismatch")
    observed_at = _local(datetime.fromisoformat(stamp.decode("ascii")))
    if observed_at > _local(as_of):
        raise ValueError("v8_panel_not_yet_visible")
    rows, codes = _parse_panel(raw, trade_dates, observed_at, collect=True)
    receipt = V8PanelReceipt(
        path,
        trade_dates[-1],
        observed_at,
        hashlib.sha256(raw).hexdigest(),
        len(rows),
        len(codes),
    )
    return receipt, rows


def _request_columns(
    transport: HttpTransport,
    *,
    token: str,
    timeout_seconds: float,
    endpoint: str,
    day: str,
    names: tuple[str, ...],
    codes: frozenset[str],
) -> dict[str, tuple[float, ...]]:
    """One whole-market request. Refuse truncation or missing requested securities."""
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
        or len(records) > _MAX_SECURITIES
        or table.get("has_more")
    ):
        raise ValueError(f"v8_provider_schema_or_limit:{endpoint}:{day}")
    date_index, code_index = columns.index("trade_date"), columns.index("ts_code")
    indices = tuple(columns.index(name) for name in names)
    selected: dict[str, tuple[float, ...]] = {}
    for record in records:
        if (
            not isinstance(record, list)
            or len(record) != len(fields)
            or record[date_index] != day
            or not isinstance(record[code_index], str)
        ):
            raise ValueError(f"v8_provider_row_invalid:{endpoint}:{day}")
        code = _code(record[code_index])
        if code not in codes:
            continue
        if code in selected:
            raise ValueError(f"v8_provider_duplicate:{endpoint}:{day}:{code}")
        values: list[float] = []
        for name, index in zip(names, indices, strict=True):
            value = record[index]
            if type(value) not in (float, int, str):
                raise ValueError(f"v8_missing_field:{endpoint}:{day}:{code}:{name}")
            values.append(_number(str(value), name, day, code))
        selected[code] = tuple(values)
    missing = codes.difference(selected)
    if missing:
        raise ValueError(f"v8_missing_rows:{endpoint}:{day}:{len(missing)}:{min(missing)}")
    return selected


def FetchV8Panel(
    destination: Path,
    *,
    trade_dates: tuple[date, ...],
    securities: tuple[V8Security, ...],
    token: str,
    transport: HttpTransport,
    now: Callable[[], datetime],
    timeout_seconds: float,
    eligible_codes: frozenset[str] | None = None,
) -> V8PanelReceipt:
    """Collect daily, daily_basic and moneyflow for an explicit, prequalified universe.

    Each date has at most three physical requests, without hidden retries. The
    security list supplies signal-day industries. Backfills receive the actual
    retrieval time, never a fabricated historical publication timestamp.
    """
    if not token.strip() or not math.isfinite(timeout_seconds) or timeout_seconds <= 0:
        raise ValueError("v8_provider_configuration_invalid")
    observed_at = _local(now())
    _validate_window(trade_dates, observed_at)
    _validate_securities(securities)
    if destination.exists() or destination.is_symlink():
        raise FileExistsError("v8_destination_exists")
    codes = frozenset(security.code for security in securities)
    if eligible_codes is not None:
        RequireV8Coverage(codes, eligible_codes)

    def request(day: str, endpoint: str, names: tuple[str, ...]) -> dict[str, tuple[float, ...]]:
        return _request_columns(
            transport,
            token=token,
            timeout_seconds=timeout_seconds,
            endpoint=endpoint,
            day=day,
            names=names,
            codes=codes,
        )

    with io.BytesIO() as stream, io.TextIOWrapper(stream, encoding="utf-8", newline="") as text:
        writer = csv.writer(text, lineterminator="\n")
        writer.writerow(V8_PANEL_FIELDS)
        for current in trade_dates:
            day = current.strftime("%Y%m%d")

            daily = request(day, "daily", _DAILY)
            basic = request(day, "daily_basic", (*_BASIC, "circ_mv"))
            money = request(day, "moneyflow", _MONEY)
            received = _local(now())
            if received < observed_at:
                raise ValueError("v8_provider_clock_regressed")
            observed_at = received
            stamp = received.isoformat()
            for security in securities:
                code = security.code
                price = daily[code]
                volume, amount = price[-2:]
                if volume <= 0:
                    raise ValueError(f"v8_daily_volume_invalid:{day}:{code}")
                # Tushare reports amount in thousands of yuan and volume in lots of 100 shares.
                vwap = amount * 10 / volume
                writer.writerow((
                    day, code, *price, vwap, *basic[code][:-1], *money[code], security.industry, basic[code][-1], stamp,
                ))
            text.flush()
            if stream.tell() > _MAX_CSV_BYTES:
                raise ValueError("v8_csv_too_large")
        raw = stream.getvalue()
    return _publish(raw, destination, trade_dates, observed_at, eligible_codes=eligible_codes)


__all__ = [
    "FetchV8Panel",
    "ImportV8Panel",
    "ReadV8DailyPanel",
    "ReadV8Securities",
    "RequireV8Coverage",
    "V8DailyRow",
    "V8PanelReceipt",
    "V8Security",
    "V8_PANEL_DAYS",
    "V8_PANEL_FIELDS",
]
