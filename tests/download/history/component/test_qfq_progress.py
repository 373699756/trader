from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta

import pytest

from tests.helpers.download.history.qfq_windows import IncompleteSupplier, PlainFeedback, QfqUpdater, SHANGHAI, Supplier
from tests.helpers.download.qfq import DAYS, PublishWindows, QfqWindowFixture
from tests.helpers.shared.configuration import SQLitePolicyFixture


def test_batch_progress_handles_out_of_order_completion_partial_batch_and_reuse(tmp_path, monkeypatch):
    import threading

    from trader.infra.workers import BoundedExecutor

    second_published = threading.Event()
    writer_ident = threading.get_ident()
    messages = []
    writes = []

    class OutOfOrderSupplier(Supplier):
        def fetch_window(self, security, dates):
            if security.code == "600001":
                assert second_published.wait(timeout=5)
            window = super().fetch_window(security, dates)
            if security.code == "600002":
                second_published.set()
            return window

    supplier = OutOfOrderSupplier(codes=("600001", "600002", "600003"))
    updater = QfqUpdater(tmp_path, supplier)
    original = updater.v2.replace_paired_windows

    def write(peer, windows, identity, configuration, **kwargs):
        result = original(peer, windows, identity, configuration, **kwargs)
        writes.extend(window.code for window in windows)
        return result

    def report(message):
        assert threading.get_ident() == writer_ident
        message = PlainFeedback(message)
        messages.append(message)

    monkeypatch.setattr(updater.v2, "replace_paired_windows", write)
    pool = BoundedExecutor(worker_count=2, queue_capacity=0, thread_name_prefix="qfq-progress-fixture")
    pool.start()
    try:
        updater = replace(updater, workers=2, worker_pool=pool, report=report)
        observed = datetime.combine(DAYS[-1], datetime.min.time(), tzinfo=SHANGHAI).replace(hour=16)
        result = updater.execute(observed)
        assert result.completed_codes == 3
        assert sorted(writes) == ["600001", "600002", "600003"]
        stock_progress = [message for message in messages if " | 已处理 " in message and " | 股票 " in message]
        assert len(stock_progress) == 3
        assert all("处理 Tencent下载 | 结果 合格" in message for message in stock_progress)
        assert all(
            "raw 251/251 | qfq 251/251 | 完整配对 251/251 | 缺日 0 | 原因 无" in message for message in stock_progress
        )
        assert "market·完成 | 完成 | " in messages[-1]
        ready = next(message for message in messages if "market·就绪 | 完成 | " in message)
        assert "股票 3 只" in ready and "并发 2" in ready

        messages.clear()
        resumed = updater.execute(observed)
        assert resumed.skipped_codes == 3 and resumed.changed_files == ()
        assert len(supplier.calls) == 3
        stock_progress = [message for message in messages if " | 已处理 " in message and " | 股票 " in message]
        assert len(stock_progress) == 3
        assert all("处理 本地复用 | 结果 复用" in message for message in stock_progress)
        assert "合格 3 | 待重试 0 | 其中复用 3" in messages[-1]
        assert "未处理 0" in messages[-1]
    finally:
        assert pool.stop(wait=True, cancel_futures=True).completed


def test_pending_progress_uses_one_detailed_stock_line_and_preserves_old_window(tmp_path):
    supplier = IncompleteSupplier(codes=("600001", "600002"))
    messages = []
    updater = replace(QfqUpdater(tmp_path, supplier), report=lambda message: messages.append(PlainFeedback(message)))
    PublishWindows(updater.v2, (QfqWindowFixture(),), "old-source")
    before = updater.v2.read_code("600001")
    observed = datetime.combine(DAYS[-1], datetime.min.time(), tzinfo=SHANGHAI).replace(hour=16)
    result = updater.execute(observed)
    assert result.completed_codes == 1 and result.pending_codes == 1
    assert updater.v2.read_code("600001") == before
    stock_progress = [message for message in messages if " | 已处理 " in message and " | 股票 " in message]
    assert len(stock_progress) == 2
    pending = next(message for message in stock_progress if "600001 fixture" in message)
    assert "处理 Tencent下载 | 结果 待重试" in pending
    assert "raw 247/251 | qfq 247/251 | 完整配对 247/251 | 缺日 4 |" in pending
    assert " | 缺失日期 " in pending
    assert DAYS[1].isoformat() in pending
    assert " | 原因 qfq_incomplete_raw_4_qfq_4 | 缺失日期 " in pending
    assert "market·结束（仍有待重试） | 完成 | " in messages[-1]
    assert "market·待重试原因 | 处理中 | qfq_window_incomplete 1 股" in messages[-2]
    assert [(item.reason, item.count) for item in result.pending_reasons] == [("qfq_window_incomplete", 1)]
    assert result.failure_reason is None


def test_tencent_diagnostic_counts_pending_with_new_batch_feedback():
    from scripts.download.history.tencent_download import _benchmark

    supplier = IncompleteSupplier(codes=("600001", "600002"))
    context = supplier.load_qfq_context(DAYS[-1], 251)
    observed = datetime.combine(DAYS[-1], datetime.min.time(), tzinfo=SHANGHAI).replace(hour=16)
    report = _benchmark(supplier, context, 2, 2, observed, sqlite_policy=SQLitePolicyFixture())
    assert report["completed"] == report["pending"] == 1
    assert report["failure_categories"] == {"qfq_incomplete_raw_4_qfq_4": 1}
    assert report["restart_failure_categories"] == report["failure_categories"]
    assert report["restart_skipped"] == 1 and report["restart_changed_files"] == 0


def test_preparation_pending_is_reported_without_any_download_and_hides_payload(tmp_path, monkeypatch):
    supplier = Supplier()
    messages = []
    updater = replace(QfqUpdater(tmp_path, supplier), report=lambda message: messages.append(PlainFeedback(message)))

    context = supplier.load_qfq_context(DAYS[-1], 251)
    source = f"{context.source_versions.sdk_version}:{context.source_versions.content_hash}"
    PublishWindows(updater.v2, (QfqWindowFixture(),), source)

    def read(_codes):
        raise RuntimeError("private supplier payload\nhttps://example.invalid?token=secret")

    monkeypatch.setattr(updater.v2, "read_codes", read)
    observed = datetime.combine(DAYS[-1], datetime.min.time(), tzinfo=SHANGHAI).replace(hour=16)
    result = updater.execute(observed)
    assert result.completed_codes == 0 and result.pending_codes == 1
    assert supplier.calls == []
    assert "已处理 1/1（100.00%） | 合格 0 | 待重试 1" in messages[-1]
    details = next(message for message in messages if " | 已处理 " in message and " | 股票 " in message)
    assert "600001 fixture | 处理 本地检查 | 结果 失败" in details
    assert "raw -/251 | qfq -/251 | 完整配对 -/251 | 缺日 未知 | 原因 RuntimeError" in details
    assert "payload" not in "\n".join(messages) and "secret" not in "\n".join(messages)


def test_no_applicable_dates_are_counted_separately_and_elapsed_includes_context_loading(tmp_path):
    clock = [100.0]

    class FutureListingSupplier(Supplier):
        def load_qfq_context(self, as_of, sessions):
            context = super().load_qfq_context(as_of, sessions)
            clock[0] += 65
            return replace(
                context,
                universe=tuple(replace(item, listed_on=DAYS[-1] + timedelta(days=1)) for item in context.universe),
            )

    supplier = FutureListingSupplier()
    messages = []
    updater = replace(
        QfqUpdater(tmp_path, supplier),
        report=lambda message: messages.append(PlainFeedback(message)),
        monotonic=lambda: clock[0],
    )
    observed = datetime.combine(DAYS[-1], datetime.min.time(), tzinfo=SHANGHAI).replace(hour=16)
    result = updater.execute(observed)
    assert result.completed_codes == result.pending_codes == result.skipped_codes == 0
    assert supplier.calls == []
    assert messages[0].startswith("market·准备 | 开始 | ")
    stock_progress = next(message for message in messages if " | 已处理 " in message and " | 股票 " in message)
    assert "处理 无需下载 | 结果 无需下载 | raw 0/0 | qfq 0/0 | 完整配对 0/0" in stock_progress
    assert messages[-1].startswith("market·完成 | 完成 | 已处理 1/1（100.00%）")
    assert "合格 0 | 待重试 0 | 其中复用 0 | 无需下载 1 | 无真实日线 0" in messages[-1]
    assert "最近日停牌 0 | 最近日推定停牌 0 | 最近日未解释缺价 0 | 未处理 0" in messages[-1]


def test_context_failure_reports_bounded_reason_and_preparation_elapsed(tmp_path):
    clock = [100.0]

    class BrokenContextSupplier(Supplier):
        def load_qfq_context(self, as_of, sessions):
            clock[0] += 3
            raise RuntimeError("private supplier payload")

    messages = []
    updater = replace(
        QfqUpdater(tmp_path, BrokenContextSupplier()),
        report=lambda message: messages.append(PlainFeedback(message)),
        monotonic=lambda: clock[0],
    )
    with pytest.raises(RuntimeError, match="private supplier payload"):
        updater.execute(datetime.combine(DAYS[-1], datetime.min.time(), tzinfo=SHANGHAI).replace(hour=16))
    assert messages[-1] == "market·准备失败 | 失败 | RuntimeError"
