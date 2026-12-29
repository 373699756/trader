import json
import sqlite3
from concurrent.futures import CancelledError
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from tests.helpers.download.company_round import CompanySyncFamilyFixture, CompanySyncRoundFixture
from tests.helpers.shared.reference_fixtures import PreparedFixture
from trader.download.application.prepare_reference import ReferenceDatabaseIncompatibleError
from trader.download.application.sync_data import SyncData, SyncDatabaseError, SyncResult, SyncTaskResult
from trader.download.domain.company_evidence import CompanyDatabaseIncompatibleError, CompanyDatabaseRole
from trader.download.domain.company_sync import (
    COMPANY_SYNC_FAMILIES,
    CompanyDocumentGaps,
    CompanyLatestSnapshot,
    CompanySyncFamily,
)
from trader.download.domain.history_maintenance import HistoryMaintenanceStatus
from trader.download.entrypoints.company_result_feedback import FormatCompanySyncSummary
from trader.download.entrypoints.sync_progress import SyncProgress
from trader.download.entrypoints.sync_projection import ProjectSyncResult
from trader.download.infra.history_sync_failure import HistoryFailureCode
from trader.download.infra.sync_database_failure import AdaptSyncDatabaseFailures
from trader.infra.sqlite_connection import SQLiteSession

_NOW = datetime(2026, 10, 16, tzinfo=ZoneInfo("Asia/Shanghai"))


@pytest.mark.parametrize("target", ("history", "company"))
def test_sync_command_validates_download_without_training_or_ranking_configuration(tmp_path, monkeypatch, capsys, target):
    from tests.helpers.shared.cold_start import BuildColdStartConfig
    from trader.entrypoints.cli import Main

    path = BuildColdStartConfig(tmp_path)
    path.with_name("training.json").unlink()
    path.with_name("selection.json").unlink()
    calls = []

    def execute(_path, target, **options):
        calls.append(target)
        return SyncResult((SyncTaskResult(target, "completed"),))

    monkeypatch.setattr("trader.bootstrap.ExecuteSync", execute)
    monkeypatch.setattr("trader.bootstrap.PrepareRuntimeDisk", lambda runtime, **options: runtime)
    assert Main(["--config", str(path), "sync", target]) == 0
    capsys.readouterr()
    required_section = "scoring.json" if target == "company" else "download.json"
    path.with_name(required_section).write_text("{}", encoding="utf-8")
    assert Main(["--config", str(path), "sync", target]) == 2
    output = capsys.readouterr().out
    if target == "company":
        assert "配置或环境检查未通过" in output
    else:
        assert json.loads(output)["failure"] == "configuration_invalid"
    assert calls == [target]


def test_replaced_request_is_charged_separately_from_observed_and_unresolved_calls():
    company = CompanySyncRoundFixture(_NOW, families=tuple(
        replace(CompanySyncFamilyFixture(family, source_calls=2), replaced_attempts=1)
        if family == CompanySyncFamily.ANNOUNCEMENTS else CompanySyncFamilyFixture(family)
        for family in COMPANY_SYNC_FAMILIES
    ))
    result = SyncData(lambda: PreparedFixture(_NOW), lambda _: _history(), lambda _: company, lambda: False).execute("company")
    assert result.exit_code == 0
    assert "已占用 2 次，未确认 0 次，无回执但已独立补采 1 次" in FormatCompanySyncSummary(result, "完成")
    summary = next(row for row in ProjectSyncResult(result)["tasks"][0]["families"] if row["family"] == "announcements")
    assert summary["request_slots_consumed"] == 2 and summary["unknown_attempts"] == 0
    assert summary["observed_attempts"] == summary["replaced_attempts"] == 1


@pytest.mark.parametrize("delay", [timedelta(), timedelta(hours=2)])
def test_company_capacity_block_explains_pending_before_incomplete_window_or_newer_cutoff(delay):
    company = CompanySyncRoundFixture(_NOW, families=tuple(
        CompanySyncFamilyFixture(
            family, complete=False, can_continue=True, pending_count=None,
            gaps=("persistent_risk_initial_state_unverified", "company_raw_capacity_unavailable"),
        ) if family == CompanySyncFamily.ANNOUNCEMENTS else CompanySyncFamilyFixture(family)
        for family in COMPANY_SYNC_FAMILIES
    ))
    latest = CompanyLatestSnapshot(_NOW + delay, 1, 1, 0, None, None, False, False)
    company = replace(company, latest=latest)
    result = SyncData(lambda: PreparedFixture(_NOW), lambda _: _history(), lambda _: company, lambda: False).execute("company")
    projected = ProjectSyncResult(result)["tasks"][0]
    assert result.exit_code == 1 and projected["status"] == "pending"
    assert projected["reason"] == "announcements:company_raw_capacity_unavailable"
    summary = FormatCompanySyncSummary(result, "待继续")
    assert "公告原件空间不足" in summary and "company_sync_step.gaps" in summary and company.round_id in summary
    assert replace(company, budget_exhausted=True).retry_reason == "company_round_budget_exhausted"


def test_latest_fields_completion_reports_source_nulls_separately_from_history():
    company = CompanySyncRoundFixture(_NOW, families=(
        *[CompanySyncFamilyFixture(family) for family in COMPANY_SYNC_FAMILIES if family != CompanySyncFamily.FIELDS],
        CompanySyncFamilyFixture(CompanySyncFamily.FIELDS, pending_count=2, gaps=("field_proof_incomplete",)),
    ))
    latest = CompanyLatestSnapshot(_NOW, 1, 1, 2, None, None, True, True)
    company = replace(company, latest=latest, inputs_settled=True)
    result = SyncData(lambda: PreparedFixture(_NOW), lambda _: _history(), lambda _: company, lambda: False).execute("company")
    assert result.exit_code == 0 and company.partial_evidence
    rendered = FormatCompanySyncSummary(result, "完成")
    projected = ProjectSyncResult(result)["tasks"][0]
    assert "D25正式可读 1 股，来源空值 2 项" in rendered and "年度补采断点保留" in rendered
    assert projected["latest"]["ready"] and not projected["business_complete"]


def test_skipped_financial_rows_report_partial_success_without_hiding_missing_receipts():
    families = (
        CompanySyncFamilyFixture(CompanySyncFamily.FINANCIAL, gaps=("financial_rows_skipped",)),
        *(CompanySyncFamilyFixture(family) for family in COMPANY_SYNC_FAMILIES if family != CompanySyncFamily.FINANCIAL),
    )
    latest = CompanyLatestSnapshot(_NOW, 1, 1, 0, None, None, True, False, financial_skipped_rows=2)
    company = replace(CompanySyncRoundFixture(_NOW, families=families), latest=latest, inputs_settled=True)
    result = SyncData(lambda: PreparedFixture(_NOW), lambda _: _history(), lambda _: company, lambda: False).execute("company")
    assert result.exit_code == 0 and company.partial_evidence and not company.business_complete
    summary = FormatCompanySyncSummary(result, "完成")
    assert "跳过异常财务行 2 条" in summary and "financial_row_failure" in summary
    assert ProjectSyncResult(result)["tasks"][0]["latest"]["financial_skipped_rows"] == 2
    assert replace(company, latest=replace(latest, financial_published_stocks=0)).needs_retry
    assert replace(company, inputs_settled=False).needs_retry


def test_missing_report_is_independent_of_download_and_extraction_in_summary():
    families = tuple(
        CompanySyncFamilyFixture(family, gaps=("financial_original_unverified",))
        if family == CompanySyncFamily.ANNOUNCEMENTS else CompanySyncFamilyFixture(family)
        for family in COMPANY_SYNC_FAMILIES
    )
    documents = CompanyDocumentGaps(0, 0, ("301639",), ("301639",))
    latest = CompanyLatestSnapshot(_NOW, 1, 1, 1, None, None, True, False, document_gaps=documents)
    company = replace(CompanySyncRoundFixture(_NOW, families=families), latest=latest, inputs_settled=True)
    result = SyncData(lambda: PreparedFixture(_NOW), lambda _: _history(), lambda _: company, lambda: False).execute("company")
    rendered = FormatCompanySyncSummary(result, "完成")
    assert result.exit_code == 0 and company.partial_evidence
    assert "新增公告检查完成" in rendered and "本次增量公告有未能读取" not in rendered
    assert "下载失败待补 0 篇，正文提取失败待补 0 篇" in rendered
    assert "定向查询未匹配财报全文 1 股（301639）" in rendered
    projected = ProjectSyncResult(result)["tasks"][0]["latest"]
    assert projected["financial_unmatched_codes"] == projected["financial_unverified_codes"] == ("301639",)
    assert projected["document_download_pending"] == projected["document_extraction_pending"] == 0


def test_receipted_conflict_finishes_as_partial_without_claiming_readable_data():
    families = (
        CompanySyncFamilyFixture(CompanySyncFamily.FINANCIAL, gaps=("latest_financial_revision_conflict",)),
        *(CompanySyncFamilyFixture(family) for family in COMPANY_SYNC_FAMILIES if family != CompanySyncFamily.FINANCIAL),
    )
    latest = CompanyLatestSnapshot(_NOW, 1, 0, 0, None, None, True, False, financial_conflict_codes=("002600",))
    company = replace(CompanySyncRoundFixture(_NOW, families=families), latest=latest, inputs_settled=True)
    result = SyncData(lambda: PreparedFixture(_NOW), lambda _: _history(), lambda _: company, lambda: False).execute("company")
    assert result.exit_code == 0 and company.partial_evidence and not company.business_complete
    assert "来源版本冲突 1 股（002600）" in FormatCompanySyncSummary(result, "完成")
    assert ProjectSyncResult(result)["tasks"][0]["latest"]["financial_conflict_codes"] == ("002600",)
    assert ProjectSyncResult(result)["tasks"][0]["latest"]["financial_conflict_stocks"] == 1
    assert replace(company, inputs_settled=False).needs_retry
    assert replace(company, latest=replace(latest, financial_observed_stocks=2)).needs_retry


@pytest.mark.parametrize("latest", (None, CompanyLatestSnapshot(_NOW, 1, 1, 0, None, None, True, True)))
def test_qualified_fields_alone_never_certify_inventory_or_publication(latest):
    company = replace(CompanySyncRoundFixture(_NOW), latest=latest, inputs_settled=False)
    assert company.business_complete and company.needs_retry and not company.partial_evidence
    result = SyncData(lambda: PreparedFixture(_NOW), lambda _: _history(), lambda _: company, lambda: False).execute("company")
    assert result.exit_code == 1 and not ProjectSyncResult(result)["tasks"][0]["inputs_settled"]
    assert "本轮资料已核实" not in FormatCompanySyncSummary(result, "待补证")


@pytest.mark.parametrize("latest_only", (True, False))
def test_settled_company_evidence_gaps_finish_but_do_not_certify_fields(latest_only):
    families = (
        CompanySyncFamilyFixture(CompanySyncFamily.FINANCIAL, gaps=("latest_financial_population_unverified",)),
        CompanySyncFamilyFixture(CompanySyncFamily.PLEDGE, gaps=("pledge_total_share_denominator_unverified",)),
        CompanySyncFamilyFixture(CompanySyncFamily.UNLOCK),
        CompanySyncFamilyFixture(CompanySyncFamily.ANNOUNCEMENTS, gaps=(
            "latest_announcement_original_unverified" if latest_only else "announcement_required_material_not_fully_verified",
            "financial_original_unverified",
        )),
        CompanySyncFamilyFixture(CompanySyncFamily.ANNUAL_INCOME, pending_count=2, gaps=("annual_income_outside_window",)),
        CompanySyncFamilyFixture(CompanySyncFamily.FIELDS, pending_count=3, gaps=("field_proof_incomplete",)),
    )
    latest = CompanyLatestSnapshot(_NOW, 1, 1, 2, None, None, False, False) if latest_only else None
    company = replace(CompanySyncRoundFixture(_NOW, families=families), inputs_settled=True, latest=latest)
    result = SyncData(lambda: PreparedFixture(_NOW), lambda _: _history(), lambda _: company, lambda: False).execute("all")
    assert result.exit_code == 0 and result.tasks[-1].reason is None
    projected = ProjectSyncResult(result)["tasks"][-1]
    assert projected["status"] == "completed" and projected["partial_evidence"] and not projected["needs_retry"]
    assert projected["processing_complete"] and projected["inputs_settled"] and not projected["business_complete"]
    rendered = FormatCompanySyncSummary(result, "完成")
    assert "本轮完成，资料部分待核" in rendered and "字段核验 3 项" in rendered
    assert "财报原件或更正资料待核" in rendered and "待处理" not in rendered and "待续" not in rendered
    assert replace(company, inputs_settled=False).needs_retry
    assert replace(company, publication_hash="").needs_retry
    assert replace(company, budget_exhausted=True).needs_retry
    assert replace(company, cancelled=True).needs_retry
    if latest is not None:
        assert replace(company, latest=replace(latest, financial_published_stocks=0)).needs_retry
        assert replace(company, latest=replace(latest, announcement_complete=True, ready=False)).needs_retry


@pytest.mark.parametrize(("pending", "gap", "failure", "unknown", "reason"), (
    (None, "financial_original_unverified", None, 0, "inventory_not_checked"),
    (1, "financial_original_unverified", None, 0, "pending"),
    (0, "financial_original_unverified", None, 1, "source_attempt_unconfirmed"),
    (0, "financial_original_unverified", None, None, "source_attempt_unconfirmed"),
    (0, "financial_original_unverified", "timeout", 0, "timeout"),
    (0, "announcement_retry_pending", None, 0, "announcement_retry_pending"),
    (0, "unexpected_gap", None, 0, "unexpected_gap"),
))
def test_earlier_qualification_gaps_do_not_hide_unfinished_announcement_work(pending, gap, failure, unknown, reason):
    announcement = CompanySyncFamilyFixture(
        CompanySyncFamily.ANNOUNCEMENTS,
        pending_count=pending,
        gaps=(gap,),
        failure=failure,
        source_calls=1,
    )
    company = replace(CompanySyncRoundFixture(_NOW, families=(
        CompanySyncFamilyFixture(CompanySyncFamily.FINANCIAL, gaps=("latest_financial_population_unverified",)),
        CompanySyncFamilyFixture(CompanySyncFamily.PLEDGE),
        CompanySyncFamilyFixture(CompanySyncFamily.UNLOCK),
        replace(announcement, unknown_attempts=unknown),
        CompanySyncFamilyFixture(CompanySyncFamily.ANNUAL_INCOME),
        CompanySyncFamilyFixture(CompanySyncFamily.FIELDS),
    )), inputs_settled=True)
    result = SyncData(lambda: PreparedFixture(_NOW), lambda _: _history(), lambda _: company, lambda: False).execute("company")
    assert result.exit_code == 1 and result.tasks[0].reason == f"announcements:{reason}"
    assert company.needs_retry and not company.partial_evidence


@pytest.mark.parametrize(("arguments", "expected_backfill"), [
    (("company",), False), (("company", "fill"), True),
])
def test_company_command_selects_annual_backfill_only_on_request(tmp_path, monkeypatch, arguments, expected_backfill):
    from tests.helpers.shared.configuration import RuntimeSettingsFixture
    from trader.entrypoints import cli

    selected = []

    def execute(_path, target, **options):
        selected.append((target, options["backfill_announcements"]))
        return SyncResult((SyncTaskResult("company", "completed"),))

    monkeypatch.setattr(cli, "LoadRuntimeSettings", lambda _path: RuntimeSettingsFixture())
    monkeypatch.setattr("trader.bootstrap.ValidateSyncConfiguration", lambda *_args: {})
    monkeypatch.setattr("trader.bootstrap.PrepareRuntimeDisk", lambda settings, **_kwargs: settings)
    monkeypatch.setattr("trader.bootstrap.ExecuteSync", execute)
    assert cli.Main(["--config", str(tmp_path / "runtime.json"), "sync", *arguments]) == 0
    assert selected == [("company", expected_backfill)]


@pytest.mark.parametrize("action", ([], ["fill"]))
def test_company_cli_rejects_external_source_before_sync(action):
    from trader.entrypoints.cli import BuildParser

    with pytest.raises(SystemExit) as rejected:
        BuildParser().parse_args(["sync", "company", *action, "--retained-company-source", "archive.sqlite3"])
    assert rejected.value.code == 2


def _history(state="completed", unresolved_price_cells=0):
    return HistoryMaintenanceStatus(
        state, None, Path("history"), "tencent", None, "a" * 64, _NOW.date(), _NOW.date(), unresolved_price_cells
    )




@pytest.mark.parametrize("target", ("all", "history", "company"))
def test_one_prepared_full_reference_is_shared_in_order(target):
    reference = PreparedFixture(_NOW)
    calls = []

    def prepare():
        calls.append("prepare")
        return reference

    def history(value):
        assert value is reference
        calls.append("history")
        return _history()

    def company(value):
        assert value is reference
        calls.append("company")
        return CompanySyncRoundFixture(_NOW)

    result = SyncData(prepare, history, company, lambda: False).execute(target)
    assert calls == ["prepare", *(("history", "company") if target == "all" else (target,))]
    assert result.exit_code == 0
    assert ProjectSyncResult(result)["status"] == "completed"


@pytest.mark.parametrize("pending", (False, True))
def test_failed_or_incomplete_history_continues_company(pending):
    calls = []

    def history(value):
        if pending:
            return replace(_history(unresolved_price_cells=1), reason="history_price_gaps_remaining")
        raise RuntimeError("history unavailable")

    def company(value):
        calls.append("company")
        return CompanySyncRoundFixture(_NOW)

    result = SyncData(lambda: PreparedFixture(_NOW), history, company, lambda: False).execute("all")
    assert calls == ["company"]
    assert result.exit_code == 1
    assert result.tasks[0].status == ("pending" if pending else "failed")
    assert result.tasks[0].reason == ("history_price_gaps_remaining" if pending else "RuntimeError")


@pytest.mark.parametrize("failed_task", ("history", "company"))
@pytest.mark.parametrize("error", (sqlite3.OperationalError, sqlite3.IntegrityError))
def test_sqlite_task_failure_preserves_results_and_continues_following_tasks(failed_task, error):
    calls = []
    failures = []
    history = _history()
    company = CompanySyncRoundFixture(_NOW)

    def synchronize(task, value):
        calls.append(task)
        if task == failed_task:
            raise error("private database detail")
        return value

    result = SyncData(
        lambda: PreparedFixture(_NOW),
        AdaptSyncDatabaseFailures(lambda _: synchronize("history", history)),
        AdaptSyncDatabaseFailures(lambda _: synchronize("company", company)),
        lambda: False,
        lambda context, exc: failures.append((context.stage, exc)),
    ).execute("all")

    assert calls == ["history", "company"]
    assert result.exit_code == 1 and result.failure is None and not result.cancelled
    assert [task.task for task in result.tasks] == calls
    for task in result.tasks:
        assert task.status == ("failed" if task.task == failed_task else "completed")
        assert task.reason == (error.__name__ if task.task == failed_task else None)
    if failed_task != "history":
        assert result.tasks[0].history is history
    if failed_task != "company":
        assert result.tasks[1].company is company
    assert len(failures) == 1
    stage, failure = failures[0]
    assert stage == f"{failed_task}_synchronization"
    assert isinstance(failure, SyncDatabaseError) and isinstance(failure.__cause__, error)
    projected = ProjectSyncResult(result)
    assert projected["status"] == "failed" and len(projected["tasks"]) == 2
    assert "private database detail" not in json.dumps(projected)


def test_company_round_exception_reports_its_safe_source_and_cause():
    def resume(_reference):
        try:
            raise OSError(5, "sensitive provider detail")
        except OSError as cause:
            raise ValueError("sensitive local path") from cause

    messages = []
    progress = SyncProgress(messages.append, lambda: 0.0)
    result = SyncData(
        lambda: PreparedFixture(_NOW), lambda _: _history(), resume, lambda: False, progress.report_failure,
    ).execute("company")

    assert result.tasks == (SyncTaskResult("company", "failed", "ValueError"),)
    assert len(messages) == 1 and messages[0].finished
    fields = " | ".join(field.text for field in messages[0].fields)
    assert "company_synchronization" in fields
    assert "ValueError:test_sync_data.py:resume:" in fields
    assert "OSError:errno_5:test_sync_data.py:resume:" in fields
    assert "sensitive" not in fields


def test_database_adapter_preserves_the_cause_from_the_shared_connection():
    def read_missing_table():
        with SQLiteSession(":memory:") as connection:
            connection.run("SELECT * FROM missing_table")

    with pytest.raises(SyncDatabaseError) as failure:
        AdaptSyncDatabaseFailures(read_missing_table)()
    assert failure.value.category == "OperationalError"
    assert isinstance(failure.value.__cause__, sqlite3.OperationalError)
    assert "missing_table" not in str(failure.value)




def test_sqlite_failure_during_cancellation_keeps_previous_result():
    cancelled = False
    history = _history()

    def interrupt(_):
        nonlocal cancelled
        cancelled = True
        raise sqlite3.OperationalError("interrupted")

    result = SyncData(
        lambda: PreparedFixture(_NOW), lambda _: history,
        AdaptSyncDatabaseFailures(interrupt), lambda: cancelled,
    ).execute("all")
    assert result.cancelled and result.exit_code == 130 and result.failure is None
    assert [task.status for task in result.tasks] == ["completed", "cancelled"]
    assert result.tasks[0].history is history and result.tasks[1].task == "company"
    assert ProjectSyncResult(result)["status"] == "cancelled"


@pytest.mark.parametrize(("result", "status", "state", "exit_code"), (
    (SyncResult((SyncTaskResult("history", "pending", "history_price_gaps_remaining"),)), "pending", "等待", 1),
    (SyncResult((SyncTaskResult("history", "completed"),)), "completed", "完成", 0),
    (SyncResult((SyncTaskResult("history", "failed", "RuntimeError"),)), "failed", "失败", 1),
    (SyncResult((), failure="preparation_RuntimeError"), "failed", "失败", 1),
    (SyncResult((SyncTaskResult("history", "cancelled"),), cancelled=True), "cancelled", "取消", 130),
    (SyncResult((SyncTaskResult("history", "failed", "RuntimeError"),), cancelled=True), "cancelled", "取消", 130),
))
def test_cli_summary_keeps_pending_distinct_from_failure_and_preserves_json_and_exit_code(
    tmp_path, monkeypatch, capsys, result, status, state, exit_code,
):
    _assert_cli_summary(tmp_path, monkeypatch, capsys, result, status, state, exit_code)


@pytest.mark.parametrize(("history_state", "reason", "cancel_during_history", "status", "state", "exit_code"), (
    ("failed", "supplier_context_failed", False, "failed", "失败", 1),
    ("blocked", "disk_space_insufficient", False, "failed", "失败", 1),
    ("already_running", "history_maintenance_running", False, "pending", "等待", 1),
    ("cancelled", "cancelled", False, "cancelled", "取消", 130),
    ("completed", None, False, "completed", "完成", 0),
    ("already_current", None, False, "completed", "完成", 0),
    ("failed", "supplier_context_failed", True, "cancelled", "取消", 130),
))
def test_typed_history_terminal_state_reaches_the_cli_without_downgrading_failures(
    tmp_path, monkeypatch, capsys, history_state, reason, cancel_during_history, status, state, exit_code,
):
    cancelled = False
    history = replace(_history(state=history_state), reason=reason)

    def synchronize(_reference):
        nonlocal cancelled
        cancelled = cancel_during_history
        return history

    def forbidden(_reference):
        pytest.fail("history command must not start another task")

    result = SyncData(lambda: PreparedFixture(_NOW), synchronize, forbidden, lambda: cancelled).execute("history")
    assert result.tasks[0].history is history and result.tasks[0].reason == reason
    assert result.tasks[0].status == status
    assert ProjectSyncResult(result)["status"] == status
    _assert_cli_summary(tmp_path, monkeypatch, capsys, result, status, state, exit_code)


@pytest.mark.parametrize(("pending", "gaps", "failure", "cancelled", "paused", "reason", "terminal_state"), (
    (0, (), None, False, False, None, "完成"),
    (0, ("source_admission_pending",), None, False, False, "fields:source_admission_pending", "待补证"),
    (2, (), None, False, False, "fields:pending", "待补证"),
    (None, (), None, False, False, "fields:inventory_not_checked", "待继续"),
    (0, (), "timeout", False, False, "fields:timeout", "待继续"),
    (3, (), "company_raw_capacity_exhausted", False, False, "fields:company_raw_capacity_exhausted", "待继续"),
    (None, (), None, True, False, "task:cancelled", "取消"),
    (None, (), None, False, True, "company_round_budget_exhausted", "暂停"),
    (None, ("supplier_input_rejected",), "company_round_page_number_mismatch", False, True, "company_round_budget_exhausted", "暂停"),
    (None, (), "source_attempt_unconfirmed", False, False, "fields:source_attempt_unconfirmed", "阻塞"),
))
def test_company_terminal_reason_reaches_projection_and_cli(
    tmp_path, monkeypatch, capsys, pending, gaps, failure, cancelled, paused, reason, terminal_state,
):
    tested_family = CompanySyncFamily.FIELDS
    company = CompanySyncRoundFixture(
        _NOW, families=tuple(CompanySyncFamilyFixture(
            family, pending_count=pending, gaps=gaps, failure=failure,
        ) if family is tested_family else CompanySyncFamilyFixture(family) for family in COMPANY_SYNC_FAMILIES),
        cancelled=cancelled, budget_exhausted=paused,
    )
    result = SyncData(
        lambda: PreparedFixture(_NOW), lambda _: _history(),
        lambda _: company, lambda: False,
    ).execute("company")
    status = "cancelled" if cancelled else "pending" if reason else "completed"
    assert result.tasks[0].status == status and result.tasks[0].reason == reason
    assert ProjectSyncResult(result)["tasks"][0]["reason"] == reason
    from tests.helpers.shared.configuration import RuntimeSettingsFixture
    from trader.entrypoints import cli

    runtime = RuntimeSettingsFixture()
    monkeypatch.setattr(cli, "LoadRuntimeSettings", lambda _: runtime)
    monkeypatch.setattr("trader.bootstrap.ValidateSyncConfiguration", lambda *_: {})
    monkeypatch.setattr("trader.bootstrap.PrepareRuntimeDisk", lambda settings, **_: settings)
    monkeypatch.setattr("trader.bootstrap.ExecuteSync", lambda *_, **__: result)
    messages = []
    progress = SyncProgress(messages.append, lambda: 0.0)
    args = cli.BuildParser().parse_args(["--config", str(tmp_path / "runtime.json"), "sync", "company"])
    assert cli._run_sync(args, progress) == (130 if cancelled else int(reason is not None))
    output = capsys.readouterr().out
    assert output.startswith(f"公司同步：{terminal_state}") and "\"status\"" not in output
    if failure is not None:
        assert "异常：字段核验" in output
    payload = ProjectSyncResult(result)
    assert payload["status"] == status and payload["tasks"][0]["reason"] == reason
    tested, = (item for item in payload["tasks"][0]["families"] if item["family"] == tested_family.value)
    assert tested["pending_count"] == pending
    assert tested["failure"] == failure
    assert payload["tasks"][0]["business_complete"] is (reason is None)
    assert payload["tasks"][0]["paused"] is (cancelled or paused)


@pytest.mark.parametrize("database_role,path", (
    (CompanyDatabaseRole.SOURCES, "company/company_sources.sqlite3"),
    (CompanyDatabaseRole.FACTS, "company/company_published.sqlite3"),
    (CompanyDatabaseRole.REQUEST_JOURNAL, "company/company_sync.sqlite3"),
))
def test_company_incompatible_database_is_a_failure_with_explicit_material_scope(tmp_path, monkeypatch, capsys, database_role, path):
    def company(_):
        raise CompanyDatabaseIncompatibleError(database_role)

    result = SyncData(
        lambda: PreparedFixture(_NOW), lambda _: _history(),
        company, lambda: False,
    ).execute("company")
    assert result.tasks[0].reason == "CompanyDatabaseIncompatibleError"
    assert ProjectSyncResult(result)["tasks"][0]["incompatible_company_store"] == database_role.value
    _assert_cli_summary(tmp_path, monkeypatch, capsys, result, "failed", "失败", 1,
                        diagnostic=path)


def test_history_schema_failure_reports_the_exact_rebuild_scope(tmp_path, monkeypatch, capsys):
    error = RuntimeError("history control initialization failed")
    error.__cause__ = sqlite3.DatabaseError("sqlite_schema_unsupported")
    history = replace(_history(state="failed"), reason=HistoryFailureCode(error), snapshot_hash=None)
    result = SyncData(lambda: PreparedFixture(_NOW), lambda _: history, lambda _: pytest.fail("unexpected company task"),
                      lambda: False).execute("history")
    assert result.tasks[0].reason == "history_format_requires_rebuild"
    _assert_cli_summary(tmp_path, monkeypatch, capsys, result, "failed", "失败", 1, diagnostic="./run.sh sync history")


def _assert_cli_summary(tmp_path, monkeypatch, capsys, result, status, state, exit_code, diagnostic=None):
    from tests.helpers.shared.configuration import RuntimeSettingsFixture
    from trader.entrypoints import cli

    runtime = RuntimeSettingsFixture()
    monkeypatch.setattr(cli, "LoadRuntimeSettings", lambda _path: runtime)
    monkeypatch.setattr("trader.bootstrap.ValidateSyncConfiguration", lambda *_args: {})
    monkeypatch.setattr("trader.bootstrap.PrepareRuntimeDisk", lambda settings, **_kwargs: settings)
    monkeypatch.setattr("trader.bootstrap.ExecuteSync", lambda *_args, **_kwargs: result)
    messages = []
    progress = SyncProgress(messages.append, lambda: 0.0)
    args = cli.BuildParser().parse_args(["--config", str(tmp_path / "runtime.json"), "sync", "history"])

    assert cli._run_sync(args, progress) == exit_code
    if diagnostic is not None:
        assert any(diagnostic in field.text for message in messages for field in message.fields)
    terminal = messages[-1]
    assert terminal.state == state and terminal.finished
    fields = " | ".join(field.text for field in terminal.fields)
    assert ("前置失败" in fields) is (result.failure is not None)
    assert "前置失败 无" not in fields
    if status == "pending":
        assert f"history 待补齐 原因 {result.tasks[0].reason}" in fields
        assert "失败" not in fields
    payload = json.loads(capsys.readouterr().out)
    for task, projected in zip(result.tasks, payload["tasks"], strict=True):
        if task.history is not None:
            history = projected.pop("history")
            assert history["state"] == task.history.state and history["reason"] == task.history.reason
        if task.incompatible_company_database is not None:
            assert projected.pop("incompatible_company_store") == task.incompatible_company_database.value
    assert payload == {
         "status": status, "failure": result.failure,
        "tasks": [{"task": task.task, "status": task.status, "reason": task.reason} for task in result.tasks],
    }


@pytest.mark.parametrize("target", ("all", "history", "company"))
@pytest.mark.parametrize("error", (ValueError, sqlite3.OperationalError))
def test_common_preparation_failure_stops_all_tasks(target, error):
    def fail():
        raise error("invalid official population")

    def forbidden(value):
        pytest.fail("dependent task ran after preparation failed")

    result = SyncData(AdaptSyncDatabaseFailures(fail), forbidden, forbidden, lambda: False).execute(target)
    assert result.tasks == () and result.exit_code == 1
    assert result.failure == f"preparation_{error.__name__}"


def test_incompatible_reference_database_keeps_specific_failure_category():
    def fail():
        raise ReferenceDatabaseIncompatibleError("reference_database_incompatible")

    def forbidden(value):
        pytest.fail("dependent task ran after preparation failed")

    result = SyncData(fail, forbidden, forbidden, lambda: False).execute("history")
    assert result.failure == "preparation_ReferenceDatabaseIncompatibleError"
    assert result.tasks == () and result.exit_code == 1


@pytest.mark.parametrize("interrupt", (False, True))
def test_cancellation_stops_following_tasks(interrupt):
    def history(value):
        if interrupt:
            raise KeyboardInterrupt
        return _history(state="cancelled")

    def forbidden(value):
        pytest.fail("task ran after cancellation")

    result = SyncData(lambda: PreparedFixture(_NOW), history, forbidden, lambda: False).execute("all")
    assert result.exit_code == 130 and result.cancelled


def test_cancel_before_preparation_has_no_side_effects():
    def forbidden(*args):
        pytest.fail("cancelled work ran")

    assert SyncData(forbidden, forbidden, forbidden, lambda: True).execute("all").exit_code == 130


@pytest.mark.parametrize("during_preparation", (False, True))
@pytest.mark.parametrize("error", (InterruptedError, CancelledError, sqlite3.OperationalError))
def test_interrupted_io_is_cancelled_instead_of_failed(during_preparation, error):
    cancelled = False

    def interrupt(*_args):
        nonlocal cancelled
        cancelled = True
        raise error("cancelled")

    prepare = interrupt if during_preparation else lambda: PreparedFixture(_NOW)
    result = SyncData(
        AdaptSyncDatabaseFailures(prepare), interrupt,
        AdaptSyncDatabaseFailures(interrupt), lambda: cancelled,
    ).execute("company")
    assert result.exit_code == 130 and result.failure is None
    assert not result.tasks if during_preparation else result.tasks[0].status == "cancelled"
    assert ProjectSyncResult(result)["status"] == "cancelled"
