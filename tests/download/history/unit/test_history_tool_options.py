"""Check history capability, write and supplier control options."""

import pytest

from scripts.download.history import cli as history_cli
from scripts.download.history import commands as history_commands
from tests.helpers.shared.tool_cli import CommandValue


def _history(identity, arguments):
    options = history_cli.ParseOptions(history_cli.BuildParser(identity).parse_args(arguments))
    command, = history_commands.BuildCommands(options)
    return command


def test_daily_capability_preserves_defaults_and_forwards_explicit_controls():
    default = _history("history-daily-capability", [])
    assert [CommandValue(default, flag) for flag in ("--universe-size", "--code", "--days", "--timeout-seconds")] == [
        "5453", "600519", "120", "8.0",
    ]
    selected = _history("history-daily-capability", [
        "--universe-size", "6000", "--code", "000001", "--days", "90", "--timeout-seconds", "12",
    ])
    assert [CommandValue(selected, flag) for flag in ("--universe-size", "--code", "--days", "--timeout-seconds")] == [
        "6000", "000001", "90", "12.0",
    ]


@pytest.mark.parametrize(
    "arguments",
    (
        ("--universe-size", "0"),
        ("--code", "bad"),
        ("--days", "0"),
        ("--days", "801"),
        ("--timeout-seconds", "0"),
        ("--timeout-seconds", "nan"),
    ),
)
def test_daily_capability_rejects_invalid_controls(arguments):
    with pytest.raises(ValueError):
        _history("history-daily-capability", list(arguments))


@pytest.mark.parametrize("identity", ("history", "baostock-concurrency", "history-source-compare", "history-write"))
def test_history_downloads_reject_oversized_windows(identity):
    with pytest.raises(ValueError, match="800"):
        _history(identity, ["--history-days", "801"])


def test_history_write_preserves_public_workload_defaults_and_forwards_flush_pair():
    default = _history("history-write", [])
    assert CommandValue(default, "--size") == "10" and CommandValue(default, "--sessions") == "61"
    assert "--flush-codes" not in default.argv and "--comparison-rounds" not in default.argv
    selected = _history("history-write", ["--flush-codes", "8", "--flush-cells", "512"])
    assert CommandValue(selected, "--flush-codes") == "8" and CommandValue(selected, "--flush-cells") == "512"


def test_history_comparison_rounds_require_and_reach_the_baseline_mode(tmp_path):
    command = _history("history-write", ["--baseline-checkout", str(tmp_path / "baseline"), "--comparison-rounds", "7"])
    assert CommandValue(command, "--comparison-rounds") == "7"
    assert not (tmp_path / "baseline").exists()


@pytest.mark.parametrize(
    "arguments",
    (
        ("--comparison-rounds", "5"),
        ("--flush-codes", "8"),
        ("--flush-cells", "512"),
        ("--flush-codes", "0", "--flush-cells", "512"),
        ("--flush-codes", "65", "--flush-cells", "512"),
        ("--flush-codes", "8", "--flush-cells", "32769"),
    ),
)
def test_history_write_rejects_incomplete_or_ineffective_controls(arguments):
    with pytest.raises(ValueError):
        _history("history-write", list(arguments))


def test_flush_controls_cannot_be_lost_in_comparison_or_published_replay(tmp_path):
    for arguments in (
        ["--baseline-checkout", str(tmp_path / "baseline")],
        ["--history-publication-profile", "--history-root", str(tmp_path / "history")],
    ):
        with pytest.raises(ValueError, match="synthetic history writer"):
            _history("history-write", [*arguments, "--flush-codes", "8", "--flush-cells", "512"])


def test_parallel_baostock_interval_is_forwarded_and_serial_mode_is_separate():
    default = _history("baostock-concurrency", [])
    assert CommandValue(default, "--interval-seconds") == "2.0"
    selected = _history("baostock-concurrency", ["--interval-seconds", "3.5"])
    assert CommandValue(selected, "--interval-seconds") == "3.5"
    serial = _history("baostock-concurrency", ["--baostock-serial-only"])
    assert "--interval-seconds" not in serial.argv and "--intervals" in serial.argv
    with pytest.raises(SystemExit):
        history_cli.BuildParser("baostock-concurrency").parse_args(["--baostock-serial-only", "--interval-seconds", "2"])
    for interval in ("1.9", "nan", "inf"):
        with pytest.raises(ValueError, match="at least two"):
            _history("baostock-concurrency", ["--interval-seconds", interval])
