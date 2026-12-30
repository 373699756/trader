"""V5 diagnostics permit synthetic probes and reject real fitting."""

from pathlib import Path

import pytest

from scripts.core.catalog import SelectionArguments
from tests.helpers.shared.tool_cli import BuildToolCommands, ParseBusinessOptions, ParseToolArguments


def test_v5_training_diagnostics_require_the_production_command(tmp_path: Path):
    args = SelectionArguments("v5-training")
    for extra in ([], ["--v5-probe-directory", str(tmp_path / "probe")]):
        with pytest.raises(ValueError, match="V5 仅允许单独显式执行 train v5"):
            ParseBusinessOptions(ParseToolArguments([*args, *extra]))
    assert not (tmp_path / "probe").exists()


def test_real_v5_training_is_disabled_before_history_or_output(tmp_path: Path, monkeypatch, capsys):
    from scripts.training.models import v5_training

    output = tmp_path / "probe"
    worker = ["worker", "--history-root", str(tmp_path / "history"), "--work-root", str(output)]
    monkeypatch.setattr("sys.argv", worker)
    with pytest.raises(SystemExit) as error:
        v5_training.Main()
    assert error.value.code == 2 and "V5 仅允许单独显式执行 train v5" in capsys.readouterr().err
    assert not output.exists()


def test_v5_kernel_probe_needs_no_history_and_has_a_bounded_child():
    options = ParseBusinessOptions(
        ParseToolArguments(
            [
                *SelectionArguments('v5-training'),
                "--v5-kernel-probe",
                "--runtime-config",
                "/nonexistent/trader-v5-kernel-runtime.json",
                "--command-timeout-seconds",
                "180",
            ]
        )
    )
    assert options.v5_kernel_probe and options.v5_probe_directory is None
    commands = BuildToolCommands(options)
    assert len(commands) == 1
    assert commands[0].argv[-1] == "--kernel-probe"
    assert "--history-root" not in commands[0].argv and "--work-root" not in commands[0].argv
    with pytest.raises(SystemExit) as error:
        ParseToolArguments([*SelectionArguments('snapshot'), "--v5-kernel-probe"])
    assert error.value.code == 2
    with pytest.raises(ValueError, match="mutually exclusive"):
        ParseBusinessOptions(ParseToolArguments([*SelectionArguments('v5-training'), "--v5-kernel-probe", "--v5-probe-directory", "/tmp/probe"]))
