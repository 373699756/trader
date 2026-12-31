"""Keep existing valid daily pairs and fill gaps; unknown never means suspended."""

from __future__ import annotations

from dataclasses import replace
from datetime import date
from math import isclose, isfinite

from trader.download.domain.baostock_daily import BaoStockDailyCell, BaoStockDailySide
from trader.download.domain.published_history import PublishedHistoryCell, PublishedHistorySide, PublishedHistoryWindow

HISTORY_TAIL_CONTRACT = ("history", "tencent-actual-rows-inferred-suspension")
HISTORY_UNIVERSE_CONTRACT = ("security-universe", "exchange-current-never-st")

_RAW_ACTIVITY_REL_TOLERANCE = 0.001


class HistoryPriceQualificationError(RuntimeError):
    """A candidate conflicts with price facts before any replacement is written."""


class HistoryQfqBasisError(RuntimeError):
    """An incremental window cannot prove one observed qfq price basis."""


def RetainTencentRawFacts(
    previous: PublishedHistoryWindow, incoming: PublishedHistoryWindow
) -> PublishedHistoryWindow:
    """Retain verified raw facts only after the caller proves both Tencent sources."""
    if previous.code != incoming.code:
        raise RuntimeError("history_supplier_identity_conflict")
    prior = {cell.trade_date: cell for cell in previous.cells}
    cells = []
    for cell in incoming.cells:
        before = prior.get(cell.trade_date)
        raw = cell.unadjusted
        old = before.unadjusted if before is not None else None
        if (
            before is not None and before.status == cell.status == "complete"
            and old is not None and raw is not None
            and old.trading_status == raw.trading_status == "trading"
            and old.preclose is not None and isfinite(old.preclose) and old.preclose > 0
            and old.pct_change is not None and isfinite(old.pct_change)
            and raw.preclose is None and raw.pct_change is None
            and raw.volume is not None and raw.volume > 0
            and raw.close_price is not None and raw.close_price > 0
            and raw.open_price == raw.high_price == raw.low_price == raw.close_price
            and (old.open_price, old.high_price, old.low_price, old.close_price, old.volume, old.amount)
            == (raw.open_price, raw.high_price, raw.low_price, raw.close_price, raw.volume, raw.amount)
        ):
            cell = replace(cell, unadjusted=replace(raw, preclose=old.preclose, pct_change=old.pct_change))
        cells.append(cell)
    return replace(incoming, cells=tuple(cells))


def HasSupplierPair(cell: PublishedHistoryCell) -> bool:
    """Only an observed pair or an explicit suspension qualifies for replacement."""
    return cell.status in ("complete", "supplier_marked_suspended")


def QualifyReplacementWindow(
    expected: tuple[date, ...],
    previous: PublishedHistoryWindow,
    incoming: PublishedHistoryWindow,
    *,
    same_tencent: bool = False,
) -> PublishedHistoryWindow:
    """Validate a whole supplier window before replacing its adjustment basis.

    Raw observations establish security/date identity. Adjusted prices deliberately
    are not compared across suppliers: the caller must publish this entire window
    with the new source identity, never merge individual adjusted rows.
    """
    if (
        not expected
        or expected != tuple(sorted(set(expected)))
        or previous.code != incoming.code
        or tuple(cell.trade_date for cell in incoming.cells) != expected
    ):
        raise RuntimeError("price_replacement_window_identity_conflict")
    prior = {cell.trade_date: cell for cell in previous.cells}
    retained: dict[date, PublishedHistoryCell] = {}
    for cell in incoming.cells:
        before = prior.get(cell.trade_date)
        if same_tencent and cell.status == "tencent_inferred_suspended" and before is not None:
            # Repeated two-sided absence cannot erase a trade or carry an old adjusted valuation.
            if before.status == "tencent_inferred_suspended":
                continue
            if before.status == "supplier_marked_suspended" and all(
                side is not None and side.trading_status == "suspended"
                and side.open_price is None and side.high_price is None
                and side.low_price is None and side.close_price is None
                and side.reconstructed_from is None
                for side in (before.unadjusted, before.qfq)
            ):
                retained[cell.trade_date] = before
                continue
        if not HasSupplierPair(cell):
            raise RuntimeError("price_replacement_window_incomplete")
        if before is None or before.unadjusted is None:
            continue
        raw = cell.unadjusted
        if raw is None or raw.trading_status != before.unadjusted.trading_status:
            raise HistoryPriceQualificationError("price_replacement_trading_status_conflict")
        if raw.trading_status == "trading":
            _require_raw_prices(before.unadjusted, raw)
            if any(
                old is not None and new is None
                for old, new in (
                    (before.unadjusted.preclose, raw.preclose),
                    (before.unadjusted.pct_change, raw.pct_change),
                    (before.unadjusted.turnover, raw.turnover),
                )
            ):
                raise HistoryPriceQualificationError("price_replacement_known_raw_field_missing")
    if retained:
        return replace(incoming, cells=tuple(retained.get(cell.trade_date, cell) for cell in incoming.cells))
    return incoming


def _require_raw_overlap(previous: BaoStockDailyCell, incoming: BaoStockDailyCell) -> None:
    before, after = previous.unadjusted, incoming.unadjusted
    if before is None or after is None or before.trading_status != after.trading_status:
        raise RuntimeError("history_tail_raw_price_conflict")
    if before.trading_status != "suspended":
        _require_raw_prices(before, after)


def QualifyPriceOverlap(
    cells: tuple[BaoStockDailyCell, ...], previous: tuple[BaoStockDailyCell, ...], *, full_window: bool
) -> tuple[BaoStockDailyCell, ...]:
    """Check raw anchors but preserve the entire previously qualified daily pair."""
    prior = {cell.trade_date: cell for cell in previous}
    anchored = full_window
    qfq_anchored = False
    for cell in cells:
        before = prior.get(cell.trade_date)
        if before is not None and before.unadjusted is not None and cell.unadjusted is not None:
            _require_raw_overlap(before, cell)
            anchored = True
        elif before is not None and before.status == "unadjusted_missing" and cell.status == "complete":
            anchored = True
        if before is not None and before.qfq is not None and cell.qfq is not None:
            if before.qfq.trading_status == cell.qfq.trading_status == "trading":
                # Supplier OHLC values round-trip unchanged through SQLite. Like
                # MergeDailyTail, require exact same-source prices; activity
                # refinements do not establish a different adjustment basis.
                if _qfq_prices(before.qfq) != _qfq_prices(cell.qfq):
                    raise HistoryQfqBasisError("history_qfq_basis_changed")
                qfq_anchored = True
    if not qfq_anchored and any(
        item.qfq is not None and item.qfq.trading_status == "trading" for item in previous
    ) and any(
        cell.status == "complete" and (prior.get(cell.trade_date) is None or prior[cell.trade_date].qfq is None)
        for cell in cells
    ):
        raise HistoryQfqBasisError("history_qfq_basis_unverified")
    result = []
    for cell in cells:
        before = prior.get(cell.trade_date)
        if before is not None and before.obtained and before.status != "tencent_inferred_suspended":
            result.append(before)
        elif (
            before is not None
            and before.status in {"qfq_missing", "unadjusted_missing", "tencent_inferred_suspended"}
            and (cell.status != "complete" or not anchored)
            and not (before.status == "tencent_inferred_suspended" and cell.status == "supplier_marked_suspended")
        ):
            result.append(before)
        elif (
            anchored or not cell.obtained or cell.status in {"supplier_marked_suspended", "tencent_inferred_suspended"}
        ):
            result.append(cell)
        else:
            result.append(BaoStockDailyCell(cell.code, cell.trade_date, "unknown_missing", None, None))
    return tuple(result)


def _qfq_prices(side: BaoStockDailySide) -> tuple[float | None, ...]:
    return side.open_price, side.high_price, side.low_price, side.close_price


def QualifyHistoryPairs(
    code: str,
    dates: tuple[date, ...],
    tencent: PublishedHistoryWindow,
    recovery: tuple[BaoStockDailyCell, ...] = (),
) -> tuple[BaoStockDailyCell, ...]:
    if tencent.code != code or any(cell.code != code or cell.trade_date not in dates for cell in recovery):
        raise RuntimeError("history_supplier_identity_conflict")
    if len({cell.trade_date for cell in recovery}) != len(recovery):
        raise RuntimeError("history_supplier_duplicate_dates")
    candidates = {cell.trade_date: cell for cell in tencent.cells}
    if any(day not in dates for day in candidates):
        raise RuntimeError("history_tencent_identity_conflict")
    supplements = {cell.trade_date: cell for cell in recovery}
    for day, cell in supplements.items():
        candidate = candidates.get(day)
        if candidate is not None and candidate.unadjusted is not None and candidate.qfq is not None:
            _require_recovery_anchor(candidate, cell)
    result = []
    for day in dates:
        candidate = candidates.get(day)
        if candidate is not None and candidate.status in {
            "complete",
            "supplier_marked_suspended",
            "tencent_inferred_suspended",
            "qfq_missing",
            "unadjusted_missing",
        }:
            result.append(
                BaoStockDailyCell(
                    code,
                    day,
                    candidate.status,
                    _side(candidate.unadjusted) if candidate.unadjusted is not None else None,
                    _side(candidate.qfq) if candidate.qfq is not None else None,
                )
            )
        else:
            recovered = supplements.get(day)
            result.append(
                recovered
                if recovered is not None and recovered.obtained
                else BaoStockDailyCell(code, day, "unknown_missing", None, None)
            )
    return tuple(result)


def _require_recovery_anchor(candidate: PublishedHistoryCell, recovery: BaoStockDailyCell) -> None:
    raw, qfq = recovery.unadjusted, recovery.qfq
    if raw is None or qfq is None or raw.trading_status != "trading" or qfq.trading_status != "trading":
        raise RuntimeError("history_recovery_anchor_missing")
    assert candidate.unadjusted is not None and candidate.qfq is not None
    # Complete existing pairs win; recovery supplies missing dates, not qfq revisions.
    _require_raw_prices(candidate.unadjusted, raw)


def _require_raw_prices(
    left: PublishedHistorySide | BaoStockDailySide, right: PublishedHistorySide | BaoStockDailySide
) -> None:
    # Prices anchor the daily identity; activity totals may receive small revisions.
    for a, b, absolute, relative in (
        (left.open_price, right.open_price, 0.0051, 0.0),
        (left.high_price, right.high_price, 0.0051, 0.0),
        (left.low_price, right.low_price, 0.0051, 0.0),
        (left.close_price, right.close_price, 0.0051, 0.0),
        (left.volume, right.volume, 100.0, _RAW_ACTIVITY_REL_TOLERANCE),
    ):
        if a is None or b is None or not isclose(a, b, rel_tol=relative, abs_tol=absolute):
            raise HistoryPriceQualificationError("history_tail_raw_price_conflict")
    if left.amount is None or right.amount is None or not _same_raw_amount(left.amount, right.amount):
        raise HistoryPriceQualificationError("history_tail_raw_price_conflict")


def _same_raw_amount(left: float, right: float) -> bool:
    if isclose(left, right, rel_tol=_RAW_ACTIVITY_REL_TOLERANCE, abs_tol=100.0):
        return True
    # Tencent may first publish whole ten-thousand-yuan amounts, then refine them.
    for rounded, precise in ((left, right), (right, left)):
        if isclose(rounded, round(precise / 10000.0) * 10000.0, rel_tol=0.0, abs_tol=0.01):
            return True
    return False


def _side(side: PublishedHistorySide | None) -> BaoStockDailySide:
    assert side is not None
    return BaoStockDailySide(
        side.code,
        side.trade_date,
        side.adjustment,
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
        side.reconstructed_from,
    )
