from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest

from scripts.core.catalog import SelectionArguments
from scripts.core.contracts import DiagnosticResult
from scripts.core.execution import RunDiagnostics
from scripts.core.paths import PROJECT_ROOT
from scripts.core.projections import BuildReport, NormalizeActionResult, ResultStatus
from tests.helpers.shared.tool_cli import (
    BuildToolCommands,
    ParseBusinessOptions,
    ParseToolArguments,
    ToolOptionsFixture,
)


@pytest.mark.parametrize("profile", ("v1", "v2", "v3", "v5"))
def test_local_selected_profile_selects_only_offline_business_checks(profile):
    commands = BuildToolCommands(ToolOptionsFixture("snapshot", "--scoring-profile", profile), python_executable="/python")
    assert tuple(command.name for command in commands) == (
        f"configuration:{profile}",
        "training_reminder",
        f"research_readiness:{profile}",
        f"production_performance:{profile}",
    )
    assert all("--profile" in command.argv for command in commands if command.name != "training_reminder")
    assert all(
        not any(part in command.argv for part in ("serve", "sync", "train", "trader.entrypoints.server"))
        for command in commands
    )


@pytest.mark.parametrize("selection", ("v1,v2,v3,v5", "v5,v3,v1,v2"))
def test_performance_four_profiles_share_one_child_command(selection: str) -> None:
    options = ParseBusinessOptions(ParseToolArguments([*SelectionArguments('performance'), "--scoring-profile", selection]))
    commands = BuildToolCommands(options, python_executable="/python")

    assert options.scoring_profile == "v1,v2,v3,v5"
    assert len(commands) == 1
    assert commands[0].name == "production_performance:v1,v2,v3,v5"
    assert commands[0].argv[:3] == ("/python", "-m", "trader.entrypoints.performance")
    assert commands[0].argv[-2:] == ("--profile", "v1,v2,v3,v5")


@pytest.mark.parametrize("profile", ("snapshot", "research", "web"))
def test_four_profiles_are_rejected_outside_the_performance_diagnostic(profile: str) -> None:
    with pytest.raises(ValueError, match="only available for performance"):
        ParseBusinessOptions(ParseToolArguments([*SelectionArguments(profile), "--scoring-profile", "v1,v2,v3,v5"]))


@pytest.mark.parametrize("selection", ("v1,v5", "v1,v2,v3,v3", "v1,v2,v3,v9", "v1,"))
def test_performance_rejects_partial_duplicate_or_invalid_profile_selections(selection: str) -> None:
    with pytest.raises(SystemExit) as error:
        ParseToolArguments([*SelectionArguments('performance'), "--scoring-profile", selection])
    assert error.value.code == 2


def test_continuous_performance_option_reaches_the_existing_child_and_report():
    options = ParseBusinessOptions(
        ParseToolArguments(
            [
                *SelectionArguments('performance'),
                "--scoring-profile",
                "v3",
                "--performance-replay-ticks",
                "100",
                "--performance-replay-rows",
                "120",
            ]
        )
    )
    command = BuildToolCommands(options, python_executable="/python")[0]
    position = command.argv.index("--replay-ticks")
    assert command.argv[position + 1] == "100"
    assert command.argv[command.argv.index("--replay-rows") + 1] == "120"
    result = DiagnosticResult(
        command.name,
        0,
        1.0,
        {
            "status": "passed",
            "continuous_pipeline": {"contract": "fixture-replay", "cold": {"wall_ms": 2}},
        },
        None,
    )
    report = BuildReport("performance", (result,))
    assert report["checks"][0]["summary"]["continuous_pipeline"]["contract"] == "fixture-replay"


def test_raw_factor_candidate_reaches_only_explicit_continuous_performance():
    selected = [*SelectionArguments('performance'), "--performance-replay-ticks", "1"]
    options = ParseBusinessOptions(ParseToolArguments(selected))
    assert options.performance_factor_candidate == "baseline"
    candidate = ["--performance-factor-candidate", "raw_factor_reuse"]
    options = ParseBusinessOptions(ParseToolArguments([*selected, *candidate]))
    command = BuildToolCommands(options, python_executable="/python")[0]
    assert command.argv[command.argv.index("--factor-candidate") + 1] == "raw_factor_reuse"
    with pytest.raises(ValueError, match="performance-factor-candidate"):
        ParseBusinessOptions(ParseToolArguments([*SelectionArguments('performance'), *candidate]))
    with pytest.raises(SystemExit) as error:
        ParseToolArguments([*SelectionArguments('web'), *candidate])
    assert error.value.code == 2


@pytest.mark.parametrize("candidate", ("prepared_reuse", "v5_industry_parallel", "combined"))
def test_scoring_candidates_are_explicit_and_reach_only_continuous_performance(candidate):
    selected = [*SelectionArguments('performance'), "--performance-replay-ticks", "1"]
    flag = ["--performance-scoring-candidate", candidate]
    options = ParseBusinessOptions(ParseToolArguments([*selected, *flag]))
    command = BuildToolCommands(options, python_executable="/python3")[0]
    assert command.argv[command.argv.index("--scoring-candidate") + 1] == candidate
    with pytest.raises(ValueError, match="performance-scoring-candidate"):
        ParseBusinessOptions(ParseToolArguments([*SelectionArguments('performance'), *flag]))
    with pytest.raises(SystemExit) as error:
        ParseToolArguments([*SelectionArguments('web'), *flag])
    assert error.value.code == 2


@pytest.mark.parametrize(
    "arguments",
    (
        [*SelectionArguments('performance'), "--performance-replay-ticks", "1001"],
        [*SelectionArguments('performance'), "--performance-replay-ticks", "-1"],
        [*SelectionArguments('performance'), "--performance-replay-rows", "120"],
    ),
)
def test_continuous_performance_option_rejects_wrong_profile_and_unbounded_runs(arguments):
    with pytest.raises(ValueError, match="performance-replay-"):
        ParseBusinessOptions(ParseToolArguments(arguments))


def test_only_the_performance_diagnostic_defaults_to_four_profiles() -> None:
    performance = BuildToolCommands(ToolOptionsFixture("performance"), python_executable="/python")
    local = BuildToolCommands(ToolOptionsFixture("snapshot"), python_executable="/python")

    assert len(performance) == 1
    assert performance[0].argv[-2:] == ("--profile", "v1,v2,v3,v5")
    local_performance = next(command for command in local if command.name == "production_performance")
    assert "--profile" not in local_performance.argv


def test_four_profile_performance_report_retains_shared_process_and_model_evidence() -> None:
    evidence = {
        "workload": {"profiles": ["v1", "v2", "v3", "v5"], "model_heads": 8, "execution_mode": "same_process"},
        "identity": {"source_hash": "source", "profiles": {"v5": {"model_hash": "model"}}},
        "network_calls": 0,
        "model_workload": {"unchanged": {"predictor_calls": 8, "elapsed_ms": 12}},
        "profile_results": {"v5": {"status": "passed", "head_count": 2}},
        "measurements": {"quote_to_draft": {"p95_ms": 12}},
        "memory": {"peak_rss_bytes": 1024},
        "failures": [],
    }
    report = BuildReport(
        "performance",
        (
            DiagnosticResult(
                "production_performance:v1,v2,v3,v5", 0, 12.0, {"passed": True, **evidence, "private": "omit"}, None
            ),
        ),
    )

    assert report["status"] == "passed"
    assert report["checks"][0]["summary"] == evidence


def test_local_invalid_configuration_skips_dependents():
    commands = BuildToolCommands(ToolOptionsFixture("snapshot", "--scoring-profile", "v2"), python_executable="/python")
    called = []

    def runner(command):
        called.append(command.name)
        return DiagnosticResult(command.name, 2, 0.0, {"status": "failed"}, None)

    report = RunDiagnostics("snapshot", commands, runner=runner)
    assert called == ["configuration:v2"]
    skipped = [item for item in report["checks"] if not item["name"].startswith("configuration")]
    assert len(skipped) == 3
    assert all(item["executed"] is False and item["reason"] == "dependency_invalid" for item in skipped)


def test_local_research_insufficiency_is_degraded_but_specialist_stays_strict():
    result = DiagnosticResult(
        "research_readiness",
        0,
        0.0,
        {
            "production_authority": False,
            "history_archive": {
                "state": "unavailable",
                "reason": "history_snapshot_unavailable",
                "calendar_sessions": 0,
                "universe_count": 0,
                "partition_count": 0,
                "production_authority": False,
                "point_in_time_parity": False,
            },
            "tomorrow_research": {
                "status": "blocked",
                "production_readiness": "production_adaptation_blocked",
                "production_authority": False,
                "input_blockers": ["tomorrow_h1_historical_data_insufficient"],
                "production_blockers": ["production_adaptation_blocked"],
            },
        },
        None,
    )
    assert BuildReport("snapshot", (result,))["status"] == "degraded"
    assert BuildReport("research", (result,))["status"] == "failed"
    normalized = NormalizeActionResult("snapshot", result)
    assert NormalizeActionResult("snapshot", normalized) == normalized
    assert ResultStatus(normalized) == "degraded"
    explicit_failure = replace(result, return_code=1, payload=dict(result.payload or {}, status="failed"))
    assert ResultStatus(NormalizeActionResult("snapshot", explicit_failure)) == "degraded"


def test_cpu_profile_keeps_the_selected_diagnostic_and_external_output(tmp_path: Path) -> None:
    args = ParseToolArguments([*SelectionArguments('market-factor-compare'), "--cpu-profile-dir", str(tmp_path)])
    options = ParseBusinessOptions(args)
    command = BuildToolCommands(options, python_executable="python3")[0]

    assert command.name == "market_factor_compare"
    assert command.argv[:3] == ("python3", str(PROJECT_ROOT / "scripts/tools.py"), "--internal-worker")
    assert command.argv[-2:] == ("--cpu-profile-dir", str(tmp_path))
    with pytest.raises(ValueError, match="outside"):
        ParseBusinessOptions(
            ParseToolArguments(
                [*SelectionArguments('market-factor-compare'), "--cpu-profile-dir", str(Path.cwd() / "profiles")]
            )
        )


def test_continuous_cpu_trace_modes_reach_child_and_reject_unbounded_capture(tmp_path):
    arguments = [
        *SelectionArguments('performance'),
        "--scoring-profile",
        "v2",
        "--performance-replay-ticks",
        "1",
        "--cpu-profile-dir",
        str(tmp_path),
        "--cpu-profile-mode",
        "gc",
    ]
    options = ParseBusinessOptions(ParseToolArguments(arguments))
    command = BuildToolCommands(options, python_executable="python3")[0]
    assert command.argv[command.argv.index("--cpu-profile-dir") + 1] == str(tmp_path)
    assert command.argv[command.argv.index("--cpu-profile-mode") + 1] == "gc"
    arguments[arguments.index("--performance-replay-ticks") + 1] = "2"
    with pytest.raises(ValueError, match="replay-ticks 1"):
        ParseBusinessOptions(ParseToolArguments(arguments))


def test_model_steady_only_routes_to_existing_performance_owner():
    options = ParseBusinessOptions(ParseToolArguments([*SelectionArguments('performance'), "--performance-steady-only"]))
    command = BuildToolCommands(options, python_executable="python3")[0]
    assert "--steady-only" in command.argv
    with pytest.raises(SystemExit) as error:
        ParseToolArguments([*SelectionArguments('web'), "--performance-steady-only"])
    assert error.value.code == 2
    with pytest.raises(ValueError, match="steady-only"):
        ParseBusinessOptions(ParseToolArguments([*SelectionArguments('performance'), "--performance-steady-only", "--performance-replay-ticks", "1"]))
