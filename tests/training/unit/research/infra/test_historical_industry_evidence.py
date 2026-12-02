from __future__ import annotations

from tests.helpers.shared.configuration import SqlitePolicyFixture

from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from tests.helpers.download.published_history import publish_history_fixture
from trader.download.domain.baostock_daily import (
    BaoStockCalendar,
    BaoStockCodeBatch,
    BaoStockCodeDownload,
    BaoStockDailyCell,
    BaoStockDailyFact,
    BaoStockDailySide,
    BaoStockIndustryInterval,
    BaoStockSourceVersions,
)
from trader.download.domain.security_master import ListedSecurity
from trader.download.domain.history_reference import HistoryStEvidence
from trader.download.domain.history_sync import HistorySupplierContext
from trader.training.infra.research.historical_industry_evidence import AuditPublishedHistoricalIndustryFacts

NOW = datetime(2026, 9, 10, 20, 30, tzinfo=ZoneInfo("Asia/Shanghai"))


def _side(code: str, day: date, adjustment: str) -> BaoStockDailySide:
    return BaoStockDailySide(
        code,
        day,
        adjustment,  # type: ignore[arg-type]
        10.0,
        10.0,
        10.0,
        10.0,
        100.0,
        1000.0,
        10.0 if adjustment == "unadjusted" else None,
        0.0 if adjustment == "unadjusted" else None,
        0.01 if adjustment == "unadjusted" else None,
        "trading",
    )


class _Supplier:
    def __init__(self, dates: tuple[date, ...]) -> None:
        self._dates = dates
        self._universe = tuple(
            ListedSecurity(
                f"{index + 1:06d}",
                f"S{index}",
                ("main", "chinext", "star")[index % 3],  # type: ignore[arg-type]
                dates[0],
                None,
                "fixture",
            )
            for index in range(300)
        )

    def load_context(self, _as_of: date, _sessions: int) -> HistorySupplierContext:
        intervals = tuple(
            BaoStockIndustryInterval(item.code, self._dates[0], None, "银行", "申万一级行业") for item in self._universe
        )
        return HistorySupplierContext(
            BaoStockCalendar(self._dates),
            self._universe,
            BaoStockSourceVersions("00.9.30", "3.14.0", ()),
            intervals,
            tuple(HistoryStEvidence(item.code, _as_of, "clear") for item in self._universe),
        )

    def fetch_code(self, security: ListedSecurity, dates: tuple[date, ...]) -> BaoStockCodeDownload:
        cells = tuple(
            BaoStockDailyCell(
                security.code,
                day,
                "complete",
                _side(security.code, day, "unadjusted"),
                _side(security.code, day, "qfq"),
            )
            for day in dates
        )
        return BaoStockCodeDownload(
            BaoStockCodeBatch(security.code, cells),
            tuple(BaoStockDailyFact(security.code, day, False) for day in dates),
        )


@pytest.mark.slow
def test_monthly_source_audit_covers_three_boards_and_keeps_missing_query_time_fail_closed(
    tmp_path: Path,
) -> None:
    dates = (date(2026, 8, 28), date(2026, 8, 31))
    root = tmp_path / "history"
    supplier = _Supplier(dates)
    context = supplier.load_context(NOW.date(), len(dates))
    cells = tuple(cell for security in context.universe for cell in supplier.fetch_code(security, dates).batch.cells)
    publish_history_fixture(root, context, cells, NOW)

    report = AuditPublishedHistoricalIndustryFacts(tmp_path / "history", tushare_access_points=120, sqlite_policy=SqlitePolicyFixture())

    baostock, tushare = report.sources
    assert report.daily_manifest_hash == baostock.contract.source_version
    assert baostock.source == "baostock_archived_industry"
    assert baostock.sampled_codes == 300
    assert baostock.coverage_ratio == 1.0
    assert baostock.board_counts == (("chinext", 100), ("main", 100), ("star", 100))
    assert baostock.status == "historical_data_insufficient"
    assert "industry_query_time_unavailable" in baostock.failure_reasons
    assert tushare.source == "tushare_index_member_all"
    assert "source_access_below_required_points" in tushare.failure_reasons
    assert report.production_authority is False
