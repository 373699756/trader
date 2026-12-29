"""Full price-side facts for yearly partition persistence and repack tests."""

from datetime import date

from trader.download.domain.baostock_daily import BaoStockAdjustment, BaoStockDailySide


def PartitionPriceSide(day: date, adjustment: BaoStockAdjustment, close: float) -> BaoStockDailySide:
    return BaoStockDailySide(
        "600001",
        day,
        adjustment,
        close,
        close + 0.5,
        close - 0.5,
        close,
        100.0,
        1000.0,
        close - 0.1 if adjustment == "unadjusted" else None,
        0.01 if adjustment == "unadjusted" else None,
        0.02 if adjustment == "unadjusted" else None,
        "trading",
    )
