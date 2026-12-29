"""Published history and short-window feedback must reflect actual supplier coverage."""

from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import date, datetime

import pytest

from tests.helpers.download.configuration import HistorySyncConfigurationFixture as HistorySyncConfiguration
from tests.helpers.download.history.baostock_gateway import BaoStockResult
from tests.helpers.download.history.history_supplier_router import (
    Baseline,
    BuildCurrentUniverse,
    BuildHistoryRouter,
    HistorySyncAfter,
    Prices,
)
from tests.helpers.download.history.history_sync_progress import CompactProgressLog
from tests.helpers.download.history.infra.history_sync import BuildCodeDownload, ProgressRecorder
from tests.helpers.download.history.qfq_windows import SHANGHAI, PlainFeedback, QfqUpdater, Supplier
from tests.helpers.download.history.tencent_history_supplier import ROW, TencentHttp
from tests.helpers.download.history_fixtures import RunHistoryFixture
from tests.helpers.download.qfq import DAYS, PublishWindows, QfqWindowFixture
from tests.helpers.shared.configuration import SQLitePolicyFixture
from trader.download.domain.baostock_daily import BaoStockCalendar, BaoStockDailySpec
from trader.download.domain.history_supplier_failure import HistorySupplierPendingError
from trader.download.domain.published_history import PublishedHistoryWindow
from trader.download.entrypoints.history_sync_progress import StderrHistorySyncProgress
from trader.download.infra import history_sync_io
from trader.download.infra.baostock_gateway import BaoStockRowGateway
from trader.download.infra.history_control_index import HistoryControlIndex
from trader.download.infra.history_direct_prices import HistoryDirectPrices
from trader.download.infra.history_download_index import HistoryDownloadIndex
from trader.download.infra.history_snapshot_reader import HistorySnapshotReader
from trader.training.infra.d25.labels import VerifiedD25Close


@pytest.mark.parametrize("failure", ("inverted_qfq", "invalid_raw", "no_anchor", "suspended_anchor"))
def test_baostock_invalid_prices_leave_retryable_gaps_then_mixed_repairs_keep_anchors(tmp_path, failure):
    days = (date(2026, 9, 8), date(2026, 9, 9), date(2026, 9, 10))

    class Source(Baseline):
        __version__ = "fixture"

        def fetch_code(self, security, dates):
            self.calls.append((security.code, dates))
            return BaoStockRowGateway(self, python_version="fixture", dependency_versions=()).fetch_code_download(
                BaoStockDailySpec(sessions=len(dates), source_cutoff=dates[-1]), security, BaoStockCalendar(dates),
            )

        def query_history_k_data_plus(self, code, fields, start_date, end_date, *, adjustflag, frequency):
            rows = []
            for day in days:
                if not start_date <= day.isoformat() <= end_date:
                    continue
                suspended = day == days[0] or (len(self.calls) == 1 and failure == "suspended_anchor" and day == days[2])
                high, low = ("10", "10") if suspended else ("11", "9")
                volume, amount = ("0", "0") if suspended else ("10000", "100000")
                flag = adjustflag
                if len(self.calls) == 1:
                    if day == days[1] and failure == "inverted_qfq" and adjustflag == "2":
                        high = "8"
                    if day == days[1] and failure == "invalid_raw" and adjustflag == "3":
                        low = "11"
                    if failure == "no_anchor" or failure == "suspended_anchor" and day != days[2]:
                        flag = "3"
                elif day != days[2]:
                    flag = "3"
                rows.append((day.isoformat(), code, "10", high, low, "10", "10", volume, amount,
                             flag, "0", "0" if suspended else "1", "0", "0"))
            return BaoStockResult(tuple(fields.split(",")), rows)

    baseline = Source(days)
    http = TencentHttp()
    http.raw = []
    http.adjusted = {"day": [[day.isoformat(), *ROW[1:9], "1", "0"] for day in days]}
    config = HistorySyncConfiguration(
        tmp_path, sessions=3, reread_sessions=2, minimum_free_bytes=0, reference_root=tmp_path.parent / "reference",
    )

    def sync():
        router = BuildHistoryRouter(baseline, http.supplier(), BuildCurrentUniverse("600001"))
        return RunHistoryFixture(config, router, clock=lambda: HistorySyncAfter(days[-1]))

    control = HistoryControlIndex(tmp_path / "catalog.sqlite3", sqlite_policy=SQLitePolicyFixture())
    reader = HistorySnapshotReader(tmp_path, sqlite_policy=SQLitePolicyFixture())
    assert sync().unresolved_price_cells == 3
    prior = control.load_state().published_snapshot
    before = reader.read_published_code_window("600001", days, prior)
    assert all(cell.status == "unknown_missing" for cell in before)
    assert sync().unresolved_price_cells == 0
    current = control.load_state().published_snapshot
    after = reader.read_published_code_window("600001", days, current)
    assert tuple(cell.status for cell in after) == ("supplier_marked_suspended", "complete", "complete")
    assert tuple(cell.qfq.reconstructed_from for cell in after) == (days[0], days[2], None)
    rows = tuple(reader.iter_training_rows(current, days, ("600001",), industry_snapshot=None))
    assert tuple(map(VerifiedD25Close, rows)) == (None, None, 10)
    assert sync().unresolved_price_cells == 0 and baseline.calls == [("600001", days)] * 2
    assert reader.read_published_code_window("600001", days, prior) == before


@pytest.mark.parametrize("conflict", (False, True))
def test_unqualified_tencent_day_remains_retryable_until_same_source_prices_agree(tmp_path, conflict):
    days = (date(2026, 9, 8), date(2026, 9, 9), date(2026, 9, 10))

    class UnavailableBaseline(Baseline):
        def fetch_code(self, security, dates):
            self.calls.append((security.code, dates))
            return super().fetch_code(security, dates)

    baseline = UnavailableBaseline(days)
    http = TencentHttp()
    prices = [[day.isoformat(), *ROW[1:]] for day in days]
    http.raw = prices if conflict else []
    adjusted = [row.copy() for row in prices]
    if conflict:
        adjusted[1][1:5] = ["20", "21", "22", "19"]
    else:
        for row in adjusted:
            row[9] = "1"
    http.adjusted = {"day": adjusted}
    config = HistorySyncConfiguration(
        tmp_path, sessions=3, reread_sessions=2, minimum_free_bytes=0, reference_root=tmp_path.parent / "reference"
    )

    def sync():
        router = BuildHistoryRouter(baseline, http.supplier(), BuildCurrentUniverse("600001"))
        return RunHistoryFixture(config, router, clock=lambda: HistorySyncAfter(days[-1]))

    control = HistoryControlIndex(tmp_path / "catalog.sqlite3", sqlite_policy=SQLitePolicyFixture())
    reader = HistorySnapshotReader(tmp_path, sqlite_policy=SQLitePolicyFixture())
    for attempt in (1, 2):
        result = sync()
        assert result.unresolved_price_cells == 3 and result.reason == "history_price_gaps_remaining"
        assert baseline.calls == [("600001", days)] * attempt
        assert len(http.calls) == 2 * attempt
    snapshot = control.load_state().published_snapshot
    before = reader.read_published_code_window("600001", days, snapshot)
    assert {cell.status for cell in before} == ({"qfq_missing"} if conflict else {"unknown_missing"})
    assert all(cell.qfq is None for cell in before)
    http.raw, http.adjusted = prices, {"day": prices}
    assert sync().unresolved_price_cells == 0
    current = reader.read_published_code_window("600001", days, control.load_state().published_snapshot)
    assert all(cell.status == "complete" and cell.qfq.close_price == cell.unadjusted.close_price == 10.5 for cell in current)
    assert reader.read_published_code_window("600001", days, snapshot) == before


@pytest.mark.parametrize("recovers", (False, True))
def test_history_sends_failed_stock_to_baostock_after_single_tencent_summary(tmp_path, capsys, recovers):
    days = (date(2026, 9, 8), date(2026, 9, 9), date(2026, 9, 10))

    class FailedOnce(Prices):
        def __init__(self):
            super().__init__()
            self.attempted_codes = []

        def fetch_window(self, security, dates, **kwargs):
            self.attempted_codes.append(security.code)
            if security.code == "600001" and (not recovers or self.attempted_codes.count(security.code) == 1):
                raise HistorySupplierPendingError(PublishedHistoryWindow(security.code, ()))
            return super().fetch_window(security, dates, **kwargs)

    prices = FailedOnce()

    class RepairBaseline(Baseline):
        def fetch_code(self, security, dates):
            assert Counter(prices.attempted_codes) == {"600001": 1, "600002": 1}
            self.calls.append((security.code, dates))
            if not recovers:
                raise RuntimeError("fixture_baostock_unavailable")
            return BuildCodeDownload(security.code, dates, 2.0)

    baseline = RepairBaseline(days)
    config = HistorySyncConfiguration(
        tmp_path, sessions=3, reread_sessions=2, minimum_free_bytes=0, reference_root=tmp_path.parent / "reference"
    )
    with ThreadPoolExecutor(max_workers=2) as workers, ThreadPoolExecutor(max_workers=1) as writer:
        result = RunHistoryFixture(
            config,
            BuildHistoryRouter(baseline, prices, BuildCurrentUniverse("600001", "600002")),
            clock=lambda: HistorySyncAfter(days[-1]),
            progress=StderrHistorySyncProgress(monotonic=lambda: 0.0),
            worker_pool=workers,
            writer_pool=writer,
        )

    assert result.state == "completed"
    assert Counter(prices.attempted_codes) == {"600001": 1, "600002": 1}
    assert baseline.calls == [("600001", days)]
    logs = CompactProgressLog(capsys.readouterr().err)
    lines = logs.splitlines()
    summary_positions = [index for index, line in enumerate(lines) if "Tencent下载 00:00:00 | 完成 |" in line]
    summaries = [lines[index] for index in summary_positions]
    assert len(summaries) == 1
    assert "失败 1 股 | 其中待重试 1 股" in summaries[0]
    repair_position = next(index for index, line in enumerate(lines) if "BaoStock补缺 00:00:00 | 开始 |" in line)
    assert summary_positions[0] < repair_position
    assert sum("Tencent下载 00:00:00 | 重试 |" in line for line in lines) == 1
    assert sum("数据库文件校验 00:00:00 | 完成 |" in line for line in lines) == 1
    assert result.unresolved_price_cells == (0 if recovers else 3)
    assert HistoryDownloadIndex(tmp_path / "catalog.sqlite3", sqlite_policy=SQLitePolicyFixture()).gaps_by_code() == ({} if recovers else {"600001": days})


def test_history_baostock_replaces_partial_tencent_window_before_publication(tmp_path):
    days = (date(2026, 9, 8), date(2026, 9, 9), date(2026, 9, 10))

    class PartialOnce(Prices):
        def fetch_window(self, security, dates, **kwargs):
            window = super().fetch_window(security, dates, **kwargs)
            if len(self.calls) == 1:
                cells = (replace(window.cells[0], qfq=None, status="qfq_missing"), *window.cells[1:])
                raise HistorySupplierPendingError(replace(window, cells=cells))
            return window

    prices = PartialOnce()

    class RepairBaseline(Baseline):
        def fetch_code(self, security, dates):
            self.calls.append((security.code, dates))
            return BuildCodeDownload(security.code, dates, 2.0)

    baseline = RepairBaseline(days)
    config = HistorySyncConfiguration(
        tmp_path, sessions=3, reread_sessions=2, minimum_free_bytes=0, reference_root=tmp_path.parent / "reference"
    )
    result = RunHistoryFixture(
        config,
        BuildHistoryRouter(baseline, prices, BuildCurrentUniverse("600001")),
        clock=lambda: HistorySyncAfter(days[-1]),
    )

    assert result.state == "completed" and result.unresolved_price_cells == 0
    assert prices.calls == [days]
    assert baseline.calls == [("600001", days)]
    current_snapshot = HistoryControlIndex(tmp_path / "catalog.sqlite3", sqlite_policy=SQLitePolicyFixture()).load_state().published_snapshot
    assert current_snapshot is not None
    first_day = HistorySnapshotReader(tmp_path, sqlite_policy=SQLitePolicyFixture()).read_day(days[0], current_snapshot)
    assert len(first_day) == 1 and first_day[0].cell.status == "complete"
    assert first_day[0].cell.qfq.close_price == days[0].day + 2.0


def test_history_next_run_excludes_deferred_qfq_dates(tmp_path):
    days = (date(2026, 9, 8), date(2026, 9, 9), date(2026, 9, 10))

    class MixedGaps(Prices):
        def fetch_window(self, security, dates, **kwargs):
            window = super().fetch_window(security, dates, **kwargs)
            if len(self.calls) == 1:
                cells = (
                    replace(window.cells[0], qfq=None, status="qfq_missing"),
                    replace(window.cells[1], qfq=None, status="qfq_missing"),
                    window.cells[2],
                )
                raise HistorySupplierPendingError(replace(window, cells=cells), "tencent_qfq_invalid_price", days[:1])
            return window

    prices = MixedGaps()
    config = HistorySyncConfiguration(
        tmp_path, sessions=3, reread_sessions=2, minimum_free_bytes=0, reference_root=tmp_path.parent / "reference"
    )
    supplier = BuildHistoryRouter(Baseline(days), prices, BuildCurrentUniverse("600001"))
    first = RunHistoryFixture(config, supplier, clock=lambda: HistorySyncAfter(days[-1]))
    assert first.unresolved_price_cells == 2
    assert prices.calls == [days]
    result = RunHistoryFixture(
        config,
        supplier,
        clock=lambda: HistorySyncAfter(days[-1]),
    )

    assert result.state == "completed" and result.unresolved_price_cells == 1
    assert prices.calls == [days, days[1:]]
    index = HistoryDownloadIndex(tmp_path / "catalog.sqlite3", sqlite_policy=SQLitePolicyFixture())
    assert index.gaps_by_code() == {"600001": days[:1]}
    assert index.gaps_by_code(days) == {}


def test_interrupted_initial_publication_defers_known_invalid_qfq_without_reloading_full_prices(tmp_path, monkeypatch):
    days = (date(2026, 9, 8), date(2026, 9, 9), date(2026, 9, 10))

    class InvalidQfq(Prices):
        def fetch_window(self, security, dates, **kwargs):
            window = super().fetch_window(security, dates, **kwargs)
            if security.code == "600001":
                partial = replace(
                    window, cells=(replace(window.cells[0], qfq=None, status="qfq_missing"), *window.cells[1:])
                )
                raise HistorySupplierPendingError(partial, "tencent_qfq_invalid_price", (days[0],))
            return window

    supplier = BuildHistoryRouter(Baseline(days), InvalidQfq(), BuildCurrentUniverse("600001", "600002"))
    config = HistorySyncConfiguration(
        tmp_path, sessions=3, reread_sessions=2, minimum_free_bytes=0, reference_root=tmp_path.parent / "reference"
    )
    publish = history_sync_io.PublishHistorySnapshot

    def interrupted(*args):
        raise RuntimeError("fixture_publication_failed")

    monkeypatch.setattr(history_sync_io, "PublishHistorySnapshot", interrupted)
    assert RunHistoryFixture(config, supplier, clock=lambda: HistorySyncAfter(days[-1])).state == "failed"
    monkeypatch.setattr(history_sync_io, "PublishHistorySnapshot", publish)

    def no_full_reload(*args):
        raise AssertionError("deferred or completed stock must not reload its download window")

    monkeypatch.setattr(HistoryDirectPrices, "read_for_download", no_full_reload)
    progress = ProgressRecorder()
    result = RunHistoryFixture(config, supplier, clock=lambda: HistorySyncAfter(days[-1]), progress=progress)
    assert result.state == "completed", result.reason
    assert result.reason == "history_price_gaps_remaining" and result.unresolved_price_cells == 1
    index = HistoryDownloadIndex(tmp_path / "catalog.sqlite3", sqlite_policy=SQLitePolicyFixture())
    assert index.gaps_by_code() == {"600001": days[:1]}
    assert index.gaps_by_code(days) == {}
    summary = next(item.tencent_summary for item in progress.values if item.tencent_summary is not None)
    assert summary.succeeded_codes == 1 and summary.reused_codes == 1
    assert summary.pending_codes == 1 and summary.failed_codes == 1


@pytest.mark.parametrize(
    "amount, volume, accepted",
    (
        (1628277200.0, 1000000.0, True),
        (1628200000.0, 1000800.0, True),
        (1628200000.0, 1002000.0, False),
        (1626000000.0, 1000000.0, False),
    ),
)
def test_activity_revision_fills_gap_without_changing_old_snapshot(tmp_path, amount, volume, accepted):
    days = (date(2026, 10, 21), date(2026, 10, 22), date(2026, 10, 23))

    class RefinedPrices(Prices):
        def __init__(self):
            super().__init__()
            self.refined = False

        def fetch_window(self, security, dates, **kwargs):
            window = super().fetch_window(security, dates, **kwargs)
            cells = []
            for cell in window.cells:
                if cell.trade_date != days[-1]:
                    cells.append(cell)
                    continue
                raw = replace(
                    cell.unadjusted,
                    amount=amount if self.refined else 1628280000.0,
                    volume=volume if self.refined else 1000000.0,
                )
                qfq = replace(cell.qfq, amount=amount, volume=volume) if self.refined else None
                cells.append(
                    replace(cell, unadjusted=raw, qfq=qfq, status="complete" if self.refined else "qfq_missing")
                )
            return replace(window, cells=tuple(cells))

    prices = RefinedPrices()
    supplier = BuildHistoryRouter(Baseline(days), prices, BuildCurrentUniverse("600001"))
    config = HistorySyncConfiguration(
        tmp_path, sessions=3, reread_sessions=2, minimum_free_bytes=0, reference_root=tmp_path.parent / "reference"
    )
    first = RunHistoryFixture(config, supplier, clock=lambda: HistorySyncAfter(days[-1]))
    assert first.unresolved_price_cells == 1
    original = HistoryControlIndex(tmp_path / "catalog.sqlite3", sqlite_policy=SQLitePolicyFixture()).load_state().published_snapshot
    assert original is not None
    old_rows = HistorySnapshotReader(tmp_path, sqlite_policy=SQLitePolicyFixture()).read_day(days[-1], original)

    prices.refined = True
    retried = RunHistoryFixture(config, supplier, clock=lambda: HistorySyncAfter(days[-1]))

    assert retried.state == "completed" and retried.unresolved_price_cells == (0 if accepted else 1)
    assert HistorySnapshotReader(tmp_path, sqlite_policy=SQLitePolicyFixture()).read_day(days[-1], original) == old_rows
    latest = HistoryControlIndex(tmp_path / "catalog.sqlite3", sqlite_policy=SQLitePolicyFixture()).load_state().published_snapshot
    assert latest is not None
    expected_status = "complete" if accepted else "qfq_missing"
    rows = HistorySnapshotReader(tmp_path, sqlite_policy=SQLitePolicyFixture()).read_day(days[-1], latest)
    assert all(row.cell.status == expected_status for row in rows)
    if accepted:
        assert all(row.cell.unadjusted.amount == amount and row.cell.unadjusted.volume == volume for row in rows)
        assert HistoryDownloadIndex(tmp_path / "catalog.sqlite3", sqlite_policy=SQLitePolicyFixture()).gaps_by_code() == {}
    else:
        tasks = HistoryDownloadIndex(tmp_path / "catalog.sqlite3", sqlite_policy=SQLitePolicyFixture()).tasks()
        assert tasks and all(task.failure == "history_tail_raw_price_conflict" for task in tasks)


@pytest.mark.parametrize("mode", ("complete", "missing", "pending", "invalid_qfq_price", "unclassified_failure"))
def test_actual_tencent_coverage_controls_retry_and_survives_restart(tmp_path, capsys, mode):
    days = (date(2026, 9, 7), date(2026, 9, 8), date(2026, 9, 9))
    repair_codes = []

    class RepairBaseline(Baseline):
        def fetch_code(self, security, dates):
            repair_codes.append(security.code)
            return super().fetch_code(security, dates)

    class PartialPrices(Prices):
        def fetch_window(self, security, dates, **kwargs):
            window = super().fetch_window(security, dates, **kwargs)
            if mode == "complete":
                return window
            if mode == "unclassified_failure":
                raise RuntimeError("transport_failed")
            partial = replace(
                window, cells=(replace(window.cells[0], qfq=None, status="qfq_missing"), *window.cells[1:])
            )
            if mode in {"pending", "invalid_qfq_price"}:
                reason = "tencent_qfq_invalid_price" if mode == "invalid_qfq_price" else "tencent_history_pending"
                unusable = (days[0],) if mode == "invalid_qfq_price" else ()
                raise HistorySupplierPendingError(partial, reason, unusable)
            return partial

    baseline = RepairBaseline(days)
    config = HistorySyncConfiguration(
        tmp_path, sessions=3, reread_sessions=2, minimum_free_bytes=0, reference_root=(tmp_path).parent / "reference"
    )
    progress = ProgressRecorder(terminal=StderrHistorySyncProgress())
    result = RunHistoryFixture(
        config, BuildHistoryRouter(baseline, PartialPrices()), clock=lambda: HistorySyncAfter(days[-1]), progress=progress
    )
    assert result.state == "completed"
    assert baseline.calls == []
    expected_missing = (
        2 if mode in {"missing", "pending", "invalid_qfq_price"} else 6 if mode == "unclassified_failure" else 0
    )
    assert result.unresolved_price_cells == expected_missing
    logs = CompactProgressLog(capsys.readouterr().err)
    if mode in {"missing", "pending", "invalid_qfq_price"}:
        expected_reason = "tencent_qfq_invalid_price" if mode == "invalid_qfq_price" else "tencent_history_pending"
        confirmed = [entry for entry in progress.values if entry.price_coverage is not None]
        assert sorted(entry.current_item for entry in confirmed) == ["600001", "600002"]
        for entry in confirmed:
            coverage = entry.price_coverage
            assert (coverage.expected, coverage.raw, coverage.qfq, coverage.paired, coverage.missing) == (3, 3, 2, 2, 1)
            assert entry.failure_reason == expected_reason
        # Request failures appear before persistence confirms the coverage of the partial window.
        pending = [line for line in logs.splitlines() if "处理 Tencent下载 | 结果 待重试" in line]
        assert len(pending) == 2
        expected_counts = (
            "raw 3/3 | qfq 2/3 | 完整配对 2/3 | 缺日 1 |"
            if mode == "missing" else "raw -/3 | qfq -/3 | 完整配对 -/3 | 缺日 未知 |"
        )
        for line in pending:
            assert expected_counts in line and f" | 原因 {expected_reason}" in line
        if mode == "invalid_qfq_price":
            assert "其中待重试 2 股" in logs
    else:
        assert "完整 2 股" in logs if mode == "complete" else "失败 2 股" in logs
    previous = HistoryControlIndex(tmp_path / "catalog.sqlite3", sqlite_policy=SQLitePolicyFixture()).load_state().published_snapshot
    old_rows = HistorySnapshotReader(tmp_path, sqlite_policy=SQLitePolicyFixture()).read_day(days[-1], previous)
    baseline.calls.clear()
    repair_codes.clear()
    retry_prices = Prices()
    retried = RunHistoryFixture(config, BuildHistoryRouter(baseline, retry_prices), clock=lambda: HistorySyncAfter(days[-1]))
    assert retried.unresolved_price_cells == (2 if mode == "invalid_qfq_price" else 0)
    assert baseline.calls == []
    if mode in {"missing", "pending"}:
        assert len(retry_prices.calls) == 2
    elif mode == "invalid_qfq_price":
        assert retried.state == "completed"
        assert retried.reason == "history_price_gaps_remaining"
        assert retry_prices.calls == []
        assert sorted(repair_codes) == ["600001", "600002"]
    assert HistorySnapshotReader(tmp_path, sqlite_policy=SQLitePolicyFixture()).read_day(days[-1], previous) == old_rows


@pytest.mark.parametrize("repair_retryable", (False, True))
@pytest.mark.parametrize("interrupt_publication", (False, True))
def test_deferred_qfq_gap_is_not_successful_reuse_in_mixed_retry_summary(
    tmp_path, capsys, monkeypatch, repair_retryable, interrupt_publication
):
    days = (date(2026, 9, 8), date(2026, 9, 9), date(2026, 9, 10))

    class MixedPrices(Prices):
        def __init__(self):
            super().__init__()
            self.repair = False
            self.requested_codes = []

        def fetch_window(self, security, dates, **kwargs):
            self.requested_codes.append(security.code)
            window = super().fetch_window(security, dates, **kwargs)
            if security.code == "600001" or (self.repair and security.code != "600002"):
                return window
            partial = replace(
                window, cells=(replace(window.cells[0], qfq=None, status="qfq_missing"), *window.cells[1:])
            )
            if security.code == "600002":
                raise HistorySupplierPendingError(partial, "tencent_qfq_invalid_price", (days[0],))
            reason = "tencent_history_pending" if security.code == "600003" else "tencent_qfq_page_stalled"
            raise HistorySupplierPendingError(partial, reason)

    prices = MixedPrices()
    baseline = Baseline(days)
    supplier = BuildHistoryRouter(baseline, prices, BuildCurrentUniverse("600001", "600002", "600003", "600004"))
    config = HistorySyncConfiguration(
        tmp_path, sessions=3, reread_sessions=2, minimum_free_bytes=0, reference_root=(tmp_path).parent / "reference"
    )
    first = RunHistoryFixture(config, supplier, clock=lambda: HistorySyncAfter(days[-1]))
    assert first.state == "completed" and first.unresolved_price_cells == 3
    control = HistoryControlIndex(tmp_path / "catalog.sqlite3", sqlite_policy=SQLitePolicyFixture())
    index = HistoryDownloadIndex(tmp_path / "catalog.sqlite3", sqlite_policy=SQLitePolicyFixture())
    previous = control.load_state().published_snapshot
    assert previous is not None
    reader = HistorySnapshotReader(tmp_path, sqlite_policy=SQLitePolicyFixture())
    old_rows = reader.read_day(days[0], previous)
    prices.repair = repair_retryable
    prices.requested_codes.clear()

    if interrupt_publication:

        def fail_publication(*_args):
            raise RuntimeError("fixture_publication_failed")

        with monkeypatch.context() as patch:
            patch.setattr(history_sync_io, "PublishHistorySnapshot", fail_publication)
            interrupted = RunHistoryFixture(config, supplier, clock=lambda: HistorySyncAfter(days[-1]))
        assert interrupted.state == "failed"
        assert interrupted.reason == "fixture_publication_failed"
        assert control.load_state().published_snapshot == previous
        assert index.pending(previous.sequence) is not None

    progress = StderrHistorySyncProgress()
    result = RunHistoryFixture(config, supplier, clock=lambda: HistorySyncAfter(days[-1]), progress=progress)
    progress.publish_result(result)

    assert result.state == "completed", result.reason
    assert result.reason == "history_price_gaps_remaining"
    assert result.unresolved_price_cells == (1 if repair_retryable else 3)
    assert set(prices.requested_codes) == {"600003", "600004"}
    assert baseline.calls == []
    assert index.gaps_by_code().get("600002", ()) == (days[0],)
    assert index.gaps_by_code(days).get("600002", ()) == ()
    current_snapshot = control.load_state().published_snapshot
    assert current_snapshot is not None and current_snapshot.sequence == previous.sequence + 1
    assert index.pending(current_snapshot.sequence) is None
    assert reader.read_day(days[0], previous) == old_rows
    rows = reader.read_day(days[0], current_snapshot)
    assert next(row.cell.status for row in rows if row.cell.code == "600002") == "qfq_missing"
    expected_status = "complete" if repair_retryable else "qfq_missing"
    assert all(row.cell.status == expected_status for row in rows if row.cell.code in {"600003", "600004"})

    logs = CompactProgressLog(capsys.readouterr().err)
    successful = 3 if repair_retryable else 1
    failed = 0 if repair_retryable else 2
    reused = 3 if repair_retryable and interrupt_publication else 1
    assert f"完整 {successful} 股 | 部分 1 股 | 失败 {failed} 股 | 其中待重试 {failed} 股" in logs
    assert f"其中本地复用 {reused} 股" in logs
    assert "history_validation_failed" not in logs


def test_qfq_transport_failure_preserves_old_window_and_never_calls_baostock(tmp_path):
    class PendingSupplier(Supplier):
        def fetch_window(self, security, dates):
            raise HistorySupplierPendingError(QfqWindowFixture(security.code, dates[:-1]))

    messages = []
    updater = replace(
        QfqUpdater(tmp_path, PendingSupplier()), report=lambda message: messages.append(PlainFeedback(message))
    )
    PublishWindows(updater.v2, (QfqWindowFixture("600001", price=15),), "old")
    old = updater.v2.read_code("600001")
    observed = datetime.combine(DAYS[-1], datetime.min.time(), tzinfo=SHANGHAI).replace(hour=16)
    result = updater.execute(observed)
    assert result.pending_codes == 1 and result.completed_codes == 0
    assert updater.v2.read_code("600001") == old
    assert any("处理 Tencent下载 | 结果 待重试" in message for message in messages)
    assert any("原因 tencent_history_pending" in message for message in messages)
