"""CLI summaries and stderr progress use independent output channels."""

import json
from pathlib import Path

import pytest

from trader import bootstrap
from trader.download.application.sync_data import SyncResult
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
