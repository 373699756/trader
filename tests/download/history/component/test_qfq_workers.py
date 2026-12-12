from __future__ import annotations

import time
from dataclasses import replace
from datetime import datetime

from tests.helpers.download.history.qfq_windows import PlainFeedback, QfqUpdater, SHANGHAI, Supplier
from tests.helpers.download.qfq import DAYS, PublishWindows, QfqWindowFixture


def test_qfq_refills_worker_before_slowest_request_finishes(tmp_path) -> None:
    import threading
    from concurrent.futures import ThreadPoolExecutor

    third_started = threading.Event()

    class SlowFirstSupplier(Supplier):
        def fetch_window(self, security, dates):
            if security.code == "600001":
                assert third_started.wait(5), "next stock was blocked by the slowest wave member"
            if security.code == "600003":
                third_started.set()
            return super().fetch_window(security, dates)

    supplier = SlowFirstSupplier(codes=("600001", "600002", "600003"))
    with ThreadPoolExecutor(max_workers=2) as pool:
        updater = replace(QfqUpdater(tmp_path, supplier), workers=2, worker_pool=pool)
        result = updater.execute(datetime.combine(DAYS[-1], datetime.min.time(), tzinfo=SHANGHAI).replace(hour=16))
    assert third_started.is_set()
    assert result.completed_codes == 3 and result.pending_codes == 0


def test_qfq_transient_worker_rejection_does_not_leave_a_stock_pending(tmp_path) -> None:
    from concurrent.futures import ThreadPoolExecutor

    class RejectOnce:
        def __init__(self, delegate):
            self.delegate = delegate
            self.rejections = 0

        def submit(self, function, /, *args, **kwargs):
            if not self.rejections:
                self.rejections += 1
                return None
            return self.delegate.submit(function, *args, **kwargs)

    supplier = Supplier(codes=("600001", "600002"))
    observed = datetime.combine(DAYS[-1], datetime.min.time(), tzinfo=SHANGHAI).replace(hour=16)
    with ThreadPoolExecutor(max_workers=2) as pool:
        worker = RejectOnce(pool)
        updater = replace(QfqUpdater(tmp_path, supplier), workers=2, worker_pool=worker)
        result = updater.execute(observed)
    assert worker.rejections == 1
    assert result.completed_codes == 2 and result.pending_codes == 0
    assert not result.pending_reasons
    assert len(updater.v2.read_code("600001").cells) == 251
    assert len(updater.v3.read_code("600002").cells) == 61


def test_permanent_worker_rejection_stops_after_one_capacity_deadline(tmp_path) -> None:
    class RejectAll:
        def __init__(self):
            self.codes = set()

        def submit(self, function, /, *args, **kwargs):
            self.codes.add(args[0].security.code)
            return None

    supplier = Supplier(codes=("600001", "600002", "600003"))
    worker = RejectAll()
    updater = replace(QfqUpdater(tmp_path, supplier), workers=3, worker_pool=worker)
    observed = datetime.combine(DAYS[-1], datetime.min.time(), tzinfo=SHANGHAI).replace(hour=16)
    started = time.monotonic()
    result = updater.execute(observed)
    assert time.monotonic() - started >= 4.5
    assert worker.codes == {"600001"}
    assert not supplier.calls
    assert result.completed_codes == 0 and result.pending_codes == 3
    assert result.failure_reason == "qfq_worker_unavailable"
    assert {item.reason: item.count for item in result.pending_reasons} == {
        "qfq_worker_unavailable": 1,
        "worker_unavailable_before_processing": 2,
    }
    assert not result.changed_files
    assert not (tmp_path / ".checkpoint.json").exists()


def test_worker_rejection_preserves_accepted_results_and_retry_checkpoint(tmp_path, monkeypatch) -> None:
    from concurrent.futures import Future

    monkeypatch.setattr("trader.infra.workers._CAPACITY_WAIT_SECONDS", 0)

    class AcceptFirst:
        def __init__(self):
            self.codes = []

        def submit(self, function, /, *args, **kwargs):
            self.codes.append(args[0].security.code)
            if len(self.codes) != 1:
                return None
            future = Future()
            future.set_result(function(*args, **kwargs))
            return future

    supplier = Supplier(codes=("600001", "600002", "600003"))
    worker = AcceptFirst()
    updater = replace(QfqUpdater(tmp_path, supplier), workers=3, worker_pool=worker)
    observed = datetime.combine(DAYS[-1], datetime.min.time(), tzinfo=SHANGHAI).replace(hour=16)
    result = updater.execute(observed)
    assert worker.codes == ["600001", "600002"]
    assert result.completed_codes == 1 and result.pending_codes == 2
    assert result.failure_reason == "qfq_worker_unavailable"
    assert len(updater.v2.read_code("600001").cells) == 251
    assert len(updater.v3.read_code("600001").cells) == 61
    assert {item.reason: item.count for item in result.pending_reasons} == {
        "qfq_worker_unavailable": 1,
        "worker_unavailable_before_processing": 1,
    }
    retry = QfqUpdater(tmp_path, supplier).execute(observed)
    assert retry.completed_codes == 3 and retry.skipped_codes == 1
    assert retry.pending_codes == 0 and retry.failure_reason is None
    assert len(supplier.calls) == 3


def test_bounded_parallel_downloads_single_writer_and_cancelled_results_not_published(tmp_path, monkeypatch):
    import threading

    from trader.infra.workers import BoundedExecutor

    barrier = threading.Barrier(2)
    cancelled = threading.Event()
    writer_ident = threading.get_ident()

    class ParallelSupplier(Supplier):
        cancel_on_return = False

        def fetch_window(self, security, dates):
            barrier.wait(timeout=5)
            window = super().fetch_window(security, dates)
            if self.cancel_on_return:
                cancelled.set()
            return window

    supplier = ParallelSupplier(codes=("600001", "600002", "600003", "600004"))
    updater = QfqUpdater(tmp_path, supplier)
    original = updater.v2.replace_paired_windows

    def write(peer, windows, identity, configuration, **kwargs):
        assert threading.get_ident() == writer_ident
        return original(peer, windows, identity, configuration, **kwargs)

    monkeypatch.setattr(updater.v2, "replace_paired_windows", write)
    pool = BoundedExecutor(worker_count=2, queue_capacity=0, thread_name_prefix="qfq-fixture")
    pool.start()
    try:
        updater = replace(updater, workers=2, worker_pool=pool, cancel_requested=cancelled.is_set)
        observed = datetime.combine(DAYS[-1], datetime.min.time(), tzinfo=SHANGHAI).replace(hour=16)
        result = updater.execute(observed)
        assert result.completed_codes == 4 and pool.status().submitted_count == 4
        # A late successful return after cancellation must not create a new window or checkpoint.
        supplier.cancel_on_return = True
        supplier.codes = ("600005", "600006")
        result = updater.execute(observed)
        assert result.pending_codes == 2 and result.failure_reason == "cancelled"
        assert updater.v2.read_code("600005").cells == ()
    finally:
        assert pool.stop(wait=True, cancel_futures=True).completed


def test_one_unreadable_code_does_not_block_other_stocks(tmp_path, monkeypatch):
    supplier = Supplier(codes=("600001", "600002"))
    updater = QfqUpdater(tmp_path, supplier)
    context = supplier.load_qfq_context(DAYS[-1], 251)
    source = f"{context.source_versions.sdk_version}:{context.source_versions.content_hash}"
    PublishWindows(updater.v2, (QfqWindowFixture("600001"), QfqWindowFixture("600002")), source)
    original = updater.v2.read_codes

    def read(codes):
        if codes == ("600001",):
            raise RuntimeError("corrupt shard")
        return original(codes)

    monkeypatch.setattr(updater.v2, "read_codes", read)
    updater = replace(updater, workers=1)
    result = updater.execute(datetime.combine(DAYS[-1], datetime.min.time(), tzinfo=SHANGHAI).replace(hour=16))
    assert result.pending_codes == 1 and result.completed_codes == 1
    assert len(updater.v3.read_code("600002").cells) == 61


def test_reused_codes_do_not_reduce_actual_download_wave_size(tmp_path):
    supplier = Supplier(codes=("600001", "600003", "600005", "600007"))
    updater = replace(QfqUpdater(tmp_path, supplier), workers=2)
    observed = datetime.combine(DAYS[-1], datetime.min.time(), tzinfo=SHANGHAI).replace(hour=16)
    updater.execute(observed)
    supplier.codes = tuple(f"60000{index}" for index in range(1, 9))
    messages = []
    result = replace(updater, report=lambda message: messages.append(PlainFeedback(message))).execute(observed)
    stock_progress = [message for message in messages if " | 已处理 " in message and " | 股票 " in message]
    downloaded = [message for message in stock_progress if "处理 Tencent下载" in message]
    reused = [message for message in stock_progress if "处理 本地复用" in message]
    assert len(stock_progress) == 8 and len(downloaded) == len(reused) == 4
    assert {message.split(" | ")[3].split()[1] for message in downloaded} == {
        "600002",
        "600004",
        "600006",
        "600008",
    }
    assert result.completed_codes == 8 and result.skipped_codes == 4
    assert len(supplier.calls) == 8


def test_cancellation_does_not_count_late_results_or_unvisited_stocks_as_processed(tmp_path):
    cancelled = False

    class CancelSupplier(Supplier):
        def fetch_window(self, security, dates):
            nonlocal cancelled
            window = super().fetch_window(security, dates)
            cancelled = True
            return window

    supplier = CancelSupplier(codes=("600001", "600002", "600003"))
    messages = []
    updater = replace(
        QfqUpdater(tmp_path, supplier),
        report=lambda message: messages.append(PlainFeedback(message)),
        workers=2,
        cancel_requested=lambda: cancelled,
    )
    observed = datetime.combine(DAYS[-1], datetime.min.time(), tzinfo=SHANGHAI).replace(hour=16)
    result = updater.execute(observed)
    assert result.failure_reason == "cancelled" and result.pending_codes == 3
    assert result.completed_codes == 0 and result.changed_files == ()
    assert len(supplier.calls) == 1
    assert "market·已取消 | 完成 | 已处理 0/3（0.00%） | 合格 0 | 待重试 0" in messages[-1]
    assert "未处理 3" in messages[-1]
    assert not any(" | 已处理 " in message and " | 股票 " in message for message in messages)
