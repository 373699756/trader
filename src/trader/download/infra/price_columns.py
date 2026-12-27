"""Structured daily prices shared by the download persistence adapters."""

from __future__ import annotations

import math
from datetime import date
from typing import TypeAlias, cast

from trader.download.domain.baostock_daily import BaoStockAdjustment, BaoStockCellStatus, BaoStockTradingStatus
from trader.download.domain.published_history import DailyInputField, PublishedHistoryCell, PublishedHistorySide
from trader.infra.sqlite_codec import DecodeDate, EncodeDate

PriceValues: TypeAlias = tuple[str | float | int | None, ...]
_FIELDS = ("open", "high", "low", "close", "volume", "amount", "preclose", "change_pct", "turnover_pct")
_NUMBER_POSITIONS = (*range(2, 11), *range(13, 22))
PRICE_COLUMNS = (
    ("status",)
    + tuple(f"{side}_{field}" for side in ("raw", "qfq") for field in ("present", *_FIELDS, "trading_status"))
    + ("qfq_reconstruction_anchor", "number_flags")
)


def _price_sql(*, database_checks: bool) -> str:
    return ",".join(
        f"{name} "
        + (
            "INTEGER NOT NULL CHECK(number_flags>=0 AND number_flags<68719476736)"
            if name == "number_flags"
            else (
                "INTEGER CHECK(qfq_reconstruction_anchor IS NULL OR "
                "(qfq_present=1 AND qfq_reconstruction_anchor>=trade_date))"
            )
            if name == "qfq_reconstruction_anchor"
            else "TEXT"
            if name == "status" or name.endswith("trading_status")
            else "INTEGER"
            if name.endswith("present")
            else f"REAL CHECK(typeof({name}) IN ('real','null'))"
            if database_checks
            else "REAL"
        )
        for name in PRICE_COLUMNS
    )


PRICE_SQL = _price_sql(database_checks=True)
# PublishedHistoryCell validates writes; qfq identity hashes and PriceCellFromColumns validate reads.
PRICE_WINDOW_SQL = _price_sql(database_checks=False)


def PublishedTrainingFields() -> tuple[DailyInputField, ...]:
    """Describe the raw and QFQ columns projected by the annual training reader."""
    fields = [
        DailyInputField("code", "security_code"),
        DailyInputField("trade_date", "iso_date"),
        DailyInputField("board", "board_id"),
    ]
    for column in PRICE_COLUMNS:
        if column == "status":
            fields.append(DailyInputField("cell_status", "history_cell_status"))
        elif column == "qfq_reconstruction_anchor":
            fields.append(DailyInputField(column, "iso_date"))
        elif column == "raw_volume":
            fields.append(DailyInputField(column, "shares"))
        elif column in {"raw_amount", "qfq_amount"}:
            fields.append(DailyInputField(column, "cny"))
        elif column == "raw_preclose" or column.endswith(("_open", "_high", "_low", "_close")):
            unit = "cny_per_share_qfq" if column.startswith("qfq_") else "cny_per_share"
            fields.append(DailyInputField(column, unit))
    return tuple(fields)


def PriceColumnValues(cell: PublishedHistoryCell) -> PriceValues:
    anchor = cell.qfq.reconstructed_from if cell.qfq is not None else None
    values = (
        cell.status,
        *_side_values(cell.unadjusted),
        *_side_values(cell.qfq),
        EncodeDate(anchor) if anchor is not None else None,
    )
    flags = 0
    for bit, position in enumerate(_NUMBER_POSITIONS):
        value = values[position]
        if type(value) is int:
            if int(float(value)) != value:
                raise ValueError("price_integer_precision_invalid")
            flags |= 1 << bit
        elif type(value) is float and value == 0 and math.copysign(1, value) < 0:
            flags |= 1 << (bit + 18)
    return (*values, flags)


def PriceCellFromColumns(
    code: str, day: int, values: PriceValues, *, already_validated: bool = False
) -> PublishedHistoryCell:
    if not already_validated and (len(values) != len(PRICE_COLUMNS) or not isinstance(values[0], str)):
        raise ValueError("price_columns_invalid")
    trade_date = DecodeDate(day)
    values = DecodePriceValues(values)
    anchor = None if values[23] is None else DecodeDate(values[23])
    if anchor is not None and (values[12] != 1 or anchor < trade_date):
        raise ValueError("price_qfq_reconstruction_anchor_invalid")
    return PublishedHistoryCell(
        code,
        trade_date,
        cast(BaoStockCellStatus, values[0]),
        _side(code, trade_date, "unadjusted", values[1:12], already_validated=already_validated),
        _side(code, trade_date, "qfq", values[12:23], reconstructed_from=anchor, already_validated=already_validated),
        already_validated=already_validated,
    )


def DecodePriceValues(values: PriceValues) -> PriceValues:
    """Keep original integer types and negative zero across SQLite REAL affinity."""
    if len(values) != len(PRICE_COLUMNS) or type(values[-1]) is not int:
        raise ValueError("price_number_flags_invalid")
    flags = values[-1]
    if not 0 <= flags < 1 << 36 or flags & (flags >> 18):
        raise ValueError("price_number_flags_invalid")
    if flags == 0:
        return values[:-1]
    decoded = list(values[:-1])
    while flags:
        lowest = flags & -flags
        bit = lowest.bit_length() - 1
        flags ^= lowest
        position = _NUMBER_POSITIONS[bit % 18]
        value = decoded[position]
        if type(value) not in (float, int) or not math.isfinite(value) or int(value) != value:
            raise ValueError("price_number_flags_invalid")
        if bit >= 18 and value != 0:
            raise ValueError("price_number_flags_invalid")
        decoded[position] = int(value) if bit < 18 else -0.0
    return tuple(decoded)


def _side_values(side: PublishedHistorySide | None) -> PriceValues:
    if side is None:
        return (0, *(None for _ in range(10)))
    return (
        1,
        side.open_price,
        side.high_price,
        side.low_price,
        side.close_price,
        side.volume,
        side.amount,
        side.preclose,
        side.pct_change,
        side.turnover,
        side.trading_status,
    )


def _side(
    code: str, day: date, adjustment: BaoStockAdjustment, values: PriceValues, *,
    already_validated: bool, reconstructed_from: date | None = None,
) -> PublishedHistorySide | None:
    if values[0] == 0 and (already_validated or all(value is None for value in values[1:])):
        return None
    if not already_validated:
        if values[0] != 1 or values[-1] not in ("trading", "suspended"):
            raise ValueError("price_side_invalid")
        for value in values[1:10]:
            if value is not None and (
                isinstance(value, bool) or not isinstance(value, (float, int)) or not math.isfinite(value)
            ):
                raise ValueError("price_number_invalid")
    numbers = cast(tuple[float | None, ...], values[1:10])
    return PublishedHistorySide(
        code,
        day,
        adjustment,
        numbers[0],
        numbers[1],
        numbers[2],
        numbers[3],
        numbers[4],
        numbers[5],
        numbers[6],
        numbers[7],
        numbers[8],
        cast(BaoStockTradingStatus, values[-1]),
        reconstructed_from,
        already_validated=already_validated,
    )


__all__ = [
    "PublishedTrainingFields",
    "PRICE_COLUMNS",
    "PRICE_SQL",
    "PRICE_WINDOW_SQL",
    "PriceValues",
    "PriceColumnValues",
    "PriceCellFromColumns",
    "DecodePriceValues",
]
