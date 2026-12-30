"""V5 diagnostics require explicit independent paths before isolated fitting."""

from pathlib import Path

import pytest

from scripts.core.catalog import SelectionArguments
from tests.helpers.shared.tool_cli import BuildToolCommands, ParseBusinessOptions, ParseToolArguments


def test_v5_training_diagnostics_require_independent_external_paths(tmp_path: Path):
    args = SelectionArguments("v5-training")
    work = tmp_path / "probe"
    history = tmp_path / "history"
    with pytest.raises(ValueError, match="v5-probe-directory"):
        ParseBusinessOptions(ParseToolArguments([*args]))
    with pytest.raises(ValueError, match="history-root"):
        ParseBusinessOptions(ParseToolArguments([*args, "--v5-probe-directory", str(work)]))
    for invalid in (work, work / "source", tmp_path, Path(__file__).resolve().parent):
        with pytest.raises(ValueError, match="outside the repository|overlaps"):
            ParseBusinessOptions(ParseToolArguments([
                *args, "--v5-probe-directory", str(work), "--history-root", str(invalid),
            ]))
    options = ParseBusinessOptions(ParseToolArguments([
        *args, "--v5-probe-directory", str(work), "--history-root", str(history),
    ]))
    command, = BuildToolCommands(options)
    assert command.argv[command.argv.index("--history-root") + 1] == str(history)
    assert command.argv[command.argv.index("--work-root") + 1] == str(work)
    assert not work.exists() and not history.exists()


def test_v5_worker_rejects_missing_input_before_opening_history(tmp_path: Path, monkeypatch, capsys):
    from scripts.training.models import v5_training

    output = tmp_path / "probe"
    worker = ["worker", "--work-root", str(output)]
    monkeypatch.setattr("sys.argv", worker)
    with pytest.raises(SystemExit) as error:
        v5_training.Main()
    assert error.value.code == 2 and "--history-root" in capsys.readouterr().err
    assert not output.exists()


def test_v5_worker_rejects_configured_data_before_opening_history(tmp_path: Path, monkeypatch):
    from dataclasses import replace

    from scripts.training.models import v5_training
    from trader.infra.settings import LoadRuntimeSettings
    from trader.infra.settings.data_paths import DataPaths

    runtime = replace(
        LoadRuntimeSettings(v5_training.TOOL_ROOT / "config/runtime.json"), data_paths=DataPaths(tmp_path / "data"),
    )
    monkeypatch.setattr("trader.infra.settings.LoadRuntimeSettings", lambda _path: runtime)
    monkeypatch.setattr(v5_training, "_probe", lambda *_args, **_kwargs: pytest.fail("opened protected input"))
    output = tmp_path / "probe"
    monkeypatch.setattr("sys.argv", [
        "worker", "--history-root", str(runtime.data_paths.history), "--work-root", str(output),
    ])
    assert v5_training.Main() == 1
    assert not output.exists() and not runtime.data_paths.root.exists()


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
