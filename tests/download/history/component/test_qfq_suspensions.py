from __future__ import annotations

import time
from dataclasses import replace
from datetime import datetime, timedelta

import pytest

from tests.helpers.download.history.qfq_windows import PlainFeedback, QfqUpdater, SHANGHAI, Supplier
from tests.helpers.download.qfq import DAYS
from trader.download.application.read_published_history import ReadPublishedHistoryUseCase
from trader.download.domain.qfq_window import QfqPendingReason
from trader.infra.settings.models import HistoryPreloadSettings
from trader.recommendation.infra.market_data.published_history_cache import PublishedHistoryCache
from trader.recommendation.infra.market_data.shared_history_projection import SharedHistoryProjection


def test_inferred_suspension_keeps_only_tencent_real_bars_without_backfill(tmp_path):
    class SuspendedSupplier(Supplier):
        def fetch_window(self, security, dates):
            window = super().fetch_window(security, dates)
            return replace(
                window,
                cells=tuple(
                    replace(cell, status="tencent_inferred_suspended", unadjusted=None, qfq=None)
                    if cell.trade_date == DAYS[-2]
                    else cell
                    for cell in window.cells
                ),
            )

    supplier = SuspendedSupplier(days=DAYS)
    updater = QfqUpdater(tmp_path, supplier)
    observed = datetime.combine(DAYS[-1], datetime.min.time(), tzinfo=SHANGHAI).replace(hour=16)
    result = updater.execute(observed)
    assert result.completed_codes == 1 and result.pending_codes == 0
    assert len(supplier.calls) == 1
    assert DAYS[-2] not in {cell.trade_date for cell in updater.v2.read_code("600001").cells}
    assert len(updater.v2.read_code("600001").cells) == 250
    assert len(updater.v3.read_code("600001").cells) == 60
    projection = PublishedHistoryCache(
        ReadPublishedHistoryUseCase(updater.v2),
        lookback_sessions=251,
        open_dates=lambda: DAYS,
        monotonic=time.monotonic,
        projection_owner=SharedHistoryProjection(ReadPublishedHistoryUseCase(updater.v2), monotonic=time.monotonic, settings=HistoryPreloadSettings(warn_after_seconds=300.0)),
    )
    projection.initialize(cancelled=lambda: False)
    assert "600001" in projection.load(("600001",), observed_at=observed)
    resumed = updater.execute(observed)
    assert resumed.skipped_codes == 1 and resumed.pending_codes == 0
    assert len(supplier.calls) == 1


@pytest.mark.parametrize("whole_window", (False, True))
def test_confirmed_suspensions_complete_without_missing_price_or_retry(tmp_path, whole_window):
    class SuspendedSupplier(Supplier):
        def fetch_window(self, security, dates):
            window = super().fetch_window(security, dates)
            return replace(
                window,
                cells=tuple(
                    replace(
                        cell,
                        status="supplier_marked_suspended",
                        unadjusted=replace(cell.unadjusted, trading_status="suspended"),
                        qfq=replace(cell.qfq, trading_status="suspended"),
                    ) if whole_window or cell.trade_date == DAYS[-1] else cell
                    for cell in window.cells
                ),
            )

    supplier = SuspendedSupplier(days=DAYS)
    updater = QfqUpdater(tmp_path, supplier)
    observed = datetime.combine(DAYS[-1], datetime.min.time(), tzinfo=SHANGHAI).replace(hour=16)
    result = updater.execute(observed)
    assert result.completed_codes == 1 and result.pending_codes == 0
    assert result.latest_suspended_codes == 1
    assert result.latest_inferred_suspended_codes == result.latest_missing_codes == 0
    assert not result.needs_retry
    assert DAYS[-1] in updater.v2.covered_dates("600001")
    assert updater.v2.price_issues() == ()
    prices = updater.v2.read_code("600001").cells
    assert len(prices) == (0 if whole_window else 250)
    assert all(cell.status == "complete" for cell in prices)


def test_completed_checkpoint_preserves_inferred_latest_until_review_is_due(tmp_path) -> None:
    class LateDailySupplier(Supplier):
        latest_missing = True

        def fetch_window(self, security, dates):
            window = super().fetch_window(security, dates)
            if not self.latest_missing:
                return window
            return replace(
                window,
                cells=tuple(
                    replace(cell, status="tencent_inferred_suspended", unadjusted=None, qfq=None)
                    if cell.trade_date == DAYS[-1]
                    else cell
                    for cell in window.cells
                ),
            )

    supplier = LateDailySupplier(days=DAYS)
    updater = QfqUpdater(tmp_path, supplier)
    observed = datetime.combine(DAYS[-1], datetime.min.time(), tzinfo=SHANGHAI).replace(hour=16)
    first = updater.execute(observed)
    assert first.completed_codes == 1 and first.pending_codes == 0
    assert first.latest_missing_codes == 0
    assert first.latest_inferred_suspended_codes == 1
    assert not first.needs_retry
    source = updater.v2.inspect_windows(frozenset(("600001",))).states[0].source
    assert updater.v2.completed(DAYS[-1], "600001", source)
    assert updater.v2.read_code("600001").cells[-1].trade_date == DAYS[-2]
    next_morning = datetime.combine(DAYS[-1] + timedelta(days=1), datetime.min.time(), tzinfo=SHANGHAI).replace(
        hour=9, minute=30
    )
    projection = PublishedHistoryCache(
        ReadPublishedHistoryUseCase(updater.v2),
        lookback_sessions=251,
        open_dates=lambda: (*DAYS, next_morning.date()),
        monotonic=time.monotonic,
        projection_owner=SharedHistoryProjection(ReadPublishedHistoryUseCase(updater.v2), monotonic=time.monotonic, settings=HistoryPreloadSettings(warn_after_seconds=300.0)),
    )
    projection.initialize(cancelled=lambda: False)
    assert not projection.cached(("600001",), fresh_only=True, observed_at=next_morning)

    supplier.latest_missing = False
    calls = len(supplier.calls)
    second = updater.execute(observed)
    assert second.completed_codes == 1 and second.skipped_codes == 1
    assert second.latest_missing_codes == 0
    assert second.latest_inferred_suspended_codes == 1
    assert not second.price_review.discovery_completed
    assert second.changed_rows == 0 and len(supplier.calls) == calls
    assert updater.v2.read_code("600001").cells[-1].trade_date == DAYS[-2]
    assert updater.v3.read_code("600001").cells[-1].trade_date == DAYS[-2]
    projection.initialize(cancelled=lambda: False)
    assert not projection.cached(("600001",), fresh_only=True, observed_at=next_morning)


def test_suspension_conflict_preserves_the_previously_published_trading_prices(tmp_path):
    class ConflictSupplier(Supplier):
        conflict = False

        def fetch_window(self, security, dates):
            window = super().fetch_window(security, dates)
            if not self.conflict:
                return window
            return replace(
                window,
                cells=tuple(
                    replace(
                        cell,
                        status="supplier_marked_suspended",
                        unadjusted=replace(cell.unadjusted, trading_status="suspended"),
                        qfq=replace(cell.qfq, trading_status="suspended"),
                    ) for cell in window.cells
                ),
            )

    supplier = ConflictSupplier(days=DAYS[:-1])
    updater = QfqUpdater(tmp_path, supplier)
    observed = datetime.combine(DAYS[-2], datetime.min.time(), tzinfo=SHANGHAI).replace(hour=16)
    assert updater.execute(observed).completed_codes == 1
    previous = updater.v2.read_code("600001")
    supplier.days = DAYS
    supplier.conflict = True
    result = updater.execute(observed + timedelta(days=1))
    assert result.pending_codes == 1
    assert QfqPendingReason("price_suspension_trading_conflict", 1) in result.pending_reasons
    assert updater.v2.read_code("600001") == previous


def test_all_inferred_suspension_is_reported_without_empty_window_or_retry(tmp_path):
    class SuspendedSupplier(Supplier):
        def fetch_window(self, security, dates):
            window = super().fetch_window(security, dates)
            return replace(
                window,
                cells=tuple(
                    replace(cell, status="tencent_inferred_suspended", unadjusted=None, qfq=None)
                    for cell in window.cells
                ),
            )

    messages = []
    supplier = SuspendedSupplier(days=DAYS)
    updater = replace(
        QfqUpdater(tmp_path, supplier),
        report=lambda message: messages.append(PlainFeedback(message)),
    )
    observed = datetime.combine(DAYS[-1], datetime.min.time(), tzinfo=SHANGHAI).replace(hour=16)

    result = updater.execute(observed)

    assert result.no_trade_data_codes == 1
    assert result.completed_codes == result.pending_codes == 0
    assert result.changed_files == ()
    assert updater.v2.read_code("600001").cells == updater.v3.read_code("600001").cells == ()
    assert any("结果 无真实日线" in message and "完整配对 0/0" in message for message in messages)
    assert any("无真实日线 1" in message and "待重试 0" in message for message in messages)
    assert updater.execute(observed).no_trade_data_codes == 1
    assert len(supplier.calls) == 2


def test_unpaired_only_window_does_not_report_no_trade_data_or_success(tmp_path):
    class UnpairedSupplier(Supplier):
        def fetch_window(self, security, dates):
            window = super().fetch_window(security, dates)
            return replace(window, cells=tuple(replace(cell, status="qfq_missing", qfq=None) for cell in window.cells))

    result = QfqUpdater(tmp_path, UnpairedSupplier(days=DAYS)).execute(
        datetime.combine(DAYS[-1], datetime.min.time(), tzinfo=SHANGHAI).replace(hour=16)
    )
    assert result.no_trade_data_codes == result.completed_codes == 0
    assert result.pending_codes == 1
    assert [(item.reason, item.count) for item in result.pending_reasons] == [("tencent_history_pending", 1)]
