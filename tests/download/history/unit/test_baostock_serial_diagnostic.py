from __future__ import annotations

import pytest

from scripts.core.catalog import SelectionArguments
from scripts.core.contracts import DiagnosticResult
from scripts.core.projections import BuildReport
from scripts.download.history import baostock_concurrency
from tests.helpers.shared.tool_cli import (
    BuildToolCommands,
    ParseBusinessOptions,
    ParseToolArguments,
    ToolOptionsFixture,
)
from trader.download.infra.baostock_session import RateLimitedBaoStockSdk


def test_baostock_concurrency_profile_is_explicitly_non_production() -> None:
    codes = tuple(f"{index:06d}" for index in range(100))
    commands = BuildToolCommands(ToolOptionsFixture("baostock-concurrency", "--codes", *codes), python_executable="/python")

    assert tuple(command.name for command in commands) == ("baostock_concurrency",)
    assert "--sizes" in commands[0].argv
    assert "--codes" in commands[0].argv
    assert commands[0].timeout_seconds >= 1800.0


def test_baostock_concurrency_profile_discovers_universe_for_default_codes() -> None:
    commands = BuildToolCommands(ToolOptionsFixture("baostock-concurrency"), python_executable="/python")

    assert "--discover" in commands[0].argv
    assert "--codes" not in commands[0].argv


def test_serial_rate_experiment_never_starts_parallel_sessions(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[float] = []

    def fake_serial(command: baostock_concurrency.WorkerCommand) -> tuple[baostock_concurrency.CodeResult, ...]:
        calls.append(command.interval_seconds)
        return tuple(baostock_concurrency.CodeResult(True, 1, 1, True, 0, 0, 0, None, 1.0) for _ in command.codes)

    monkeypatch.setattr(baostock_concurrency, "_serial", fake_serial)
    report = baostock_concurrency.RunSerialIntervals(
        ("600001", "600002"),
        (1, 2),
        days=5,
        timeout_seconds=10.0,
        plan=baostock_concurrency.SerialRatePlan((2.0, 1.5)),
    )

    assert calls == [2.0, 2.0, 1.5, 1.5]
    assert report["parallel_sessions"] == 0
    assert report["production_eligible"] is False


def test_public_serial_experiment_forwards_sizes_intervals_rounds_and_wall_timeout() -> None:
    args = ParseToolArguments(
        [
            *SelectionArguments('baostock-concurrency'),
            "--baostock-serial-only",
            "--baostock-intervals",
            "2",
            "1.5",
            "1",
            "--baostock-sizes",
            "10",
            "--baostock-rounds",
            "3",
            "--command-timeout-seconds",
            "400",
            "--history-days",
            "365",
        ]
    )
    options = ParseBusinessOptions(args)
    command = BuildToolCommands(options)[0]
    assert "--serial-only" in command.argv
    assert command.argv[command.argv.index("--intervals") + 1 :] == ("2.0", "1.5", "1.0")
    assert command.argv[command.argv.index("--rounds") + 1] == "3"
    assert command.argv[command.argv.index("--sizes") + 1] == "10"
    assert command.argv[command.argv.index("--days") + 1] == "365"
    assert command.timeout_seconds == 400
    for bad_args in (["--baostock-rounds", "4"], ["--baostock-sizes", "101"], ["--baostock-intervals", "nan"]):
        with pytest.raises(ValueError):
            ParseBusinessOptions(ParseToolArguments([*SelectionArguments('baostock-concurrency'), "--baostock-serial-only", *bad_args]))


class _Rows:
    error_code = "0"
    fields = ["date", "code"]

    def __init__(self, dates: tuple[str, ...], code: str = "sh.600519") -> None:
        self.dates = iter(dates)
        self.current = ""
        self.code = code

    def next(self) -> bool:
        self.current = next(self.dates, "")
        return bool(self.current)

    def get_row_data(self) -> list[str]:
        return [self.current, self.code]


def test_real_sdk_fields_list_is_decoded_and_duplicate_dates_are_rejected() -> None:
    class _Sdk:
        def query_history_k_data_plus(self, code, fields, start_date, end_date, **kwargs):
            return _Rows((start_date, start_date), code)

    assert baostock_concurrency._rows(_Rows(("2026-10-08",))) == [{"date": "2026-10-08", "code": "sh.600519"}]
    result = baostock_concurrency._one(_Sdk(), "600519", days=30)
    assert result.raw_rows == result.qfq_rows == 2
    assert result.ok is False
    assert result.error == "raw_qfq_inconsistent"


def test_serial_probe_reuses_start_spacing_and_stops_after_first_failed_experiment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = [0.0]
    starts: list[float] = []

    class _Sdk:
        __version__ = "fixture"

        def query_history_k_data_plus(self, code, fields, start_date, end_date, **kwargs):
            starts.append(clock[0])
            clock[0] += 0.75
            return _Rows((start_date,), code)

    def sleep(seconds: float) -> None:
        clock[0] += seconds

    monkeypatch.setattr(baostock_concurrency, "_open", _Sdk)
    monkeypatch.setattr(baostock_concurrency, "_close", lambda sdk: None)
    monkeypatch.setattr(
        baostock_concurrency,
        "RateLimitedBaoStockSdk",
        lambda sdk, interval_seconds, activity: RateLimitedBaoStockSdk(
            sdk, interval_seconds=interval_seconds, monotonic=lambda: clock[0], sleep=sleep, activity=activity
        ),
    )
    report = baostock_concurrency.RunSerialIntervals(
        ("600519", "000001"),
        (2,),
        days=30,
        timeout_seconds=15,
        plan=baostock_concurrency.SerialRatePlan((1.5,), 3),
    )
    assert report["status"] == "passed"
    assert starts[:4] == [0, 1.5, 3, 4.5]
    assert len(report["experiments"]) == 3
    calls: list[float] = []

    def failed(command):
        calls.append(command.interval_seconds)
        return (baostock_concurrency.CodeResult(False, 0, 0, False, 0, 1, 0, "supplier_timeout", 0),)

    monkeypatch.setattr(baostock_concurrency, "_serial", failed)
    report = baostock_concurrency.RunSerialIntervals(
        ("600519",),
        (1,),
        days=30,
        timeout_seconds=15,
        plan=baostock_concurrency.SerialRatePlan((2, 1.5, 1), 3),
    )
    assert report["status"] == "failed"
    assert calls == [2]


def test_public_experiment_report_keeps_metrics_and_drops_vendor_payloads() -> None:
    report = BuildReport(
        "baostock-concurrency",
        (
            DiagnosticResult(
                "baostock_concurrency",
                0,
                10,
                {
                    "status": "passed",
                    "parallel_sessions": 0,
                    "rate_semantics": "query_start_to_start",
                    "experiments": [
                        {"sample_size": 10, "success_count": 10, "interval_seconds": 1.5, "raw_payload": "secret"}
                    ],
                },
                None,
            ),
        ),
    )
    check = report["checks"][0]
    assert check["experiments"][0]["interval_seconds"] == 1.5
    assert check["experiments"][0]["success_count"] == 10
    assert "raw_payload" not in check["experiments"][0]
    assert check["production_eligible"] is False


def test_serial_failure_stops_stock_requests_and_counts_login_timeout_once(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []
    monkeypatch.setattr(baostock_concurrency, "_open", lambda: object())
    monkeypatch.setattr(baostock_concurrency, "_close", lambda sdk: None)
    monkeypatch.setattr(baostock_concurrency, "RateLimitedBaoStockSdk", lambda sdk, **kwargs: sdk)

    def fail(sdk, code, *, days, trace=None, window=None):
        calls.append(code)
        return baostock_concurrency.CodeResult(False, 0, 0, False, 1, 0, 0, "network_error", 1)

    monkeypatch.setattr(baostock_concurrency, "_one", fail)
    command = baostock_concurrency.WorkerCommand(("600519", "000001", "300750"), 400, 15, 2)
    results = baostock_concurrency._serial(command)
    assert calls == ["600519"]
    assert [item.error for item in results] == ["network_error", "supplier_batch_stopped", "supplier_batch_stopped"]
    assert sum(item.network_errors for item in results) == 1

    def login_timeout():
        raise TimeoutError("timeout")

    monkeypatch.setattr(baostock_concurrency, "_open", login_timeout)
    results = baostock_concurrency._serial(command)
    assert len(results) == 3
    assert sum(item.timeouts for item in results) == 1


def test_missing_sample_results_cannot_pass_rate_experiment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(baostock_concurrency, "_serial", lambda command: ())
    report = baostock_concurrency.RunSerialIntervals(
        ("600519",), (1,), days=400, timeout_seconds=15, plan=baostock_concurrency.SerialRatePlan((2, 1.5), 3)
    )
    assert report["status"] == "failed"
    assert len(report["experiments"]) == 1
    assert report["experiments"][0]["failure_count"] == 1
    assert report["experiments"][0]["error_categories"] == ["sample_count_mismatch"]


@pytest.mark.parametrize("invalid_date", ["", "2026-13-01", "2099-01-01"])
def test_invalid_paired_dates_do_not_pass_rate_experiment(monkeypatch: pytest.MonkeyPatch, invalid_date: str) -> None:
    monkeypatch.setattr(baostock_concurrency, "_query_one", lambda *args, **kwargs: [{"date": invalid_date}])
    assert baostock_concurrency._one(object(), "600519", days=400).ok is False
