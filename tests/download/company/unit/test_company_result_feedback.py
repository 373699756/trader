"""CLI summaries and stderr progress use independent output channels."""

import json
from dataclasses import replace
from datetime import datetime
from pathlib import Path

import pytest

from tests.helpers.download.company_round import CompanySyncRoundFixture
from trader import bootstrap
from trader.download.application.sync_data import DownloadExport, SyncResult, SyncTaskResult
from trader.download.domain.company_sync import CompanyLatestSnapshot
from trader.download.entrypoints.company_evidence_progress import CompanyRoundProgress
from trader.entrypoints.cli import Main


@pytest.mark.parametrize("target", ("company", "all", "history"))
def test_detailed_feedback_is_stderr_only_and_summary_matches_target(monkeypatch, capsys, target) -> None:
    def execute(*args, **kwargs):
        CompanyRoundProgress(kwargs["report"], lambda: 0).start(123)
        return SyncResult(())

    monkeypatch.setattr(bootstrap, "ExecuteSync", execute)
    config = Path(__file__).resolve().parents[4] / "config/runtime.json"
    assert Main(["--config", str(config), "sync", target]) == 0
    captured = capsys.readouterr()
    if target == "company":
        assert captured.out.strip() == "公司同步：完成"
    else:
        assert json.loads(captured.out) == {"status": "completed", "failure": None, "tasks": []}
    assert "本次请求总体 123股" in captured.err and "本次请求总体 123股" not in captured.out


@pytest.mark.parametrize("target", ("all", "company"))
@pytest.mark.parametrize("outcome", ("completed", "pending", "failed"))
def test_sync_reports_local_export_separately_from_the_download(monkeypatch, capsys, target, outcome):
    cutoff = datetime.fromisoformat("2027-01-02T11:30:00+08:00")
    published = datetime.fromisoformat("2026-12-29T18:20:00+08:00")
    reference = datetime.fromisoformat("2027-01-02T10:54:00+08:00")
    pending = outcome == "pending"
    failed = outcome == "failed"
    company = CompanySyncRoundFixture(datetime.fromisoformat("2026-12-29T18:00:00+08:00"))
    if pending:
        latest = CompanyLatestSnapshot(cutoff, 1, 1, 0, None, None, True, False)
        company = replace(company, latest=latest, inputs_settled=False)
    task = SyncTaskResult("company", "pending" if pending else "completed", reason=company.retry_reason, company=company)
    files = ("company/financial.jsonl", "reference/calendar.json", "manifest.json")
    export = DownloadExport(
        files=files,
        changed=files[:1],
        cutoff=cutoff,
        company_published_at=published,
        reference_completed_at=reference,
    )
    result = SyncResult((task,), failure="shared_export_failed") if failed else SyncResult((task,), export=export)
    monkeypatch.setattr(bootstrap, "ExecuteSync", lambda *args, **kwargs: result)
    config = Path(__file__).resolve().parents[4] / "config/runtime.json"
    assert Main(["--config", str(config), "sync", target]) == (1 if failed or pending else 0)
    captured = capsys.readouterr()
    message = captured.out if target == "company" else captured.err
    assert "shared/" in message and "前置失败" not in message
    if failed:
        assert "共享文件导出失败" in message and "shared/ 已核验" not in message
    else:
        assert "共 3 个文件，更新 1 个" in message and cutoff.isoformat() in message
        assert f"公司正式发布时间 {published.isoformat()}" in message
        assert f"参考完成时间 {reference.isoformat()}" in message
    if target == "company":
        if pending:
            assert "尚未更新到本次截止时刻" in captured.out
            assert f"最新字段检查截止 {company.scope.cutoff.isoformat()}" in captured.out
        else:
            assert "正式库：本轮资料已核实" in captured.out
    else:
        summary = json.loads(captured.out)
        assert summary["status"] == outcome
        assert summary["tasks"][0]["status"] == task.status
        if failed:
            assert summary["failure"] == "shared_export_failed" and "export" not in summary
        else:
            assert summary["export"] == {
                "root": "shared/", "cutoff": cutoff.isoformat(), "files": list(files), "changed": [files[0]],
                "company_published_at": published.isoformat(), "reference_completed_at": reference.isoformat(),
            }


@pytest.mark.parametrize(("error", "exit_code", "text"), (
    (ValueError, 2, "公司同步：失败，同步任务未能正常返回"),
    (KeyboardInterrupt, 130, "公司同步：已取消，已有断点保留。"),
))
def test_company_cli_exceptions_before_a_result_print_text(monkeypatch, capsys, error, exit_code, text):
    def execute(*args, **kwargs):
        raise error

    monkeypatch.setattr(bootstrap, "ExecuteSync", execute)
    config = Path(__file__).resolve().parents[4] / "config/runtime.json"
    assert Main(["--config", str(config), "sync", "company"]) == exit_code
    assert capsys.readouterr().out.startswith(text)


def test_company_cli_invalid_config_prints_text_before_sync(tmp_path, capsys):
    config = tmp_path / "missing.json"
    assert Main(["--config", str(config), "sync", "company"]) == 2
    assert capsys.readouterr().out == "公司同步：启动失败，运行配置或环境检查未通过。\n"
