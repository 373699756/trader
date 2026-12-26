"""ST qualification keeps processed, durable, and admitted counts distinct."""

from dataclasses import FrozenInstanceError
from io import StringIO

import pytest

from trader.download.application.progress_message import ProgressField, ProgressMessage, ProgressTask
from trader.download.domain.history_sync import (
    HistoryStCheckFailure, HistoryStCheckProgress, HistoryStEligibilitySummary,
)
from trader.download.entrypoints.company_evidence_progress import CompanyEvidenceProgress, ReportStPreparation
from trader.download.entrypoints.sync_progress import SyncProgress


_ST_TASK = ProgressTask("参考", "ST资格", "ST资格")


def _text(message):
    return " | ".join(field.text for field in message.fields)


def _start_st_progress(clock, total):
    messages = []
    shared = SyncProgress(messages.append, lambda: clock[0])
    progress = CompanyEvidenceProgress(report=shared, monotonic=lambda: clock[0], observe=shared.register_observer)
    progress.report_preparation(ProgressMessage(
        (ProgressField(f"总体 {total} 股"), ProgressField("来源 新浪/交易所")), task=_ST_TASK, state="开始",
    ))
    return progress, shared, messages


def test_st_progress_reports_latest_counts_every_thirty_seconds_without_checkpoint_or_heartbeat_duplicates():
    clock = [0.0]
    progress, shared, messages = _start_st_progress(clock, 80)
    ReportStPreparation(progress, HistoryStCheckProgress(0, 0, 80))
    clock[0] = 5
    shared.heartbeat()
    clock[0] = 29.999
    ReportStPreparation(progress, HistoryStCheckProgress(7, 0, 80))
    assert len(messages) == 1
    clock[0] = 30
    ReportStPreparation(progress, HistoryStCheckProgress(8, 0, 80))
    shared.heartbeat()
    clock[0] = 35
    shared.heartbeat()
    clock[0] = 59.999
    ReportStPreparation(progress, HistoryStCheckProgress(64, 0, 80))
    ReportStPreparation(progress, HistoryStCheckProgress(64, 64, 80))
    assert len(messages) == 2
    line = _text(messages[1])
    assert "已核验 8/80股" in line and "已保存 0股" in line
    assert not messages[1].finished
    clock[0] = 60
    shared.heartbeat()
    ReportStPreparation(progress, HistoryStCheckProgress(64, 64, 80))
    assert len(messages) == 3 and messages[2].state == "处理中"
    assert "已核验 64/80股" in _text(messages[2]) and "已保存 64股" in _text(messages[2])
    clock[0] = 90
    shared.heartbeat()
    assert len(messages) == 4 and messages[3].state == "等待"
    assert "距该阶段事实更新" in _text(messages[3]) and "已保存 64股" in _text(messages[3])


def test_st_network_and_parse_failures_are_immediate_even_when_empty_history_is_silent():
    clock = [0.0]
    progress, shared, messages = _start_st_progress(clock, 4)
    ReportStPreparation(progress, HistoryStCheckProgress(0, 0, 4))
    empty = HistoryStCheckFailure("001965", "招商公路", "history_st_name_history_empty", "ValueError", 1, 2, 0.1, 15.0)
    timeout = HistoryStCheckFailure(
        "300101", "示例股票", "history_st_timeout", "HttpTimeout:history_st_source.py:_fetch_code:200",
        2, 2, 29.75, 15.0,
    )
    missing = HistoryStCheckFailure("688055", "龙腾光电", "history_st_name_history_missing",
                                    "ValueError:history_st_source.py:ParseNameHistorySt:41", 1, 2, 0.067, 15.0)
    clock[0] = 29.75
    ReportStPreparation(progress, HistoryStCheckProgress(3, 0, 4, failures=(empty, timeout, missing)))
    assert [message.state for message in messages] == ["开始", "失败", "失败"]
    assert all(message.immediate and message.finished for message in messages[1:])
    first, second = map(_text, messages[1:])
    assert "股票 300101 示例股票" in first and "原因码 history_st_timeout" in first and "来源 新浪" in first
    assert "history_st_source.py:_fetch_code:200" in first and "尝试 2/2" in first
    assert "核验累计 29.750秒" in first and "单次超时上限 15.000秒" in first
    assert "待核unknown，继续下载" in first and "不阻断本轮同步" in first and "下次ST核验重查" in first
    assert "股票 688055 龙腾光电" in second and "原因码 history_st_name_history_missing" in second
    assert "ParseNameHistorySt:41" in second and "尝试 1/2" in second
    clock[0] = 30
    ReportStPreparation(progress, HistoryStCheckProgress(3, 3, 4))
    shared.heartbeat()
    assert len(messages) == 4 and "已保存 3股" in _text(messages[-1])
    ReportStPreparation(progress, HistoryStCheckProgress(4, 4, 4, HistoryStEligibilitySummary(1, 0, 3)))
    assert "待核 3股" in _text(messages[-1]) and "曾用名为空 1股" in _text(messages[-1])


def test_st_failures_emit_one_example_per_reason_and_update_counts_across_checkpoints():
    clock = [0.0]
    progress, shared, messages = _start_st_progress(clock, 5)

    def failure(code, reason="history_st_connection_failed"):
        return HistoryStCheckFailure(code, "示例", reason, "HttpConnectionError", 2, 2, 1.0, 15.0)

    ReportStPreparation(progress, HistoryStCheckProgress(2, 0, 5, failures=(failure("600001"), failure("600002"))))
    ReportStPreparation(progress, HistoryStCheckProgress(2, 2, 5))
    ReportStPreparation(progress, HistoryStCheckProgress(
        4, 2, 5, failures=(failure("600003"), failure("600004", "http_429")), request_limit=4,
    ))
    assert len(messages) == 3 and "同类仅显示首例" in _text(messages[1])
    assert [message.stock_failure_code for message in messages[1:]] == ["600001", "600004"]
    clock[0] = 30
    shared.heartbeat()
    assert "并发上限 4" in _text(messages[-1]) and "连接失败 3股" in _text(messages[-1])
    ReportStPreparation(progress, HistoryStCheckProgress(
        5, 5, 5, HistoryStEligibilitySummary(0, 0, 5), failures=(failure("600005"),),
    ))
    assert len(messages) == 5 and "核验异常 5股（连接失败 4股，请求过于频繁 1股）" in _text(messages[-1])
    ReportStPreparation(progress, HistoryStCheckProgress(1, 0, 1, failures=(failure("600006"),)))
    assert messages[-1].stock_failure_code == "600006"


def test_st_summary_distinguishes_cached_blanks_from_diagnostic_io_failures():
    progress, _, messages = _start_st_progress([0], 1)
    summary = HistoryStEligibilitySummary(0, 0, 1)
    ReportStPreparation(progress, HistoryStCheckProgress(1, 1, 1, summary, cache_only=True, reused_empty_histories=1))
    assert "复用当日空历史 1股" in _text(messages[-1]) and "空历史次日重查" in _text(messages[-1])
    assert "核验异常" not in _text(messages[-1]) and "曾用名为空" not in _text(messages[-1])
    ReportStPreparation(progress, HistoryStCheckProgress(
        1, 1, 1, summary, check_report_unreadable=True, check_report_unsaved=True,
    ))
    line = _text(messages[-1])
    assert "未复用空历史" in line and "本轮ST检查记录未保存" in line and "待核下次重查" in line


def test_empty_histories_accumulate_across_batches_and_preserve_the_original_events():
    clock = [0.0]
    progress, shared, messages = _start_st_progress(clock, 4)
    failures = tuple(
        HistoryStCheckFailure(code, name, "history_st_name_history_empty", "ValueError", 1, 2, 0.1, 15.0)
        for code, name in (("001965", "招商公路"), ("688055", "龙腾光电"), ("300101", "示例股票"))
    )
    observation = HistoryStCheckProgress(2, 0, 4, failures=failures[:2])
    events = []
    ReportStPreparation(events.append, observation)
    assert events[0].st_check is observation and observation.failures == failures[:2]
    progress(events[0])
    ReportStPreparation(progress, HistoryStCheckProgress(3, 0, 4, failures=failures[2:]))
    ReportStPreparation(progress, HistoryStCheckProgress(4, 4, 4))
    assert len(messages) == 1
    ReportStPreparation(progress, HistoryStCheckProgress(4, 4, 4, HistoryStEligibilitySummary(0, 1, 3)))
    progress.report_preparation(ProgressMessage(
        (ProgressField("完成核验 4 股"), ProgressField("来源 新浪/交易所")), task=_ST_TASK, state="完成", finished=True,
    ))
    clock[0] = 60
    shared.heartbeat()
    assert [message.state for message in messages] == ["开始", "完成"]
    line = _text(messages[-1])
    assert "曾用名为空 3股" in line and "待核 3股" in line and "空历史次日重查" in line
    assert "ValueError" not in line and all(failure.name not in line for failure in failures)


@pytest.mark.parametrize("with_empty_history", [False, True])
def test_st_summary_with_unknowns_reports_continued_download_without_faking_verified_status(with_empty_history):
    stream = StringIO()
    progress = CompanyEvidenceProgress(stream, monotonic=lambda: 0)
    failures = (HistoryStCheckFailure("001965", "招商公路", "history_st_name_history_empty", "ValueError", 1, 2, 0.1, 15.0),) if with_empty_history else ()
    ReportStPreparation(progress, HistoryStCheckProgress(5224, 5224, 5224, HistoryStEligibilitySummary(4402, 820, 2), failures=failures))
    line = stream.getvalue()
    assert len(line.splitlines()) == 1
    assert ("曾用名为空 1股" in line) is with_empty_history
    assert "招商公路" not in line and "参考·ST资格" in line and "来源 新浪" in line
    assert "总计 5224股" in line and "排除 820股" in line
    assert "放行 4404股（非ST 4402股，待核 2股）" in line and "下次重查" in line


def test_cached_st_feedback_names_the_original_source_and_typed_observation():
    events = []
    observation = HistoryStCheckProgress(2, 2, 2, HistoryStEligibilitySummary(1, 1, 0), cache_only=True)
    ReportStPreparation(events.append, observation)
    assert len(events) == 1 and events[0].st_check is observation and events[0].failure == ""
    clock = [0.0]
    progress, shared, messages = _start_st_progress(clock, 2)
    clock[0] = 31
    shared.heartbeat()
    progress(events[0])
    shared.heartbeat()
    assert [message.state for message in messages] == ["开始", "完成"]
    line = _text(messages[-1])
    assert "来源 本地缓存（原来源 新浪）" in line and "待核 0股" in line
    assert "下次重查" not in line and "曾用名为空" not in line and messages[-1].finished
    with pytest.raises(FrozenInstanceError):
        observation.persisted = 0


@pytest.mark.parametrize("processed,persisted,total,summary", [
    (1, 2, 2, None), (3, 1, 2, None), (2, 1, 2, HistoryStEligibilitySummary(1, 0, 1)),
])
def test_st_observation_rejects_unconfirmed_durability_or_premature_final_counts(processed, persisted, total, summary):
    with pytest.raises(ValueError, match="history_st_check_progress_invalid"):
        HistoryStCheckProgress(processed, persisted, total, summary)
