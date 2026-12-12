from __future__ import annotations

from scripts.core.contracts import DiagnosticResult
from scripts.core.paths import PROJECT_ROOT
from scripts.core.projections import BuildReport
from tests.helpers.shared.tool_cli import BuildToolCommands, ToolOptionsFixture


def test_research_profile_runs_only_research_readiness_probe() -> None:
    commands = BuildToolCommands(ToolOptionsFixture("research"), python_executable="/python")

    assert tuple(command.name for command in commands) == ("research_readiness",)
    assert commands[0].argv == (
        "/python",
        "-m",
        "trader.entrypoints.cli",
        "--config",
        str(PROJECT_ROOT / "config/runtime.json"),
        "research-status",
    )


def test_research_status_projects_target_selection_separately_from_previous_research() -> None:
    report = BuildReport(
        "research",
        (
            DiagnosticResult(
                "research_readiness",
                0,
                4.0,
                {
                    "history_archive": {
                        "state": "invalid",
                        "snapshot_hash": "a" * 64,
                        "calendar_sessions": 2000,
                        "universe_count": 5453,
                        "partition_count": 100,
                        "data_cutoff": "2026-09-10",
                        "label_cutoff": "2026-09-09",
                        "reason": "history_snapshot_partition_invalid",
                        "production_authority": False,
                        "point_in_time_parity": False,
                    },
                    "tomorrow_research": {
                        "status": "blocked",
                        "next_stage": "resource_probe",
                        "input_prerequisite_status": "blocked",
                        "input_blockers": ["tomorrow_h1_historical_data_insufficient"],
                        "production_blockers": ["daily_close_proxy_not_validated"],
                        "production_readiness": "production_adaptation_blocked",
                        "production_authority": False,
                    },
                    "production_authority": False,
                    "recorded_trade_dates": ["2026-08-21", "2026-08-20"],
                    "blockers": ["target_selection_external_validation_required"],
                    "target_selection": {
                        "research_identity": "eleven_layer_full_population",
                        "status": "external_validation_required",
                        "strategies": ["tomorrow", "d25"],
                        "population": "full_eligible_population",
                        "validation_command": "research-selection",
                        "blockers": ["target_selection_external_validation_required"],
                        "production_authority": False,
                    },
                },
                None,
            ),
        ),
    )

    assert report["status"] == "failed"
    summary = report["checks"][0]["summary"]
    assert summary["history_archive"] == {
        "state": "invalid",
        "snapshot_hash": "a" * 64,
        "calendar_sessions": 2000,
        "universe_count": 5453,
        "partition_count": 100,
        "data_cutoff": "2026-09-10",
        "label_cutoff": "2026-09-09",
        "reason": "history_snapshot_partition_invalid",
        "production_authority": False,
        "point_in_time_parity": False,
    }
    assert summary["v3"] == {
        "status": "blocked",
        "next_stage": "resource_probe",
        "input_prerequisite_status": "blocked",
        "input_blockers": ["tomorrow_h1_historical_data_insufficient"],
        "production_blockers": ["daily_close_proxy_not_validated"],
        "production_readiness": "production_adaptation_blocked",
        "production_authority": False,
    }
    assert summary["production_authority"] is False
    assert summary["target_selection"]["research_identity"] == "eleven_layer_full_population"
    assert summary["target_selection"]["strategies"] == ["tomorrow", "d25"]
    assert report["findings"][0]["code"] == "target_selection_external_validation_required"
    assert "2026-08-20" not in str(report["checks"][0])


def test_research_status_projection_rejects_unsupported_schema() -> None:
    report = BuildReport(
        "research",
        (
            DiagnosticResult(
                "research_readiness",
                0,
                1.0,
                { "research_state": "historical_collecting"},
                None,
            ),
        ),
    )

    assert report["status"] == "failed"
    assert report["findings"][0]["code"] == "research_status_shape_invalid"
