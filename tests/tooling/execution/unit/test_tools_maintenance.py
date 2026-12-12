"""Maintenance help and process cleanup span multiple tool families."""

from __future__ import annotations

import subprocess
import sys
from unittest.mock import Mock

import pytest

from scripts.core.paths import PROJECT_ROOT


@pytest.mark.parametrize(
    "identity,arguments",
    (
        ("memory", ["-h"]),
        ("memory", ["--profile", "v3", "--help"]),
        ("wheel-install", ["-h"]),
        ("quality-debt", ["-h"]),
        ("quality-transform", ["--help"]),
        ("skill-evaluation", ["build-case", "--name", "example", "-h"]),
    ),
)
def test_native_help_uses_tool_output_without_json_parsing_or_business_dispatch(identity, arguments, monkeypatch, capsys) -> None:
    from scripts.core.catalog import SelectionArguments
    from scripts.core.cli import Main
    from scripts.core.contracts import DiagnosticResult
    from scripts.core import execution

    execute = Mock(return_value=DiagnosticResult(identity, 0, 0.0, {"summary": {"tool_output": "usage: fixture\n"}}, None))
    dispatch = Mock(side_effect=AssertionError("business dispatch started"))
    monkeypatch.setattr(execution, "ExecuteCommand", execute)
    monkeypatch.setattr(execution, "RunDiagnostics", dispatch)
    assert Main([*SelectionArguments(identity), *arguments]) == 0
    assert capsys.readouterr().out == "usage: fixture\n"
    command = execute.call_args.args[0]
    assert command.output_kind == "tool" and command.timeout_seconds == 15
    assert command.argv[-len(arguments):] == tuple(arguments)
    dispatch.assert_not_called()


@pytest.mark.parametrize("interruption", ("timeout", "cancel"))
def test_outer_interruption_reaps_a_nested_session_through_worker_finally(tmp_path, monkeypatch, interruption) -> None:
    import os
    import signal
    import time

    from scripts.core import process as process_tools

    if os.name != "posix":
        pytest.skip("owned process groups require POSIX")
    child_pid = tmp_path / "child.pid"
    cleaned = tmp_path / "cleaned"
    child = (
        "import os,sys,time\nfrom pathlib import Path\n"
        "Path(sys.argv[1]).write_text(str(os.getpid()))\ntime.sleep(60)\n"
    )
    worker = (
        "import sys\nfrom pathlib import Path\n"
        "from scripts.recommendation.web.company_ledger_browser import _run_browser\n"
        "try:\n _run_browser([sys.executable, '-c', sys.argv[1], sys.argv[2]])\n"
        "finally:\n Path(sys.argv[3]).write_text('cleaned')\n"
    )
    original_sleep = time.sleep
    cancelled = False

    def cancel_when_child_ready(seconds: float) -> None:
        nonlocal cancelled
        if not cancelled and child_pid.exists() and child_pid.read_text().strip():
            cancelled = True
            raise KeyboardInterrupt
        original_sleep(seconds)

    try:
        with monkeypatch.context() as controls:
            if interruption == "cancel":
                controls.setattr(process_tools.time, "sleep", cancel_when_child_ready)
            with pytest.raises(subprocess.TimeoutExpired if interruption == "timeout" else KeyboardInterrupt):
                process_tools.RunBoundedCommand(
                    (sys.executable, "-c", worker, child, str(child_pid), str(cleaned)),
                    timeout=10,
                    environment=dict(os.environ),
                )
        assert cleaned.read_text() == "cleaned"
        pid = int(child_pid.read_text())
        with pytest.raises(ProcessLookupError):
            os.kill(pid, 0)
    finally:
        if child_pid.exists() and child_pid.read_text().strip():
            try:
                os.killpg(int(child_pid.read_text()), signal.SIGKILL)
            except ProcessLookupError:
                pass


@pytest.mark.parametrize(
    "module,identity",
    (
        ("scripts.recommendation.assets.cli", "assets"),
        ("scripts.recommendation.assets.cli", "assets-generate"),
        ("scripts.download.history.repack", "history-repack-build"),
        ("scripts.download.history.repack", "history-repack-activate"),
        ("scripts.download.history.repack", "history-repack-rollback"),
        ("scripts.download.history.repack", "history-repack-finalize"),
    ),
)
def test_help_finishes_before_loading_maintenance_or_configuration(module: str, identity: str) -> None:
    code = (
        "import importlib,sys\n"
        "module=importlib.import_module(sys.argv[1])\n"
        "try:\n module.Run(sys.argv[2], ['--help'])\n"
        "except SystemExit as error:\n assert error.code == 0\n"
        "else:\n raise AssertionError('help did not exit')\n"
        "assert not any(name in sys.modules for name in sys.argv[3:])\n"
    )
    completed = subprocess.run(
        (
            sys.executable,
            "-c",
            code,
            module,
            identity,
            "scripts.recommendation.assets.generation",
            "trader.bootstrap",
            "trader.infra.settings",
            "trader.download.infra.history_partition_repack",
            "trader.training.infra.history.repack_training_evidence",
        ),
        cwd=PROJECT_ROOT,
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert completed.returncode == 0, completed.stderr
    assert "usage:" in completed.stdout
