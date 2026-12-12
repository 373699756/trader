"""Immutable price windows for isolated qfq persistence tests."""

from tests.helpers.shared.configuration import SqlitePolicyFixture

from dataclasses import replace
from datetime import date, timedelta
from pathlib import Path

from trader.download.domain.baostock_daily import BaoStockDailyCell, BaoStockDailySide
from trader.download.domain.published_history import ProjectHistoryCell, PublishedHistoryWindow
from trader.download.infra.download_settings import LoadQfqWindowConfiguration
from trader.download.infra.qfq_sqlite import SQLiteQfqWindowCache
from trader.download.infra.tencent_qfq_supplier import TencentQfqOptions

QFQ_CONFIGURATION = LoadQfqWindowConfiguration(Path(__file__).resolve().parents[3])
QFQ_TENCENT_OPTIONS = TencentQfqOptions(
    timeout_seconds=QFQ_CONFIGURATION.source_timeout_seconds,
    retries=QFQ_CONFIGURATION.source_retries,
)


def PublishWindows(cache: SQLiteQfqWindowCache, windows: tuple[PublishedHistoryWindow, ...], source: str) -> tuple[tuple[str, ...], int]:
    calendar = tuple(sorted({cell.trade_date for window in windows for cell in window.cells}))[-251:]
    clipped = tuple(
        replace(window, cells=tuple(cell for cell in window.cells if cell.trade_date >= calendar[0]))
        for window in windows
    )
    peer = SQLiteQfqWindowCache(cache.path, "v3" if cache.profile == "v2" else "v2", sqlite_policy=SqlitePolicyFixture())
    return cache.replace_paired_windows(
        peer, clipped, source, QFQ_CONFIGURATION, calendar=calendar, completed_day=None
    )


DAYS = tuple(date(2025, 1, 1) + timedelta(days=offset) for offset in range(252))


def DailyPriceCell(code: str, day: date, *, price: float = 10.0) -> BaoStockDailyCell:
    raw = BaoStockDailySide(
        code,
        day,
        "unadjusted",
        price,
        price + 0.2,
        price - 0.2,
        price,
        100000.0,
        10000000.0,
        price - 0.01,
        0.1,
        1.0,
        "trading",
    )
    qfq = replace(raw, adjustment="qfq", preclose=None, pct_change=None, turnover=None)
    return BaoStockDailyCell(code, day, "complete", raw, qfq)


def QfqWindowFixture(code: str = "600001", days: tuple[date, ...] = DAYS, *, price: float = 10.0) -> PublishedHistoryWindow:
    return PublishedHistoryWindow(code, tuple(ProjectHistoryCell(DailyPriceCell(code, day, price=price)) for day in days))
