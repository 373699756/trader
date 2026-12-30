"""V5 diagnostics permit synthetic probes and reject real fitting."""

from pathlib import Path

import pytest

from scripts.core.catalog import SelectionArguments
from tests.helpers.shared.tool_cli import BuildToolCommands, ParseBusinessOptions, ParseToolArguments


@pytest.mark.parametrize("flags", ((), ("--v5-window-comparison",), ("--v5-window-comparison", "--v5-kernel-probe")))
def test_v5_training_diagnostics_require_the_production_command(tmp_path: Path, flags):
    args = [*SelectionArguments("v5-training"), *flags]
    for extra in ([], ["--v5-probe-directory", str(tmp_path / "probe")]):
        with pytest.raises(ValueError, match="V5 仅允许单独显式执行 train v5"):
            ParseBusinessOptions(ParseToolArguments([*args, *extra]))
    assert not (tmp_path / "probe").exists()


@pytest.mark.parametrize("window", (False, True))
def test_real_v5_training_is_disabled_before_history_or_output(tmp_path: Path, monkeypatch, capsys, window):
    from scripts.training.models import v5_training

    output = tmp_path / "probe"
    worker = ["worker", "--history-root", str(tmp_path / "history"), "--work-root", str(output)]
    if window:
        worker.append("--window-comparison")
    monkeypatch.setattr("sys.argv", worker)
    with pytest.raises(SystemExit) as error:
        v5_training.Main()
    assert error.value.code == 2 and "V5 仅允许单独显式执行 train v5" in capsys.readouterr().err
    assert not output.exists()


def test_v5_ablation_keeps_shared_rows_unchanged_and_masks_only_intended_columns():
    import numpy as np

    from scripts.training.models.v5_windows import _features
    from scripts.training.samples.v5_samples import V5_SAMPLE_LAYOUT

    width = V5_SAMPLE_LAYOUT.auxiliary
    shared = np.ones((3, width + V5_SAMPLE_LAYOUT.steps * V5_SAMPLE_LAYOUT.channels))
    aux = _features(shared, "auxiliary_only")
    sequence = _features(shared, "sequence_only")
    _features(shared, "full")[:] = -1
    assert np.all(shared == 1)
    assert np.all(aux[:, :width] == 1) and np.all(aux[:, width:] == 0)
    assert np.all(sequence[:, :width] == 0) and np.all(sequence[:, width:] == 1)


def test_prior_adjustment_is_fixed_by_the_two_pre_validation_rates():
    import math

    from scripts.training.models.v5_windows import _prior_shift

    assert _prior_shift(0.4, 0.4) == 0
    assert _prior_shift(0.5, 0.25) == pytest.approx(math.log(3))
    with pytest.raises(ValueError, match="requires_both_classes"):
        _prior_shift(0.5, 1.0)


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
