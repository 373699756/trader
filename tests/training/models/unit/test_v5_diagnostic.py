"""The opt-in V5 probe requires an explicit external output directory."""

from tests.helpers.shared.tool_cli import BuildToolCommands, ParseBusinessOptions, ParseToolArguments

from scripts.core.catalog import SelectionArguments

from pathlib import Path

import pytest



def test_v5_probe_requires_explicit_external_directory(tmp_path: Path):
    with pytest.raises(ValueError, match="v5-training requires"):
        ParseBusinessOptions(ParseToolArguments([*SelectionArguments('v5-training')]))
    options = ParseBusinessOptions(
        ParseToolArguments([*SelectionArguments('v5-training'), "--v5-probe-directory", str(tmp_path / "probe")])
    )
    assert options.v5_probe_directory == tmp_path / "probe"
    assert options.action_identity == "v5-training"


def test_v5_window_comparison_uses_only_real_probe_with_new_directory(tmp_path: Path):
    args = [*SelectionArguments("v5-training"), "--v5-window-comparison"]
    with pytest.raises(ValueError, match="requires real history"):
        ParseBusinessOptions(ParseToolArguments([*args, "--v5-kernel-probe"]))
    with pytest.raises(ValueError, match="v5-training requires"):
        ParseBusinessOptions(ParseToolArguments(args))
    output = tmp_path / "probe"
    options = ParseBusinessOptions(ParseToolArguments([*args, "--v5-probe-directory", str(output)]))
    command, = BuildToolCommands(options)
    assert "--window-comparison" in command.argv and "--history-root" in command.argv
    assert command.argv[command.argv.index("--work-root") + 1] == str(output)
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
