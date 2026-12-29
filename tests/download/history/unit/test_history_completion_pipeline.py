"""Coverage evidence and durable asynchronous writes share one completion boundary."""

import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import date, timedelta
from functools import partial
from itertools import count
from threading import Event, Lock, get_ident

import pytest

from tests.helpers.download import history_fixtures
from tests.helpers.download.history.history_sync_progress import CompactProgressLog
from tests.helpers.download.history.infra.history_sync import (
    NOW,
    BuildCodeDownload,
    BuildHistoryConfiguration,
    FakeSupplier,
    ProgressRecorder,
)
from tests.helpers.download.history_fixtures import RunHistoryFixture
from tests.helpers.shared.configuration import SQLitePolicyFixture
from tests.helpers.training.current_industry import CurrentIndustrySnapshotFixture
from trader.download.domain.history_price_coverage import HistoryPriceCoverage
from trader.download.domain.history_revision import HistoryRevision, HistoryTrainingPoint, HistoryTrainingRow
from trader.download.domain.security_master import ListedSecurity
from trader.download.entrypoints.history_sync_progress import StderrHistorySyncProgress
from trader.download.infra import history_download_flow as module
from trader.download.infra.history_control_index import (
    HistoryControlIndex,
    HistoryMaintenanceAlreadyRunningError,
    HistoryMaintenanceLock,
)
from trader.download.infra.history_direct_prices import HistoryDirectPrices
from trader.download.infra.history_download_index import HistoryDownloadIndex
from trader.download.infra.history_prices import HistoryPricePartition, HistoryPriceWriteSession
from trader.download.infra.history_snapshot_reader import HistorySnapshotReader
from trader.download.infra.history_sqlite_activity import HistorySQLiteActivity
from trader.download.infra.history_sync_io import HistorySyncResources
from trader.infra.shutdown import ShutdownBudget
from trader.recommendation.domain.outcomes.prediction_target import PredictionTarget
from trader.recommendation.domain.publication.models import Strategy
from trader.training.infra.d25.v2.contracts import V2_D25_PROFILE
from trader.training.infra.d25.v3.contracts import V3_D25_PROFILE
from trader.training.infra.sample_builder import _SampleBuildState

DAYS = (date(2026, 9, 8), date(2026, 9, 9), date(2026, 9, 10))


@pytest.mark.parametrize("phase", ("write", "close"))
def test_cancelled_history_returns_within_budget_and_retains_lease_until_writer_closes(tmp_path, monkeypatch, phase):
    entered, release = Event(), Event()
    entered_at = []
    closed = []
    commit, close = HistoryDirectPrices.commit_pipeline, HistoryDirectPrices.close_pipeline

    def blocked_commit(prices, results):
        commit(prices, results)
        if phase == "write":
            entered_at.append(time.monotonic())
            entered.set()
            assert release.wait(5)

    def blocked_close(prices):
        if phase == "close":
            entered_at.append(time.monotonic())
            entered.set()
            assert release.wait(5)
        close(prices)
        closed.append(get_ident())

    monkeypatch.setattr(HistoryDirectPrices, "commit_pipeline", blocked_commit)
    monkeypatch.setattr(HistoryDirectPrices, "close_pipeline", blocked_close)
    monkeypatch.setattr(history_fixtures, "HistorySyncResources", partial(HistorySyncResources, shutdown=ShutdownBudget(0.05)))
    network, writer = ThreadPoolExecutor(max_workers=2), ThreadPoolExecutor(max_workers=1)
    try:
        result = RunHistoryFixture(
            BuildHistoryConfiguration(tmp_path), FakeSupplier(DAYS), clock=lambda: NOW,
            worker_pool=network, writer_pool=writer, cancel_requested=entered.is_set,
        )
        assert entered.is_set() and result.state == "cancelled"
        assert time.monotonic() - entered_at[0] < 1
        assert not closed
        with pytest.raises(HistoryMaintenanceAlreadyRunningError), HistoryMaintenanceLock(tmp_path.with_name(".history.lock")):
            pytest.fail("a live writer lost its maintenance lease")
    finally:
        release.set()
        writer.shutdown(wait=True)
        network.shutdown(wait=True)
    assert closed and all(identity != get_ident() for identity in closed)
    with HistoryMaintenanceLock(tmp_path.with_name(".history.lock")):
        pass


def test_initial_resume_keeps_bulk_hdd_write_tuning_until_publication(tmp_path, monkeypatch):
    cancelled = False
    tunings = []
    initialize = module.HistoryDownloadFlow.__init__

    def tracked_initialize(flow, resources, *, sqlite_policy, batched_price_reads=False):
        tunings.append(resources.tuning)
        initialize(flow, resources, sqlite_policy=sqlite_policy, batched_price_reads=batched_price_reads)

    class Interrupted:
        def publish(self, progress):
            nonlocal cancelled
            if progress.stage == "tencent_history" and progress.state == "completed":
                cancelled = True

    monkeypatch.setattr(module.HistoryDownloadFlow, "__init__", tracked_initialize)
    configuration = BuildHistoryConfiguration(tmp_path)
    first = RunHistoryFixture(
        configuration,
        FakeSupplier(DAYS),
        clock=lambda: NOW,
        cancel_requested=lambda: cancelled,
        progress=Interrupted(),
        disk_kind="hdd",
    )
    assert first.state == "cancelled"
    assert HistoryControlIndex(tmp_path / "catalog.sqlite3", sqlite_policy=SQLitePolicyFixture()).load_state().published_snapshot is None
    resumed = RunHistoryFixture(configuration, FakeSupplier(DAYS), clock=lambda: NOW, disk_kind="hdd")
    assert resumed.state == "completed"
    assert len(tunings) == 2 and tunings[0] == tunings[1]
    assert tunings[1].flush_cells == 16384


def test_recovery_reads_each_physical_year_once_and_keeps_sequence_visibility(tmp_path, monkeypatch):
    days = (date(2025, 1, 2), date(2025, 2, 3), date(2025, 12, 4), date(2026, 1, 5))
    cells = BuildCodeDownload("600001", days).batch.cells
    for year in (2025, 2026):
        partition = HistoryPricePartition(tmp_path / f"prices_{year}.sqlite3", year, 1, sqlite_policy=SQLitePolicyFixture())
        partition.initialize()
        partition.save_revisions(
            tuple(
                HistoryRevision(2 if cell.trade_date == days[-1] else 1, "main", cell, None, None, None)
                for cell in cells
                if cell.trade_date.year == year
            )
        )
    opened = []
    read_connection = HistoryPricePartition._read_connection

    def counted_read(partition):
        opened.append(partition._path.name)
        return read_connection(partition)

    monkeypatch.setattr(HistoryPricePartition, "_read_connection", counted_read)
    prices = HistoryDirectPrices(tmp_path, 1, None, HistorySQLiteActivity(lambda: None, lambda: False), sqlite_policy=SQLitePolicyFixture())
    assert prices.read_for_download("600001", days) == cells[:-1]
    assert opened == ["prices_2025.sqlite3", "prices_2026.sqlite3"]


def test_waiting_pipeline_reports_running_jobs_without_advancing_durable_completion(tmp_path, monkeypatch):
    ticks = count()
    release = Event()
    progress = []

    class TestClock:
        @staticmethod
        def monotonic():
            return float(next(ticks))

    class WaitingSupplier(FakeSupplier):
        def fetch_tencent_window(self, security, dates):
            assert release.wait(10)
            return super().fetch_tencent_window(security, dates)

    class Recorder:
        def publish(self, value):
            progress.append(value)
            if value.state == "waiting" and value.pipeline and value.pipeline.inflight_codes:
                release.set()

    monkeypatch.setattr(module, "time", TestClock)
    with ThreadPoolExecutor(max_workers=1) as network, ThreadPoolExecutor(max_workers=1) as writer:
        result = RunHistoryFixture(
            replace(BuildHistoryConfiguration(tmp_path), history_workers=1),
            WaitingSupplier(DAYS),
            clock=lambda: NOW,
            worker_pool=network,
            writer_pool=writer,
            progress=Recorder(),
        )
    assert result.state == "completed", result.reason
    value = next(item for item in progress if item.state == "waiting" and item.pipeline)
    assert value.completed_units == 0 and value.pipeline.downloaded_codes == 0
    assert value.pipeline.inflight_codes == 1 and value.pipeline.pending_codes == 1
    assert value.pipeline.oldest_inflight_seconds > 0


class ShortTencentSupplier(FakeSupplier):
    def __init__(self):
        super().__init__(DAYS)

    def fetch_tencent_window(self, security, dates):
        window = super().fetch_tencent_window(security, dates)
        return replace(
            window,
            cells=tuple(
                replace(cell, status="unknown_missing", unadjusted=None, qfq=None)
                if cell.trade_date == DAYS[1]
                else cell
                for cell in window.cells
            ),
        )


def test_inferred_suspension_is_published_without_a_price_or_retry_gap(tmp_path, capsys):
    class InferredTencentSupplier(FakeSupplier):
        def fetch_tencent_window(self, security, dates):
            window = super().fetch_tencent_window(security, dates)
            return replace(
                window,
                cells=tuple(
                    replace(cell, status="tencent_inferred_suspended", unadjusted=None, qfq=None)
                    if cell.trade_date == DAYS[1]
                    else cell
                    for cell in window.cells
                ),
            )

    supplier = InferredTencentSupplier(DAYS)
    progress = StderrHistorySyncProgress()
    result = RunHistoryFixture(BuildHistoryConfiguration(tmp_path), supplier, clock=lambda: NOW, progress=progress)
    progress.publish_result(result)
    assert result.state == "completed" and result.unresolved_price_cells == 0
    current_snapshot = HistoryControlIndex(tmp_path / "catalog.sqlite3", sqlite_policy=SQLitePolicyFixture()).load_state().published_snapshot
    reader = HistorySnapshotReader(tmp_path, sqlite_policy=SQLitePolicyFixture())
    suspended = reader.read_day(DAYS[1], current_snapshot)
    assert tuple(row.code for row in suspended) == ("600001", "600002")
    assert all(row.cell.status == "tencent_inferred_suspended" for row in suspended)
    training = tuple(reader.iter_training_rows(
        current_snapshot, DAYS, ("600001", "600002"),
        industry_snapshot=CurrentIndustrySnapshotFixture(("600001", "600002")),
    ))
    assert all(
        row.point is None and row.cell_status == "tencent_inferred_suspended"
        for row in training
        if row.trade_date == DAYS[1]
    )
    assert all(row.point is not None for row in training if row.trade_date != DAYS[1])
    logs = CompactProgressLog(capsys.readouterr().err)
    assert "确认600001-600001" in logs and "确认600002-600002" in logs
    supplier.calls.clear()
    assert RunHistoryFixture(BuildHistoryConfiguration(tmp_path), supplier, clock=lambda: NOW).unresolved_price_cells == 0
    assert not supplier.calls


def test_explicit_unknown_tencent_cell_remains_retryable_without_baostock(tmp_path, capsys):
    supplier = ShortTencentSupplier()
    progress = StderrHistorySyncProgress()
    result = RunHistoryFixture(BuildHistoryConfiguration(tmp_path), supplier, clock=lambda: NOW, progress=progress)
    progress.publish_result(result)
    assert result.state == "completed", result.reason
    assert result.unresolved_price_cells == 2
    assert "baostock_prices" not in supplier.events
    current_snapshot = HistoryControlIndex(tmp_path / "catalog.sqlite3", sqlite_policy=SQLitePolicyFixture()).load_state().published_snapshot
    reader = HistorySnapshotReader(tmp_path, sqlite_policy=SQLitePolicyFixture())
    cells = reader.read_day(DAYS[1], current_snapshot)
    assert all(row.cell.status == "unknown_missing" for row in cells)
    assert all(row.cell.qfq is None or row.cell.qfq.close_price is None for row in cells)
    training = tuple(reader.iter_training_rows(
        current_snapshot, DAYS, ("600001", "600002"),
        industry_snapshot=CurrentIndustrySnapshotFixture(("600001", "600002")),
    ))
    assert all(row.point is None for row in training if row.trade_date == DAYS[1])
    assert {row.trade_date for row in training} == set(DAYS)
    logs = CompactProgressLog(capsys.readouterr().err)
    assert "history·Tencent下载" in logs and "| 完成 |" in logs
    assert "股票 600001 600001" in logs
    assert "raw 2/3 | qfq 2/3 | 完整配对 2/3 | 缺日 1 |" in logs
    assert " | 原因 tencent_history_pending" in logs
    tencent_lines = [line for line in logs.splitlines() if "Tencent下载" in line]
    last_stock = max(index for index, line in enumerate(tencent_lines) if "股票" in line)
    assert all("等待" not in line for line in tencent_lines[last_stock + 1 :])
    repaired_supplier = FakeSupplier(DAYS)
    assert RunHistoryFixture(BuildHistoryConfiguration(tmp_path), repaired_supplier, clock=lambda: NOW).unresolved_price_cells == 0
    assert len(repaired_supplier.calls) == 2
    assert all(row.cell.status == "unknown_missing" for row in reader.read_day(DAYS[1], current_snapshot))


def test_short_tencent_response_reports_actual_price_rows():
    coverage = HistoryPriceCoverage(2000, 1435, 1435, 1435, calendar_sessions=2000)
    assert coverage.missing == 565
    with pytest.raises(ValueError):
        HistoryPriceCoverage(2000, 1435, 1435, 1435, 566)


class _SampleSink:
    def record_day(self, day, candidates, missing):
        assert isinstance(day, date)
        assert len(missing) == 4 and all(0 <= count <= candidates for count in missing)

    def add_final(self, samples):
        assert not samples


def _sample_before_gap(profile):
    # A complete lookback ends at T-1. Reserve T as the signal anchor, then T+1 and T+2.
    days = tuple(date(2025, 1, 1) + timedelta(days=i) for i in range(profile.history_sessions + 3))
    state = _SampleBuildState(
        index=_SampleSink(),
        profile=profile,
        progress=None,
        calendar_positions={day: i for i, day in enumerate(days)},
        readable_dates=frozenset(days),
        allowed_codes=frozenset(("600001",)),
        d25_target=PredictionTarget(Strategy.D25, 100),
    )
    for day in days[:-3]:
        state.accept(HistoryTrainingRow("600001", day, "main", "industry", HistoryTrainingPoint(day, 10.0, 1000.0)))
    assert not state.pending_days[-1].samples
    signal = days[-3]
    state.accept(HistoryTrainingRow("600001", signal, "main", "industry", HistoryTrainingPoint(signal, 10.0, 1000.0)))
    return state, days, state.pending_days[-1].samples["600001"]


@pytest.mark.parametrize("profile", [V2_D25_PROFILE, V3_D25_PROFILE])
@pytest.mark.parametrize("explicit_suspension", [True, False])
def test_unaligned_price_gap_resets_features_and_preserves_d25_positions(profile, explicit_suspension):
    state, days, candidate = _sample_before_gap(profile)
    if explicit_suspension:
        state.accept(HistoryTrainingRow("600001", days[-2], "main", "industry", None))
    state.accept(
        HistoryTrainingRow("600001", days[-1], "main", "industry", HistoryTrainingPoint(days[-1], 11.0, 1000.0, raw_close_price=11.0), "complete")
    )
    assert len(state.rolling_codes["600001"].points) == 1
    assert candidate.future_d25_closes == [11.0, None, None, None]
    assert not state.pending_days[-1].samples


@pytest.mark.parametrize("profile", [V2_D25_PROFILE, V3_D25_PROFILE])
def test_inferred_suspension_preserves_trade_bar_features_and_d25_positions(profile):
    state, days, candidate = _sample_before_gap(profile)
    state.accept(
        HistoryTrainingRow(
            "600001",
            days[-2],
            "main",
            "industry",
            HistoryTrainingPoint(days[-2], 10.0, 0.0),
            "tencent_inferred_suspended",
        )
    )
    state.accept(
        HistoryTrainingRow("600001", days[-1], "main", "industry", HistoryTrainingPoint(days[-1], 11.0, 1000.0, raw_close_price=11.0), "complete")
    )
    assert len(state.rolling_codes["600001"].points) == profile.history_sessions + 1
    assert state.pending_days[-1].samples["600001"].trade_date == days[-1]
    assert candidate.future_d25_closes == [11.0, None, None, None]


@pytest.mark.parametrize("delisted", [False, True])
def test_listing_boundaries_are_reported_without_rows_outside_listing(tmp_path, capsys, delisted):
    class NewListing(FakeSupplier):
        def load_context(self, as_of, sessions):
            security = ListedSecurity(
                "600001", "fixture", "main", DAYS[0] if delisted else DAYS[1], DAYS[-1] if delisted else None, "test"
            )
            return super().load_context(as_of, sessions, universe=(security,))

    progress = ProgressRecorder(terminal=StderrHistorySyncProgress())
    result = RunHistoryFixture(BuildHistoryConfiguration(tmp_path), NewListing(DAYS), clock=lambda: NOW, progress=progress)
    assert result.state == "completed" and result.unresolved_price_cells == 0
    completed = [entry for entry in progress.values if entry.price_coverage is not None]
    assert completed
    for entry in completed:
        coverage = entry.price_coverage
        assert (coverage.expected, coverage.raw, coverage.qfq, coverage.paired, coverage.missing) == (2, 2, 2, 2, 0)
        assert entry.failure_reason is None
    logs = CompactProgressLog(capsys.readouterr().err)
    assert "确认600001-fixture" in logs and "完整 1 股 | 部分 0 股 | 失败 0 股" in logs
    assert "/3" not in logs


def test_slow_writer_keeps_network_busy_and_checkpoint_waits_for_commit(tmp_path, monkeypatch):
    started = Event()
    reached_capacity = Event()
    guard = Lock()
    network_count = 0
    count_at_write = []

    class ManySecurities(FakeSupplier):
        def load_context(self, as_of, sessions):
            universe = tuple(
                ListedSecurity(f"{600000 + i}", "fixture", "main", date(2000, 1, 1), None, "test") for i in range(80)
            )
            return super().load_context(as_of, sessions, universe=universe)

        def fetch_tencent_window(self, security, dates):
            nonlocal network_count
            window = super().fetch_tencent_window(security, dates)
            with guard:
                network_count += 1
                if network_count == 64:
                    reached_capacity.set()
            return window

    original = HistoryDirectPrices.commit_pipeline

    def slow_commit(prices, results):
        if not started.is_set():
            count_at_write.append(network_count)
            started.set()
            assert reached_capacity.wait(5), "network must continue while writer is blocked"
            assert network_count == 64, "completed plus in-flight payloads must stay bounded"
            assert any(value.request is not None and value.request.state == "started" for value in progress.values)
            assert not any(
                value.stage == "tencent_history" and value.request is None and value.current_item is not None
                and value.pipeline is not None and value.state in {"completed", "failed"}
                for value in progress.values
            ), "a real request must not become a durable acknowledgement while the writer is blocked"
            tasks = HistoryDownloadIndex(tmp_path / "parallel/catalog.sqlite3", sqlite_policy=SQLitePolicyFixture()).tasks()
            assert not any(task.tencent_done for task in tasks)
        return original(prices, results)

    monkeypatch.setattr(HistoryDirectPrices, "commit_pipeline", slow_commit)
    config = replace(BuildHistoryConfiguration(tmp_path / "parallel"), history_workers=2)
    progress = ProgressRecorder()
    with ThreadPoolExecutor(max_workers=2) as network, ThreadPoolExecutor(max_workers=1) as writer:
        result = RunHistoryFixture(
            config, ManySecurities(DAYS), clock=lambda: NOW, worker_pool=network, writer_pool=writer, progress=progress
        )
    assert result.state == "completed", result.reason
    assert count_at_write[0] < 64
    assert all(task.tencent_done for task in HistoryDownloadIndex(config.history_root / "catalog.sqlite3", sqlite_policy=SQLitePolicyFixture()).tasks())
    requests = [value.request for value in progress.values if value.request is not None]
    confirmations = [
        value for value in progress.values
        if value.stage == "tencent_history" and value.request is None and value.current_item is not None
        and value.pipeline is not None and value.state in {"completed", "failed"}
    ]
    expected = [f"{600000 + number}" for number in range(80)]
    assert sorted(request.code for request in requests if request.state == "started") == expected
    assert sorted(request.code for request in requests if request.state == "finished") == expected
    assert sorted(value.current_item for value in confirmations) == expected
    for code in expected:
        events = [
            "request_" + value.request.state if value.request is not None else "confirmed"
            for value in progress.values
            if value.request is not None and value.request.code == code
            or value in confirmations and value.current_item == code
        ]
        assert events == ["request_started", "request_finished", "confirmed"]
    assert any(item.pipeline and item.pipeline.write_seconds > 0 for item in progress.values)
    summary = next(item for item in progress.values if item.tencent_summary is not None)
    assert summary.pipeline is not None
    assert summary.pipeline.network_completed_codes == 80
    assert summary.pipeline.write_seconds > 0
    assert summary.pipeline.queued_codes == summary.pipeline.writing_codes == summary.pipeline.inflight_codes == 0
    monkeypatch.setattr(HistoryDirectPrices, "commit_pipeline", original)
    serial = tmp_path / "serial"
    assert RunHistoryFixture(BuildHistoryConfiguration(serial), ManySecurities(DAYS), clock=lambda: NOW).state == "completed"
    parallel_snapshot = HistoryControlIndex(config.history_root / "catalog.sqlite3", sqlite_policy=SQLitePolicyFixture()).load_state().published_snapshot
    serial_snapshot = HistoryControlIndex(serial / "catalog.sqlite3", sqlite_policy=SQLitePolicyFixture()).load_state().published_snapshot
    # Completion order may change SQLite bytes and their file fingerprints.
    # The publication metadata, coverage and every visible price must agree.
    assert replace(parallel_snapshot, partitions=serial_snapshot.partitions) == serial_snapshot
    assert [
        (part.relative_path, part.calendar_month, part.row_count, part.sequence) for part in parallel_snapshot.partitions
    ] == [
        (part.relative_path, part.calendar_month, part.row_count, part.sequence) for part in serial_snapshot.partitions
    ]
    parallel_reader = HistorySnapshotReader(config.history_root, sqlite_policy=SQLitePolicyFixture())
    serial_reader = HistorySnapshotReader(serial, sqlite_policy=SQLitePolicyFixture())
    for day in DAYS:
        assert parallel_reader.read_day(day, parallel_snapshot) == serial_reader.read_day(day, serial_snapshot)


def test_pipeline_reuses_month_connection_and_checkpoints_each_write_batch_once(tmp_path, monkeypatch):
    class FortySecurities(FakeSupplier):
        def load_context(self, as_of, sessions):
            universe = tuple(
                ListedSecurity(f"{600000 + i}", "fixture", "main", date(2000, 1, 1), None, "test") for i in range(40)
            )
            return super().load_context(as_of, sessions, universe=universe)

    opened_months = []
    checkpoint_sizes = []
    write_sizes = []
    prepare_threads = set()
    writer_threads = set()
    open_session = HistoryPricePartition.open_write_session
    finish = HistoryDownloadIndex.finish
    commit = HistoryDirectPrices.commit_pipeline
    prepare = HistoryDirectPrices.prepare

    def tracked_prepare(prices, *args, **kwargs):
        prepare_threads.add(get_ident())
        return prepare(prices, *args, **kwargs)

    def tracked_open(month, *, fresh=False, pending_sequence=None):
        opened_months.append(1)
        return open_session(month, fresh=fresh, pending_sequence=pending_sequence)

    def tracked_finish(index, completions):
        checkpoint_sizes.append(len(completions))
        return finish(index, completions)

    def tracked_commit(prices, results):
        writer_threads.add(get_ident())
        outcome = commit(prices, results)
        write_sizes.append(len(results))
        return outcome

    monkeypatch.setattr(HistoryDirectPrices, "prepare", tracked_prepare)
    monkeypatch.setattr(HistoryPricePartition, "open_write_session", tracked_open)
    monkeypatch.setattr(HistoryDownloadIndex, "finish", tracked_finish)
    monkeypatch.setattr(HistoryDirectPrices, "commit_pipeline", tracked_commit)
    with ThreadPoolExecutor(max_workers=2) as network, ThreadPoolExecutor(max_workers=1) as writer:
        result = RunHistoryFixture(
            BuildHistoryConfiguration(tmp_path),
            FortySecurities(DAYS),
            clock=lambda: NOW,
            worker_pool=network,
            writer_pool=writer,
        )

    assert result.state == "completed", result.reason
    assert opened_months == [1]
    assert sum(checkpoint_sizes) == 40
    assert len(checkpoint_sizes) < 40
    assert prepare_threads and writer_threads and prepare_threads.isdisjoint(writer_threads)
    # Network completion may leave a singleton tail; each write batch still has one checkpoint.
    assert checkpoint_sizes == write_sizes
    assert all(1 <= size <= 64 for size in checkpoint_sizes)
    assert any(size > 1 for size in checkpoint_sizes)


def test_transient_worker_and_writer_rejection_preserves_complete_history(tmp_path):
    class RejectOnce:
        def __init__(self, delegate):
            self.delegate = delegate
            self.rejections = 0

        def submit(self, function, /, *args, **kwargs):
            if not self.rejections:
                self.rejections += 1
                return None
            return self.delegate.submit(function, *args, **kwargs)

    supplier = FakeSupplier(DAYS)
    with ThreadPoolExecutor(max_workers=2) as network, ThreadPoolExecutor(max_workers=1) as writer:
        download_pool, write_pool = RejectOnce(network), RejectOnce(writer)
        result = RunHistoryFixture(
            BuildHistoryConfiguration(tmp_path),
            supplier,
            clock=lambda: NOW,
            worker_pool=download_pool,
            writer_pool=write_pool,
        )
    assert result.state == "completed", result.reason
    assert download_pool.rejections == write_pool.rejections == 1
    assert len(supplier.calls) == 2
    assert all(task.tencent_done for task in HistoryDownloadIndex(tmp_path / "catalog.sqlite3", sqlite_policy=SQLitePolicyFixture()).tasks())
    current_snapshot = HistoryControlIndex(tmp_path / "catalog.sqlite3", sqlite_policy=SQLitePolicyFixture()).load_state().published_snapshot
    assert current_snapshot is not None
    assert len(HistorySnapshotReader(tmp_path, sqlite_policy=SQLitePolicyFixture()).read_day(DAYS[-1], current_snapshot)) == 2
    supplier.calls.clear()
    assert RunHistoryFixture(BuildHistoryConfiguration(tmp_path), supplier, clock=lambda: NOW).state == "already_current"
    assert not supplier.calls


def test_permanent_worker_rejection_reports_capacity_failure_and_resumes(tmp_path):
    class RejectAll:
        def __init__(self):
            self.codes: set[str] = set()

        def submit(self, _function, /, *args, **_kwargs):
            self.codes.add(args[0].code)
            return None

    pool = RejectAll()
    supplier = FakeSupplier(DAYS)
    started = time.monotonic()
    failed = RunHistoryFixture(BuildHistoryConfiguration(tmp_path), supplier, clock=lambda: NOW, worker_pool=pool)
    elapsed = time.monotonic() - started
    assert failed.state == "failed" and failed.reason == "history_worker_unavailable"
    assert len(pool.codes) == 1 and 4.5 <= elapsed < 9
    assert not supplier.calls
    assert not any(task.tencent_done for task in HistoryDownloadIndex(tmp_path / "catalog.sqlite3", sqlite_policy=SQLitePolicyFixture()).tasks())
    assert HistoryControlIndex(tmp_path / "catalog.sqlite3", sqlite_policy=SQLitePolicyFixture()).load_state().published_snapshot is None

    resumed = RunHistoryFixture(BuildHistoryConfiguration(tmp_path), supplier, clock=lambda: NOW)
    assert resumed.state == "completed", resumed.reason
    assert len(supplier.calls) == 2
    assert all(task.tencent_done for task in HistoryDownloadIndex(tmp_path / "catalog.sqlite3", sqlite_policy=SQLitePolicyFixture()).tasks())


@pytest.mark.parametrize("failure", [OSError("disk_full"), KeyboardInterrupt()])
def test_async_write_failure_never_acknowledges_or_enters_baostock(tmp_path, monkeypatch, failure):
    supplier = FakeSupplier(DAYS)
    progress = ProgressRecorder()
    original = HistoryDirectPrices.commit_pipeline

    def fail(prices, results):
        raise failure

    monkeypatch.setattr(HistoryDirectPrices, "commit_pipeline", fail)
    with ThreadPoolExecutor(max_workers=2) as network, ThreadPoolExecutor(max_workers=1) as writer:
        result = RunHistoryFixture(
            BuildHistoryConfiguration(tmp_path), supplier, clock=lambda: NOW, worker_pool=network, writer_pool=writer,
            progress=progress,
        )
    assert result.state == ("failed" if isinstance(failure, OSError) else "cancelled")
    assert any(value.request is not None and value.request.state == "started" for value in progress.values)
    assert not any(
        value.stage == "tencent_history" and value.request is None and value.current_item is not None
        and value.pipeline is not None and value.state in {"completed", "failed"}
        for value in progress.values
    )
    assert not any(task.tencent_done for task in HistoryDownloadIndex(tmp_path / "catalog.sqlite3", sqlite_policy=SQLitePolicyFixture()).tasks())
    assert "baostock_prices" not in supplier.events
    monkeypatch.setattr(HistoryDirectPrices, "commit_pipeline", original)
    assert RunHistoryFixture(BuildHistoryConfiguration(tmp_path), supplier, clock=lambda: NOW).state == "completed"


def test_price_commit_before_checkpoint_failure_reuses_prices_without_a_fake_request(tmp_path, monkeypatch):
    class OneSecurity(FakeSupplier):
        def load_context(self, as_of, sessions):
            security = ListedSecurity("600001", "fixture", "main", date(2000, 1, 1), None, "test")
            return super().load_context(as_of, sessions, universe=(security,))

    supplier = OneSecurity(DAYS)
    finish = HistoryDownloadIndex.finish

    def fail_checkpoint(_index, _completions):
        raise OSError("checkpoint_failed")

    monkeypatch.setattr(HistoryDownloadIndex, "finish", fail_checkpoint)
    first = RunHistoryFixture(BuildHistoryConfiguration(tmp_path), supplier, clock=lambda: NOW)
    assert first.state == "failed" and len(supplier.calls) == 1
    assert not any(task.tencent_done for task in HistoryDownloadIndex(
        tmp_path / "catalog.sqlite3", sqlite_policy=SQLitePolicyFixture(),
    ).tasks())
    monkeypatch.setattr(HistoryDownloadIndex, "finish", finish)
    monkeypatch.setattr(supplier, "fetch_tencent_window", lambda *_args: pytest.fail("durable prices need no request"))
    progress = ProgressRecorder()
    resumed = RunHistoryFixture(BuildHistoryConfiguration(tmp_path), supplier, clock=lambda: NOW, progress=progress)
    assert resumed.state == "completed" and len(supplier.calls) == 1
    assert not any(value.request is not None for value in progress.values)
    confirmations = [
        value for value in progress.values
        if value.stage == "tencent_history" and value.request is None and value.current_item is not None
        and value.pipeline is not None and value.state == "completed"
    ]
    assert len(confirmations) == 1 and confirmations[0].current_item == "600001"
    assert confirmations[0].supplier_source is None


def test_async_cross_year_failure_reuses_durable_rows_on_restart(tmp_path, monkeypatch):
    days = (date(2025, 12, 31), date(2026, 1, 1), date(2026, 1, 2))
    supplier = FakeSupplier(days)
    original = HistoryPriceWriteSession.save_revision_batches

    def fail_second_year(partition, revisions):
        if revisions[0].trade_date.year == 2026:
            raise OSError("disk_full")
        return original(partition, revisions)

    monkeypatch.setattr(HistoryPriceWriteSession, "save_revision_batches", fail_second_year)
    with ThreadPoolExecutor(max_workers=2) as network, ThreadPoolExecutor(max_workers=1) as writer:
        result = RunHistoryFixture(
            BuildHistoryConfiguration(tmp_path), supplier, clock=lambda: NOW, worker_pool=network, writer_pool=writer
        )
    assert result.state == "failed"
    assert not any(task.tencent_done for task in HistoryDownloadIndex(tmp_path / "catalog.sqlite3", sqlite_policy=SQLitePolicyFixture()).tasks())
    monkeypatch.setattr(HistoryPriceWriteSession, "save_revision_batches", original)
    monkeypatch.setattr(supplier, "fetch_tencent_window", lambda *_args: (_ for _ in ()).throw(RuntimeError("offline")))
    result = RunHistoryFixture(BuildHistoryConfiguration(tmp_path), supplier, clock=lambda: NOW)
    assert result.state == "completed" and result.unresolved_price_cells == 4
    current_snapshot = HistoryControlIndex(tmp_path / "catalog.sqlite3", sqlite_policy=SQLitePolicyFixture()).load_state().published_snapshot
    assert all(
        row.cell.status == "complete" for row in HistorySnapshotReader(tmp_path, sqlite_policy=SQLitePolicyFixture()).read_day(days[0], current_snapshot)
    )
