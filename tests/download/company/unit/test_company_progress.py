"""Risk download terminal and JSON distinguish stage work from published stocks."""

from dataclasses import replace
from datetime import datetime, timedelta
from io import StringIO
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from tests.helpers.download.company_round import CompanySyncFamilyFixture, CompanySyncRoundFixture
from trader import bootstrap
from trader.download.application.company_round_progress import (
    CompanyEventFieldCoverage,
    CompanyFieldOutcomeCounts,
    CompanyFormalCoverage,
    CompanyRequestProgress,
)
from trader.download.application.prepare_reference import ReferenceCalendarProgress
from trader.download.application.progress_message import ProgressField, ProgressMessage, ProgressTask
from trader.download.application.sync_data import SyncResult, SyncTaskResult
from trader.download.domain.company_evidence import DisclosurePartition, DisclosureQuery, StructuredCompanyQuery
from trader.download.domain.company_source_records import CompanyFinancialBatchCoverage, CompanyFinancialMarketPrefix
from trader.download.domain.company_sync import (
    CompanyDisclosureDownloadProgress,
    CompanyDownloadIssue,
    CompanyDownloadOperation,
    CompanySourceCancelled,
    CompanyStructuredDownloadProgress,
    CompanySyncFamily,
    CompanySyncFamilyResult,
    CompanySyncStepResult,
)
from trader.download.domain.history_sync import HistoryStCheckProgress, HistoryStEligibilitySummary
from trader.download.entrypoints.company_evidence_progress import CompanyRoundProgress
from trader.download.entrypoints.reference_preparation_progress import ReferencePreparationProgress
from trader.download.entrypoints.sync_progress import SyncProgress
from trader.download.infra.company_raw_files import CompanyRawFiles
from trader.download.infra.terminal_progress import TerminalDownloadProgress
from trader.entrypoints.cli import Main
from trader.infra.http_contracts import HttpAttempt

_ROUND_AT = datetime(2026, 11, 21, 11, tzinfo=ZoneInfo("Asia/Shanghai"))


def test_capacity_progress_shows_quota_growth_and_disk_limit_only_at_boundaries(tmp_path, monkeypatch):
    import shutil

    mib = 1024**2
    raw = CompanyRawFiles(
        tmp_path, capacity=11 * mib, analysis_reserve=mib, free_reserve=mib, maximum_document_bytes=mib,
    )
    original = tmp_path / "failed" / "retained.pdf"
    original.parent.mkdir()
    original.write_bytes(b"x" * (9 * mib))
    disk = shutil.disk_usage(tmp_path)._replace(free=3 * mib)
    monkeypatch.setattr(shutil, "disk_usage", lambda _: disk)
    messages = []
    progress = CompanyRoundProgress(SyncProgress(messages.append, lambda: 0), lambda: 0)
    progress.configure_snapshots(
        stopped=lambda: False,
        read_fields=lambda _: None,
        read_financial=lambda _: None,
        read_ratio=lambda *_: None,
        read_pending=lambda _: 0,
        read_capacity=raw.read_capacity,
    )
    result = CompanySyncRoundFixture(_ROUND_AT)
    progress.start(1)
    progress.begin_scope(result.scope)
    (original.parent / "note").write_bytes(b"x" * (mib // 2))
    disk = disk._replace(free=2 * mib)
    progress.finish(result)
    start, finish = (
        " ".join(field.text for field in message.fields)
        for message in messages if any("容量核对" in field.text for field in message.fields)
    )
    assert "下载额度 1.0 MiB" in start and "原件下载额度偏低" in start and "磁盘余量偏低" not in start
    assert "本次占用变化 +0.50 MiB" in finish and "磁盘余量偏低" in finish
    assert "下载额度 0.5 MiB" in finish and "扣除磁盘预留后可用 1.0 MiB" in finish


def test_capacity_scan_timeout_keeps_the_round_and_reports_unknown_usage():
    clock = [0.0]
    messages = []
    progress = CompanyRoundProgress(SyncProgress(messages.append, lambda: clock[0]), lambda: clock[0])

    def slow_read(check):
        clock[0] += 5
        check()
        raise AssertionError("the capacity scan exceeded its deadline")

    progress.configure_snapshots(
        stopped=lambda: False,
        read_fields=lambda _: None,
        read_financial=lambda _: None,
        read_ratio=lambda *_: None,
        read_pending=lambda _: 0,
        read_capacity=slow_read,
    )
    result = CompanySyncRoundFixture(_ROUND_AT)
    progress.start(1)
    progress.begin_scope(result.scope)
    progress.finish(result)
    fields = [field.text for message in messages for field in message.fields]
    assert fields.count("原件容量未核对") == 2
    assert not any("原件占用" in text or "本次占用变化" in text for text in fields)


def test_company_round_handoff_isolates_scope_but_counts_requests_across_the_command():
    messages = []
    clock = [0.0]
    shared = SyncProgress(messages.append, lambda: clock[0])
    progress = CompanyRoundProgress(shared, lambda: clock[0])
    first = CompanySyncRoundFixture(_ROUND_AT, ("600001", "600002")).scope
    second = CompanySyncRoundFixture(_ROUND_AT + timedelta(days=1), families=(), budget_exhausted=True)
    coverage = CompanyFormalCoverage(
        stocks=2, financial_complete=0, latest_profit_values=0, pledge_with_value=0, pledge_without_event=0,
        unlock_with_event=0, unlock_without_event=0, announcement_complete=0, announcement_partial=0,
        verified_risk_stocks=0, other_field_counts=(), reduction_field_counts=(),
        financial_fields=(("basic_eps", 0), ("book_value_per_share", 0), ("revenue_growth_pct", 0),
            ("net_profit_growth_pct", 0), ("core_profit_growth_pct", 0), ("roe_pct", 0),
            ("parent_net_profit", 0), ("core_net_profit", 0)),
    )
    formal = CompanyFieldOutcomeCounts("e" * 64, 0, 0, 0, 0, 0, 0, coverage)
    batch = CompanyFinancialBatchCoverage(2, 3, 3, 6, 6, 2, 2, 2, (), 2, 0, 0, 0)
    pledge = CompanyStructuredDownloadProgress(CompanySyncFamily.PLEDGE, 5, 5, 10, 10)
    progress.configure_snapshots(
        stopped=lambda: False,
        read_fields=lambda scope: formal if scope == first else None,
        read_financial=lambda scope: batch if scope == first else None,
        read_ratio=lambda key, kind: pledge if key == first.identity and kind == "pledge" else None,
        read_pending=lambda scope: 12 if scope == first else 0,
        read_capacity=lambda _: None,
    )
    progress.start(1)
    progress.observe_requests(CompanyRequestProgress("c" * 64, 50, 10, 0))
    progress.begin_scope(first)
    progress.observe_requests(CompanyRequestProgress("c" * 64, 50, 13, 0))
    assert any("22/22" in field.text for message in messages for field in message.fields)
    messages.clear()
    progress.observe_requests(CompanyRequestProgress(second.round_id, 10, 0, 0))
    clock[0] += 6
    shared.heartbeat()
    assert messages == []
    progress.begin_scope(second.scope)
    progress.observe_requests(CompanyRequestProgress(second.round_id, 10, 2, 1))
    progress.observe_requests(CompanyRequestProgress(second.round_id, 10, 2, 0))
    clock[0] += 6
    shared.heartbeat()
    assert any(field.text == "本轮开始时已登记待分析0篇" for field in messages[-1].fields)
    assert all("待分析12篇" not in field.text for field in messages[-1].fields)
    progress.finish(second)
    text = " ".join(field.text for message in messages for field in message.fields)
    assert "本次新增5次" in text and "轮次累计2/10次" in text and "未确认0次" in text
    assert "东财质押 总页数待确认" in text and "东财财务 总页数待确认" in text
    assert "财报字段统计未核对" in text and "已登记待分析0篇" in text
    assert text.count("正式字段缺失比例未核对") == 2
    assert "固定总体2股" not in text and "5/5" not in text and "22/22" not in text
    assert not any(message.rows for message in messages if message.task.key in {"coverage", "sources"})


@pytest.mark.parametrize(("error", "category"), (
    ("company_publication_identity_mismatch", "company_publication_identity_mismatch"),
    ("company_field_rules_unreproved", "company_field_rules_unreproved"),
    ("private endpoint: /fake/documents", "ValueError"),
    ("company_private_payload", "ValueError"),
    (InterruptedError("interrupted"), None),
    (CompanySourceCancelled("interrupted"), None),
))
def test_company_snapshot_reports_safe_failure_codes_and_propagates_interruptions(caplog, error, category):
    messages = []
    progress = CompanyRoundProgress(SyncProgress(messages.append, lambda: 0), lambda: 0)
    result = CompanySyncRoundFixture(_ROUND_AT)

    def read_fields(_scope):
        if isinstance(error, OSError):
            raise error
        raise ValueError(error)

    progress.configure_snapshots(
        stopped=lambda: False, read_fields=read_fields, read_financial=lambda _: None,
        read_ratio=lambda *_: None, read_pending=lambda _: 0, read_capacity=lambda _: None,
    )
    progress.observe_requests(CompanyRequestProgress(result.round_id, None, 0, 0))
    if isinstance(error, OSError):
        with pytest.raises(type(error), match="interrupted"):
            progress.begin_scope(result.scope)
        return
    progress.begin_scope(result.scope)
    assert f"category={category}" in caplog.text and result.round_id[:12] in caplog.text
    assert "本轮开始" in caplog.text and "正式库" in caplog.text
    text = " ".join(field.text for message in messages for field in message.fields)
    assert "正式字段缺失比例未核对" in text
    assert "private" not in caplog.text + text


def test_company_round_start_has_heartbeat_and_finishes_with_owner():
    messages = []
    clock = [0.0]
    progress = SyncProgress(messages.append, lambda: clock[0])
    company_progress = CompanyRoundProgress(progress, lambda: clock[0])

    def operation():
        company_progress.start(4403)
        clock[0] = 10
        progress.heartbeat()

    progress.run("company", operation)
    assert len(messages) == 2 and messages[0].state == "开始" and messages[1].state == "等待"
    assert any("4403" in field.text for field in messages[0].fields)
    clock[0] = 100
    progress.heartbeat()
    assert len(messages) == 2


@pytest.mark.parametrize(("reason", "cancelled", "explanation"), (
    ("deadline", False, "达到公司轮次时限"),
    ("step_limit", False, "达到本次调度总步数上限"),
    ("request_limit", False, "固定轮次的来源请求额度已用完"),
    ("source_window", False, "来源派发窗口已结束"),
    (None, True, "收到取消请求"),
    (None, False, "本轮暂停原因未核对"),
))
def test_company_round_finish_explains_actual_stop_and_separate_limits(reason, cancelled, explanation):
    messages = []
    clock = [100.0]
    progress = CompanyRoundProgress(SyncProgress(messages.append, lambda: clock[0]), lambda: clock[0])
    progress.start(1)
    step_limit = 1 if reason == "step_limit" else 1024
    request_used = 512 if reason == "request_limit" else 359
    result = CompanySyncRoundFixture(_ROUND_AT, families=None if reason == "request_limit" else (),
                                     cancelled=cancelled, budget_exhausted=not cancelled)
    if reason is not None:
        progress.observe_requests(CompanyRequestProgress(result.round_id, 512, request_used, 1))
        progress.advance(CompanySyncFamilyFixture(CompanySyncFamily.FINANCIAL))
    else:
        result = replace(result, round_id="")
    elapsed = 1800.0 if reason == "deadline" else 37.25
    clock[0] += elapsed
    progress.finish(replace(result, pause_reason=reason), time_limit_seconds=1800.0, step_limit=step_limit)

    stopped = next(message for message in messages if message.task.key == "prepare" and message.finished)
    summary = " | ".join(field.text for field in stopped.fields)
    assert stopped.state == ("取消" if cancelled else "暂停")
    assert explanation in summary
    assert f"本次公司作业用时{elapsed:.2f}秒，单次时限1800秒" in summary
    assert f"本次确认调度{int(reason is not None)}/{step_limit}步" in summary
    if reason is None:
        assert "本轮断点未核对" in summary and "固定轮次请求额度未核对" in summary
    else:
        occupancy = "已占用" if reason == "request_limit" else "最近确认占用"
        assert "已有断点保留" in summary and f"固定轮次请求额度{occupancy}{request_used}/512次" in summary


def test_company_round_unconfirmed_counts_are_not_none_or_zero():
    messages = []
    progress = SyncProgress(messages.append, lambda: 0.0)
    company_progress = CompanyRoundProgress(progress, lambda: 0.0)
    family = CompanySyncFamilyResult(CompanySyncFamily.FIELDS, 1, None, None,
        CompanySyncStepResult(True, False, None, 0, (), ()), unknown_attempts=None)
    company_progress.finish(CompanySyncRoundFixture(_ROUND_AT, families=(family,)))
    text = " | ".join(field.text for field in messages[0].fields)
    assert "累计核验未核对股次" in text and "预算已占用未核对，未知未核对" in text and "None" not in text
    assert "统计未核对" in text


@pytest.mark.parametrize("paused", (False, True))
def test_company_progress_projects_formal_and_event_gaps_during_same_round(paused):
    messages = []
    clock = [0.0]
    progress = CompanyRoundProgress(SyncProgress(messages.append, lambda: clock[0]), lambda: clock[0])
    coverage = CompanyFormalCoverage(
        stocks=4, financial_complete=0, latest_profit_values=1,
        pledge_with_value=0, pledge_without_event=1, unlock_with_event=0, unlock_without_event=1,
        announcement_complete=0, announcement_partial=1, verified_risk_stocks=0,
        financial_fields=(("basic_eps", 2), ("book_value_per_share", 0), ("revenue_growth_pct", 0),
            ("net_profit_growth_pct", 0), ("core_profit_growth_pct", 0), ("roe_pct", 0),
            ("parent_net_profit", 1), ("core_net_profit", 1)),
        other_field_counts=(
            ("actual_pct", CompanyEventFieldCoverage(2, 0, 0, 0, 1)),
            ("repurchase_purpose", CompanyEventFieldCoverage(0, 1, 1, 1, 2, missing_values=2)),
        ),
        reduction_field_counts=(),
        financial_scoring_stocks=2,
        unlock_partial_with_event=1,
    )
    counts = CompanyFieldOutcomeCounts("b" * 64, 2, 1, 1, 1, 3, 0, coverage)
    progress.start(4)
    progress.report_coverage("本轮开始", counts)
    clock[0] = 30.0
    counts = replace(counts, publication_hash="c" * 64, coverage=replace(coverage, financial_fields=(
        ("basic_eps", 3), *coverage.financial_fields[1:],
    )))
    progress.report_coverage("同步中", counts)
    result = replace(CompanySyncRoundFixture(_ROUND_AT, families=()), publication_hash=counts.publication_hash)
    clock[0] = 60.0
    if paused:
        result = replace(result, budget_exhausted=True, publication_hash="")
    progress.finish(result, fields=None if paused else counts)

    reports = tuple(message for message in messages if message.task.key == "coverage")
    assert len(reports) == 3 and reports[-1].finished
    expected_phases = ("本轮开始", "同步中", "本轮收尾")
    for index, (message, phase) in enumerate(zip(reports, expected_phases, strict=True)):
        header = " | ".join(field.text for field in message.fields)
        assert phase in header and "来源 本地正式公司库" in header
        assert "完整财务与风险覆盖缺口" + ("38/44（86.36%）" if index == 0 else "37/44（84.09%）") in header
        assert "D25已发布评分观测2/4（50.00%）股" in header
        assert ("以下为00:00:30前已核对的正式快照" in header) is (paused and phase == "本轮收尾")
        rows = {row.label.removeprefix("正式库·"): " | ".join(field.text for field in row.fields) for row in message.rows}
        assert ("正式缺2/4（50.00%）" if index == 0 else "正式缺1/4（25.00%）") in rows["EPS"]
        assert "已发布来源观测2/4（50.00%）股" in rows["D25财务评分输入"]
        assert "已核无事件不适用，未知4股，正式记录失败0股" in rows["正式财报八项"]
        assert "已核无事件1股，未知3股" in rows["同日质押"]
        assert "已核无事件1股，未知3股" in rows["解禁整窗"]
        assert "已核无事件0股，未知4股" in rows["年度风险整窗"]
        assert "已核无质押1股" in rows["质押比例"] and "部分覆盖1/4（25.00%）" in rows["公告风险覆盖"]
        assert "完整覆盖1/4（25.00%）" in rows["未来解禁"] and "部分覆盖已核有解禁1股" in rows["未来解禁"]
        assert "无适用项" in rows["减持事件字段"]
        assert "缺值2/5（40.00%）" in rows["其他公告字段"] and "待补证2/5（40.00%）" in rows["其他公告字段"]
        assert "已证未披露1项，不适用3项" in rows["其他公告字段"]
        assert "缺值2/3（66.67%）" in rows["回购用途"] and "已核有值2项" in rows["回购或增持实际比例"]


@pytest.mark.parametrize("closed", (False, True))
def test_company_round_financial_observations_do_not_close_qualification_gaps(closed):
    messages = []
    progress = CompanyRoundProgress(SyncProgress(messages.append, lambda: 0.0), lambda: 0.0)
    progress.set_financial_batch(CompanyFinancialBatchCoverage(
        population=4403,
        accepted_pages=89 if closed else 88,
        expected_pages=89,
        accepted_raw_rows=44_498 if closed else 43_998,
        expected_raw_rows=44_498,
        latest_observed_stocks=4403,
        latest_complete_stocks=4367,
        latest_profit_pair_stocks=4403,
        missing_fields=(("basic_eps", 7), ("revenue_growth_pct", 1), ("core_profit_growth_pct", 18), ("roe_pct", 11)),
        supplier_updates_same_day=4384,
        supplier_updates_later=15,
        supplier_updates_earlier=1,
        supplier_updates_missing=3,
    ))
    family = CompanySyncFamilyFixture(CompanySyncFamily.FINANCIAL, gaps=("latest_financial_population_unverified",))
    progress.finish(CompanySyncRoundFixture(_ROUND_AT, families=(family,)))

    source, status = messages
    text = " | ".join(field.text for field in source.fields)
    assert status.state == "待补证"
    assert ("页账本已闭合，财务批量页89/89，原始行44498/44498" if closed
            else "页账本待闭合，财务批量页88/89，原始行43998/44498") in text
    assert "财务源观察4403/4403股，最新报表八项有值4367股，归母与扣非同时有值4403股" in text
    assert "EPS缺7股、营收同比缺1股、扣非同比缺18股、ROE缺11股" in text
    assert "已观察财报原始缺值37/35224（0.11%）" in text and "观测报告有缺项36/4403（0.82%）" in text
    assert any("各股最新财报的全量覆盖待核" in field.text for field in status.fields)
    assert any(row.label == "来源库·EPS" and "有值4396/4403（99.84%）" in row.fields[-1].text for row in source.rows)
    dates = next(row for row in source.rows if row.label == "来源库·东财供应商日期")
    metadata = " | ".join(field.text for field in dates.fields)
    assert ("已入库各股最新报告4403股" if closed else "已入库页暂计各股最新报告4403股") in metadata
    assert "更新日与披露日同日4384/4403（99.57%）" in metadata
    assert "晚于15/4403（0.34%），早于1/4403（0.02%），更新日缺失3/4403（0.07%）" in metadata
    assert "供应商日期元数据，发行人首次披露时间及修订链仍待核" in metadata


@pytest.mark.parametrize("closed", (False, True))
def test_latest_financial_progress_separates_market_tail_from_required_pages(closed):
    messages = []
    progress = CompanyRoundProgress(SyncProgress(messages.append, lambda: 0.0), lambda: 0.0)
    batch = CompanyFinancialBatchCoverage(
        4401, 15 if closed else 14, 15 if closed else None,
        7007 if closed else 7000, 7007 if closed else None, 4401 if closed else 4400,
        4365, 4400, (), 4382, 18, 0, 0,
        market_prefix=CompanyFinancialMarketPrefix(14, 89, 7000, 44500, 1),
    )
    progress.set_financial_batch(batch)
    progress.finish(CompanySyncRoundFixture(_ROUND_AT, families=()))
    text = " | ".join(field.text for message in messages for field in message.fields)
    assert "全市场实读14/89页，实读7000/44500行，定向补查1股" in text
    assert ("页账本已闭合，财务批量页15/15" if closed else "页账本待闭合，财务批量页14/未核对") in text


@pytest.mark.parametrize("terminal", (False, True))
def test_company_failure_is_visible_with_exact_gaps_before_progress_throttle(terminal):
    messages = []
    clock = [0.0]
    progress = SyncProgress(messages.append, lambda: clock[0])
    company_progress = CompanyRoundProgress(progress, lambda: clock[0])
    gaps = ("supplier_input_rejected", "latest_financial_population_unverified")
    company_progress.advance(CompanySyncFamilyFixture(CompanySyncFamily.FINANCIAL, complete=False, gaps=gaps))
    clock[0] = 0.1
    failure = "company_round_page_number_mismatch"
    result = CompanySyncFamilyFixture(
        CompanySyncFamily.FINANCIAL, complete=False,
        failure=failure, gaps=gaps,
    )
    if terminal:
        company_progress.finish(CompanySyncRoundFixture(_ROUND_AT, families=(result,)))
    else:
        company_progress.advance(result)
    assert len(messages) == 2 and messages[-1].state == "失败"
    text = " | ".join(field.text for field in messages[-1].fields)
    assert f"错误 {failure}" in text
    assert "缺口原因 supplier_input_rejected,latest_financial_population_unverified" in text
    assert "来源返回内容未通过校验" in text
    assert "本族请求预算已占用0" in text


def test_local_field_fault_reports_bounded_reason_without_a_source_operation():
    messages = []
    progress = CompanyRoundProgress(SyncProgress(messages.append, lambda: 0), lambda: 0)
    progress.start(3)
    with pytest.raises(ValueError, match="company_prepared_link_outside_scope"), progress.activity(CompanySyncFamily.FIELDS):
        raise ValueError("company_prepared_link_outside_scope")
    assert messages[-1].state == "失败"
    assert any("company_prepared_link_outside_scope" in field.text for field in messages[-1].fields)
    reason = "company_prepared_rules_changed"
    progress.advance(CompanySyncFamilyFixture(
        CompanySyncFamily.FIELDS, complete=False, can_continue=True, gaps=(reason,), failure=reason,
    ))
    assert any("本步未写入" in field.text for field in messages[-1].fields)


def test_company_interim_reasons_are_tracked_by_family_and_restored_at_finish():
    messages = []
    clock = [0.0]
    progress = CompanyRoundProgress(SyncProgress(messages.append, lambda: clock[0]), lambda: clock[0])
    gaps = ("population_members_became_ineligible", "new_population_members_wait_for_refresh")
    financial = CompanySyncFamilyFixture(CompanySyncFamily.FINANCIAL, complete=False, can_continue=True,
        gaps=gaps, accepted_inputs=12, source_calls=3)
    pledge = replace(financial, family=CompanySyncFamily.PLEDGE)

    def display(family: CompanySyncFamilyResult, *, elapsed: float = 5.0) -> tuple[str, ...]:
        clock[0] += elapsed
        before = len(messages)
        progress.advance(family)
        assert len(messages) == before + 1
        return tuple(field.text for field in messages[-1].fields)

    for first in (display(financial), display(pledge, elapsed=0.1)):
        assert any("缺口2项" in text for text in first)
        assert any(text.startswith("缺口原因 ") and all(gap in text for gap in gaps) for text in first)
        assert any(text.startswith("说明 ") for text in first)

    reordered = replace(financial, steps=2, accepted_inputs=36, source_calls=4,
        result=replace(financial.result, gaps=tuple(reversed(gaps))))
    repeated = display(reordered)
    assert "最近确认调度步" in repeated
    assert any("累计接纳输入36项" in text and "预算已占用4，未知0" in text for text in repeated)
    assert not any("缺口" in text or text.startswith("说明 ") for text in repeated)

    latest_gaps = (gaps[0], "latest_financial_population_unverified")
    latest = replace(reordered, result=replace(reordered.result, gaps=latest_gaps))
    changed = display(latest, elapsed=0.1)
    assert any(text.startswith("缺口原因 ") and all(gap in text for gap in latest_gaps) for text in changed)
    assert any(text.startswith("说明 ") and "各股最新财报的全量覆盖待核" in text for text in changed)

    resolved = replace(pledge, result=replace(pledge.result, gaps=()))
    cleared = display(resolved, elapsed=0.1)
    assert any("缺口0项" in text for text in cleared)
    assert not any(text.startswith("缺口原因 ") for text in cleared)
    assert not any("缺口" in text or text.startswith("说明 ") for text in display(latest))

    progress.finish(CompanySyncRoundFixture(_ROUND_AT, families=(latest, resolved)))
    final, _pledge_final = messages[-2:]
    assert final.finished and final.task.key == "financial"
    terminal = tuple(field.text for field in final.fields)
    assert any(text.startswith("缺口原因 ") and all(gap in text for gap in latest_gaps) and gaps[1] not in text
        for text in terminal)
    assert any(text.startswith("说明 ") and "各股最新财报的全量覆盖待核" in text for text in terminal)


@pytest.mark.parametrize("failure", (None, "source_attempt_unconfirmed"))
def test_company_step_heartbeat_repeats_only_progress_and_stops_with_owner(failure):
    messages = []
    clock = [0.0]
    progress = SyncProgress(messages.append, lambda: clock[0])
    company_progress = CompanyRoundProgress(progress, lambda: clock[0])
    company_progress.start(4403)
    family = CompanySyncFamilyResult(CompanySyncFamily.FINANCIAL, 2, 293, 3,
        CompanySyncStepResult(False, failure is None, accepted_inputs=293,
            gaps=("latest_financial_population_unverified",), failure=failure), unknown_attempts=1)
    clock[0] = 2
    company_progress.advance(family)
    assert any("最近确认调度步" == field.text for field in messages[-1].fields)
    assert any("累计接纳输入293项" in field.text and "占用3，未知1" in field.text for field in messages[-1].fields)
    assert any(field.text.startswith("缺口原因 ") for field in messages[-1].fields)
    if failure is not None:
        assert messages[-1].state == "阻塞"
        assert any(field.text == f"错误 {failure}" for field in messages[-1].fields)
    with company_progress.activity(CompanySyncFamily.PLEDGE):
        clock[0] = 6
        progress.heartbeat()
        assert len(messages) == 2
        clock[0] = 8
        progress.heartbeat()
        assert messages[-1].state == "处理中"
        assert any("当前执行 东财质押 已用 00:00:06" in field.text for field in messages[-1].fields)
    clock[0] = 14
    progress.heartbeat()
    assert len(messages) == 4 and messages[-1].state == "等待"
    for heartbeat in messages[-2:]:
        assert any("累计接纳输入293项" in field.text and "占用3，未知1" in field.text for field in heartbeat.fields)
        assert not any("缺口" in field.text or field.text.startswith(("说明 ", "错误 ")) for field in heartbeat.fields)
        assert failure is None or all(failure not in field.text for field in heartbeat.fields)
    count = len(messages)
    progress.finish_owner("company")
    clock[0] = 40
    progress.heartbeat()
    assert len(messages) == count


@pytest.mark.parametrize(("limit", "starting", "expected"), ((20, 4, "5/20次"), (None, 512, "513次（不限次数）")))
def test_company_heartbeat_shows_live_page_and_keeps_source_counts_separate_from_the_ledger(limit, starting, expected):
    messages = []
    clock = [0.0]
    progress = SyncProgress(messages.append, lambda: clock[0])
    report = CompanyRoundProgress(progress, lambda: clock[0])
    report.start(4)
    round_id = "a" * 64
    report.observe_requests(CompanyRequestProgress(round_id, limit, starting, 0))
    family = CompanySyncFamily.FINANCIAL
    report.download(CompanyStructuredDownloadProgress(family, 2, 4, 1_000, 2_000), (round_id, family, 2))
    partition = DisclosurePartition("sse", _ROUND_AT.date(), _ROUND_AT.date())
    report.download(CompanyDisclosureDownloadProgress(partition, "accepted", 30, 100), None)
    report.download(CompanyDisclosureDownloadProgress(partition, "recovered", 30, 100), None)
    report.download(CompanyDisclosureDownloadProgress(partition, "reconciled", 100, 100), None)
    with report.activity(family):
        clock[0] = 1
        day = _ROUND_AT.date()
        report.download(CompanyDownloadOperation(family, "structured_page", StructuredCompanyQuery("financial", day, day, page=3)),
            (round_id, family, 3))
        report.observe_requests(CompanyRequestProgress(round_id, limit, starting + 1, 1))
        clock[0] = 6
        progress.heartbeat()
    heartbeat = " | ".join(field.text for field in messages[-1].fields)
    assert "第3页 已用 00:00:05" in heartbeat and "东财财务 2/4（50.00%）页" in heartbeat
    assert "距最近入库 00:00:06" in heartbeat and "本次新增1次" in heartbeat
    assert f"轮次累计{expected}" in heartbeat and "未确认1次" in heartbeat
    assert "本次目录新入库1页，平均10.00页/分" in heartbeat
    assert "剩余" not in heartbeat and "预计" not in heartbeat


def test_directory_timeout_is_resolved_only_by_the_same_page_receipt():
    messages = []
    progress = CompanyRoundProgress(SyncProgress(messages.append, lambda: 0), lambda: 0)
    family = CompanySyncFamily.ANNOUNCEMENTS
    step = ("a" * 64, family, 22)
    day = _ROUND_AT.date()
    page = DisclosurePartition("szse", day, day, page=2, received_rows=30, expected_rows=100, query=DisclosureQuery("szcy"))
    operation = CompanyDownloadOperation(family, "announcement_page", page)
    progress.download(operation, step)
    timeout = HttpAttempt("www.cninfo.com.cn", "POST", 8.071, 0, None, "timeout")
    for number in range(1, 4):
        progress.observe_request_failure(step, number, timeout)
    assert len(messages) == 3
    retry_at = _ROUND_AT + timedelta(minutes=15)
    progress.download(CompanyDownloadIssue(operation, "timeout", False, "defer", retry_at), step)

    def latest():
        return " | ".join(field.text for field in messages[-1].fields)

    assert "本页目录请求超时" in latest() and "继续处理其他可用资料" in latest()
    assert retry_at.isoformat() in latest()
    other = replace(page, query=DisclosureQuery("szmb"))
    other_step = (step[0], family, 23)
    progress.download(replace(operation, target=other), other_step)
    progress.download(CompanyDisclosureDownloadProgress(other, "accepted", 60, 100), other_step)
    progress.advance(CompanySyncFamilyFixture(
        family, complete=False, can_continue=True, failure="timeout", gaps=("announcement_directory_retry",),
    ))
    assert messages[-1].state == "处理中" and "超时页待补取" in latest() and "szmb" not in latest()
    assert not any("超时后已恢复" in field.text for message in messages for field in message.fields)
    retry_step = (step[0], family, 24)
    progress.download(operation, retry_step)
    progress.download(CompanyDisclosureDownloadProgress(page, "accepted", 60, 100), retry_step)
    assert "第24步" in latest() and "本页超时后已恢复" in latest() and "szcy" in latest() and "已入库" in latest()


def test_company_directory_estimate_requires_contiguous_receipts_for_one_partition():
    messages = []
    clock = [0.0]
    progress = SyncProgress(messages.append, lambda: clock[0])
    report = CompanyRoundProgress(progress, lambda: clock[0])
    report.start(4)
    day = _ROUND_AT.date()
    first = DisclosurePartition("sse", day, day, page=3, expected_rows=210, received_rows=60)

    def observe(partition, state, received):
        report.download(CompanyDisclosureDownloadProgress(partition, state, received, 210), None)
        clock[0] += 5.0
        progress.heartbeat()
        return " | ".join(field.text for field in messages[-1].fields)

    started = observe(first, "accepted", 90)
    assert "剩余120条" in started and "预计" not in started
    next_page = replace(first, page=4, received_rows=90)
    ongoing = observe(next_page, "accepted", 120)
    assert "最近目录分区 巨潮·上交所" in ongoing and "剩余90条，按本段进度预计还需00:00:30" in ongoing
    switched = replace(first, market="szse", page=5, received_rows=120)
    assert "预计" not in observe(switched, "accepted", 150)
    recovered = observe(replace(switched, page=6, received_rows=150), "recovered", None)
    assert "剩余" not in recovered and "预计" not in recovered


def test_company_heartbeat_uses_starting_backlog_and_only_measured_field_time():
    messages = []
    reads = []
    clock = [0.0]
    progress = SyncProgress(messages.append, lambda: clock[0])
    report = CompanyRoundProgress(progress, lambda: clock[0])
    result = CompanySyncRoundFixture(_ROUND_AT)

    def pending(scope):
        reads.append(scope)
        return 9 if len(reads) == 1 else 3

    report.configure_snapshots(
        stopped=lambda: False, read_fields=lambda _: None, read_financial=lambda _: None,
        read_ratio=lambda *_: None, read_pending=pending, read_capacity=lambda _: None,
    )
    report.start(1)
    report.begin_scope(result.scope)
    with report.activity(CompanySyncFamily.FIELDS):
        clock[0] = 4
    item = CompanySyncFamilyFixture(CompanySyncFamily.FIELDS, accepted_inputs=1)
    report.advance(replace(item, steps=66, accepted_inputs=None))
    clock[0] = 30
    with report.activity(CompanySyncFamily.FIELDS):
        clock[0] = 36
        progress.heartbeat()
    text = " | ".join(field.text for field in messages[-1].fields)
    assert "本轮开始时已登记待分析9篇" in text
    assert "本次字段核验累计用时00:00:10，最近确认第66步核验1股" in text
    assert reads == [result.scope]
    report.finish(result)
    assert reads == [result.scope, result.scope]
    assert any(field.text == "已登记待分析3篇" for message in messages for field in message.fields)


def test_company_finishes_with_measured_execution_and_pinned_field_counts():
    messages = []
    clock = [0.0]
    progress = SyncProgress(messages.append, lambda: clock[0])
    company_progress = CompanyRoundProgress(progress, lambda: clock[0])
    company_progress.start(4403)
    pledge = CompanySyncFamilyFixture(CompanySyncFamily.PLEDGE, gaps=("pledge_population_coverage_unverified",))
    announcements = replace(
        CompanySyncFamilyFixture(
            CompanySyncFamily.ANNOUNCEMENTS, failure="source_attempt_unconfirmed", source_calls=1,
        ),
        unknown_attempts=1,
    )
    field = CompanySyncFamilyResult(
        CompanySyncFamily.FIELDS, 371, 1_633_513, 0,
        CompanySyncStepResult(
            True, False, 4403, changed_codes=("600001", "600002"), pending_count=47, gaps=("field_proof_incomplete",),
        ),
    )
    with company_progress.activity(CompanySyncFamily.FIELDS):
        clock[0] = 3
        company_progress.advance(field)
    clock[0] = 30
    with company_progress.activity(CompanySyncFamily.FIELDS):
        clock[0] = 34
        company_progress.advance(field)
    round_result = CompanySyncRoundFixture(_ROUND_AT, families=(pledge, announcements, field))
    company_progress.finish(round_result, fields=CompanyFieldOutcomeCounts(
        publication_hash=round_result.publication_hash,
        verified=25,
        present_unverified=37,
        other_pending=10,
        not_disclosed=0,
        not_applicable=46,
        pending_documents=85,
    ))
    terminal = {message.task.key: message for message in messages if message.finished}
    pledge_done, announcements_done, fields_done = (
        terminal[family.value] for family in (CompanySyncFamily.PLEDGE, CompanySyncFamily.ANNOUNCEMENTS,
            CompanySyncFamily.FIELDS)
    )
    assert pledge_done.state == "待补证" and "--:--:--" in pledge_done.fields[1].text
    assert any("本次未执行，沿用账本" in item.text for item in pledge_done.fields)
    assert announcements_done.state == "阻塞" and any("source_attempt_unconfirmed" in item.text for item in announcements_done.fields)
    assert fields_done.state == "待补证" and "00:00:07" in fields_done.fields[1].text
    text = " | ".join(item.text for item in fields_done.fields)
    assert "累计核验1633513股次/371步，累计变动2股" in text
    assert "本次确认2步，执行用时7.00秒" in text and "本次最近确认核验4403股" in text
    assert "正式字段核实25项，有值待核37项，其他待核10项，已证未披露0项，不适用46项" in text
    assert "各股待处理正文合计85篇次" in text
    count = len(messages)
    clock[0] = 40
    progress.heartbeat()
    company_progress.advance(field)
    assert len(messages) == count


@pytest.mark.parametrize(
    ("result", "expected"),
    (
        (SyncResult((), failure="preparation_ReferenceDatabaseIncompatibleError"), "company_st.sqlite3 的结构不兼容"),
        (SyncResult((), failure="preparation_AkshareCalendarTimeoutError"), "交易日历准备超时"),
        (SyncResult((SyncTaskResult("company", "failed", "ProcessLockError"),)), "用 fg 恢复对应任务后按 Ctrl+C"),
    ),
)
def test_sync_failures_explain_recovery_and_end_with_a_readable_summary(monkeypatch, capsys, result, expected):
    monkeypatch.setattr(bootstrap, "ExecuteSync", lambda *args, **kwargs: result)
    config = Path(__file__).resolve().parents[4] / "config/runtime.json"
    assert Main(["--config", str(config), "sync", "company"]) == 1
    captured = capsys.readouterr()
    assert captured.out.startswith("公司同步：失败\n原因：") and "\"status\"" not in captured.out
    assert expected in captured.err


def test_reference_progress_uses_the_shared_prefix_and_flushes_each_stage():
    stream = StringIO()
    report = ReferencePreparationProgress(SyncProgress(TerminalDownloadProgress(stream), lambda: 0))
    report.report_st(HistoryStCheckProgress(2, 2, 2, HistoryStEligibilitySummary(1, 0, 1)))
    report.report_calendar(ReferenceCalendarProgress("reused", ("新浪/Akshare",)))
    report.report_preparation(ProgressMessage((ProgressField("开始准备"),), task=ProgressTask("参考", "当前行业", "当前行业"), state="开始"))
    lines = stream.getvalue().splitlines()
    assert len(lines) == 3
    assert all(line.startswith("00:00:00 | 参考·") for line in lines)
    assert "总计 2股" in lines[0] and "结果 本地复用" in lines[1]
    assert "参考·当前行业" in lines[2] and "开始 | 开始准备" in " ".join(lines[2].split())


def test_company_summary_shows_pending_units_without_claiming_full_coverage(monkeypatch, capsys):
    result = CompanySyncRoundFixture(
        datetime(2026, 10, 18, tzinfo=ZoneInfo("Asia/Shanghai")),
        tuple(f"{code:06d}" for code in range(4402)),
        families=tuple(CompanySyncFamilyFixture(
            family, complete=False, can_continue=True,
            pending_count=26 if family is CompanySyncFamily.ANNOUNCEMENTS else 3,
            failure="timeout" if family is CompanySyncFamily.ANNOUNCEMENTS else None,
        ) if family in {CompanySyncFamily.ANNOUNCEMENTS, CompanySyncFamily.FIELDS}
            else CompanySyncFamilyFixture(family) for family in CompanySyncFamily),
    )
    def execute(*args, **kwargs):
        assert args[1] == "company"
        return SyncResult((SyncTaskResult("company", "pending", company=result),))

    monkeypatch.setattr(bootstrap, "ExecuteSync", execute)
    config = Path(__file__).resolve().parents[4] / "config/runtime.json"
    assert Main(["--config", str(config), "sync", "company"]) == 1
    assert capsys.readouterr().out.splitlines() == [
        "公司同步：待继续，范围 4,402 股",
        "来源库：财务采集处理结束、质押采集处理结束、解禁采集处理结束、公告有异常、年度营收采集处理结束。",
        "正式库：已有发布摘要，本轮发布仍待核对。", "异常：公告：请求超时。",
        "待处理：公告 26 项、字段核验 3 项。", "请求账本：已占用 0 次，未确认 0 次。",
    ]


def test_cancelled_summary_reports_unknown_counts_without_claiming_zero_pending(monkeypatch, capsys):
    result = CompanySyncRoundFixture(
        datetime(2026, 10, 18, tzinfo=ZoneInfo("Asia/Shanghai")), ("600001", "600002"),
        families=(replace(CompanySyncFamilyFixture(
            CompanySyncFamily.FINANCIAL, complete=False, pending_count=None, accepted_inputs=1, source_calls=None,
        ), unknown_attempts=None),), cancelled=True,
    )
    assert result.needs_retry and replace(result, cancelled=False).needs_retry
    monkeypatch.setattr(
        bootstrap, "ExecuteSync",
        lambda *args, **kwargs: SyncResult((SyncTaskResult("company", "cancelled", company=result),), cancelled=True),
    )
    config = Path(__file__).resolve().parents[4] / "config/runtime.json"
    assert Main(["--config", str(config), "sync", "company"]) == 130
    assert capsys.readouterr().out.splitlines() == [
        "公司同步：取消，范围 2 股",
        "来源库：财务采集待核、质押未核对、解禁未核对、公告未核对、年度营收未核对。",
        "正式库：已有发布摘要，本轮发布仍待核对。",
        "请求账本：本轮总数未核对。",
    ]
