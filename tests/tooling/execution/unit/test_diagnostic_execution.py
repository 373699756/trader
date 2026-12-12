from __future__ import annotations

import pytest

from scripts.core.contracts import DiagnosticCommand, DiagnosticResult
from scripts.core.execution import ExecuteCommand, RunDiagnostics
from tests.helpers.shared.tool_cli import BuildToolCommands, ToolOptionsFixture


def test_runner_continues_after_a_failed_check_and_preserves_check_order() -> None:
    commands = tuple(BuildToolCommands(ToolOptionsFixture(identity), python_executable="/python")[0] for identity in ("security-master", "history", "tencent", "tushare", "history-daily-capability"))
    called: list[str] = []

    def runner(command):
        called.append(command.name)
        if command.name == "history_sources":
            return DiagnosticResult(command.name, 1, 1.0, None, "invalid_json")
        return DiagnosticResult(
            command.name,
            0,
            1.0,
            { "status": "passed"},
            None,
        )

    report = RunDiagnostics("history", commands, runner=runner)

    assert called == [
        "exchange_security_master",
        "history_sources",
        "tencent_quotes",
        "tushare_daily",
        "history_daily_capability",
    ]
    assert report["status"] == "failed"
    assert report["summary"]["failed"] == 1


def test_child_launch_failure_becomes_a_result_instead_of_aborting_scan(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fail_launch(*args: object, **kwargs: object) -> None:
        raise OSError("diagnostic executable is unavailable")

    monkeypatch.setattr("scripts.core.execution.RunBoundedCommand", fail_launch)

    result = ExecuteCommand(DiagnosticCommand("web_health", ("missing",), 1.0))

    assert result.return_code == 126
    assert result.error_code == "command_launch_failed"
    assert result.payload is None
