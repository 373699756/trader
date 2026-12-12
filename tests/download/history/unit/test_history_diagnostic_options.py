from __future__ import annotations

from pathlib import Path

import pytest

from scripts.core.catalog import SelectionArguments
from scripts.core.contracts import DiagnosticResult
from scripts.core.paths import PROJECT_ROOT
from scripts.core.projections import BuildReport
from scripts.download.history.history_sqlite_performance import InspectHistorySpace
from tests.helpers.shared.tool_cli import (
    BuildToolCommands,
    ParseBusinessOptions,
    ParseToolArguments,
    ToolOptionsFixture,
)


def test_preload_context_candidate_requires_and_reaches_only_explicit_preload():
    flag = ["--history-preload-context-candidate", "metrics_reuse"]
    selected = [*SelectionArguments('history-sqlite'), "--history-preload-audit", *flag]
    options = ParseBusinessOptions(ParseToolArguments(selected))
    command = BuildToolCommands(options, python_executable="/python3")[0]
    assert command.argv[command.argv.index("--preload-context-candidate") + 1] == "metrics_reuse"
    assert "--preload-feature-audit" not in command.argv
    with pytest.raises(ValueError, match="history-preload-context-candidate"):
        ParseBusinessOptions(ParseToolArguments([*SelectionArguments('history-sqlite'), *flag]))
    with pytest.raises(SystemExit) as error:
        ParseToolArguments([*SelectionArguments('web'), *flag])
    assert error.value.code == 2


def test_history_resume_probe_routes_sample_bound_without_starting_downloads():
    options = ToolOptionsFixture("history-sqlite", "--history-resume-samples", "8")
    commands = BuildToolCommands(options, python_executable="/python")
    assert len(commands) == 1
    command = commands[0]
    assert command.argv[command.argv.index("--resume-samples") + 1] == "8"
    assert "sync" not in command.argv and "train" not in command.argv
    args = ParseToolArguments([*SelectionArguments('history-sqlite'), "--history-resume-samples", "9"])
    with pytest.raises(ValueError, match="--history-resume-samples"):
        ParseBusinessOptions(args)


def test_preload_timing_defaults_to_three_profiles_and_separates_feature_cpu_probe():
    plain = ParseBusinessOptions(ParseToolArguments([*SelectionArguments('history-sqlite'), "--history-preload-audit"]))
    command = BuildToolCommands(plain, python_executable="/python3")[0]
    assert command.argv[command.argv.index("--preload-profiles") + 1] == "v1,v2,v3"
    assert "--preload-cpu-profile" not in command.argv
    assert "--preload-feature-audit" not in command.argv
    detailed = ParseBusinessOptions(ParseToolArguments([
        *SelectionArguments('history-sqlite'), "--history-preload-audit", "--history-preload-feature-audit",
        "--history-preload-profiles", "v3",
    ]))
    command = BuildToolCommands(detailed, python_executable="/python3")[0]
    assert "--preload-feature-audit" in command.argv
    assert command.argv[command.argv.index("--preload-profiles") + 1] == "v3"


def test_tencent_download_profile_uses_actual_updater_with_bounded_samples():
    options = ToolOptionsFixture("tencent-download", "--download-sizes", "10", "50", "100", "--history-workers", "3")
    commands = BuildToolCommands(options)
    assert len(commands) == 1 and commands[0].name == "tencent_download"
    argv = commands[0].argv
    assert "scripts.download.history.tencent_download" in argv
    offset = argv.index("--sizes")
    assert argv[offset + 1 : offset + 4] == ("10", "50", "100")
    assert argv[argv.index("--workers") + 1] == "3"


def test_history_layout_comparison_requires_explicit_external_baseline(tmp_path):
    args = ParseToolArguments(
        [
            *SelectionArguments('history-write'),
            "--baseline-checkout",
            str(tmp_path),
            "--download-sizes",
            "5000",
        ]
    )
    options = ParseBusinessOptions(args)
    command = BuildToolCommands(options)[0]
    assert command.argv.count("--baseline-checkout") == 1
    assert command.argv[command.argv.index("--baseline-checkout") + 1] == str(tmp_path)
    assert command.argv.count("--comparison-rounds") == 1
    assert command.argv[command.argv.index("--comparison-rounds") + 1] == "5"
    assert command.argv[command.argv.index("--size") + 1] == "5000"
    with pytest.raises(SystemExit) as error:
        ParseToolArguments([*SelectionArguments('snapshot'), "--baseline-checkout", str(tmp_path)])
    assert error.value.code == 2
    with pytest.raises(ValueError, match="1..100"):
        ParseBusinessOptions(ParseToolArguments([*SelectionArguments('history-write'), "--download-sizes", "5000"]))


@pytest.mark.parametrize("source", ("composite", "tencent", "eastmoney"))
def test_history_profile_passes_explicit_source_to_the_bounded_probe(source: str) -> None:
    commands = BuildToolCommands(ToolOptionsFixture("history", "--history-source", source), python_executable="/python")

    assert commands[0].argv[commands[0].argv.index("--source") + 1] == source


def test_history_space_counts_shared_inodes_once_without_cleanup(tmp_path: Path) -> None:
    month = tmp_path
    published = month / "prices_2026.sqlite3"
    published.write_bytes(b"p" * 4096)
    pending = month / ".prices_2026.pending.sqlite3"
    pending.hardlink_to(published)
    seal = month / ".prices_2026.seal.sqlite3"
    seal.hardlink_to(published)
    (tmp_path / "unsafe").symlink_to(month, target_is_directory=True)
    report = InspectHistorySpace(tmp_path)
    assert report["groups"] == {
        "pending": {"files": 1, "logical_bytes": 4096},
        "published": {"files": 1, "logical_bytes": 4096},
        "seal": {"files": 1, "logical_bytes": 4096},
    }
    assert report["unique_allocated_bytes"] == published.stat().st_blocks * 512
    assert report["unsafe_symlinks"] == 1
    assert report["cleanup_performed"] is False
    assert pending.exists() and seal.exists()


def test_baostock_qfq_shadow_profile_is_read_only_and_uses_configured_history_root() -> None:
    options = ToolOptionsFixture("baostock-qfq-shadow", "--history-root", "data/history")
    commands = BuildToolCommands(options, python_executable="/python")

    assert tuple(command.name for command in commands) == ("baostock_qfq_shadow",)
    assert commands[0].argv[:3] == ("/python", str(PROJECT_ROOT / "scripts/tools.py"), "--internal-worker")
    assert commands[0].argv[commands[0].argv.index("--history-root") + 1] == str(options.history_root)


def test_daily_history_capability_projection_keeps_only_the_audit_whitelist() -> None:
    report = BuildReport(
        "history-daily-capability",
        (
            DiagnosticResult(
                "history_daily_capability",
                0,
                8.0,
                {
                    "status": "degraded",
                    "freeze": {"status": "blocked", "efficient_daily_source": None},
                    "baostock_lower_bound": {"minimum_raw_qfq_calls": 10906},
                    "candidates": [
                        {
                            "source": "baostock",
                            "request_scope": "security_range",
                            "market_day_batch": False,
                            "probe_status": "failed",
                            "probe_error": "supplier_call_timeout",
                            "vendor_payload": "must-not-escape",
                        }
                    ],
                    "configuration": {"runtime_config": "/private/path"},
                },
                None,
            ),
        ),
    )

    rendered = str(report)
    assert report["status"] == "degraded"
    assert report["checks"][0]["summary"]["candidates"][0] == {
        "source": "baostock",
        "request_scope": "security_range",
        "market_day_batch": False,
        "market_day_raw": None,
        "adjustment_factor": None,
        "raw_qfq_semantics_observed": None,
        "probe_status": "failed",
        "probe_error": "supplier_call_timeout",
    }
    assert "must-not-escape" not in rendered
    assert "/private/path" not in rendered


def test_qfq_sqlite_profile_audits_the_explicit_database_read_only(tmp_path: Path) -> None:
    database = tmp_path / "daily_window.sqlite3"
    with pytest.raises(SystemExit) as failure:
        ParseToolArguments(list(SelectionArguments("qfq-sqlite")))
    assert failure.value.code == 2
    options = ToolOptionsFixture("qfq-sqlite", "--qfq-database", str(database))
    command = BuildToolCommands(options, python_executable="python3")[0]
    assert command.name == "qfq_sqlite_audit"
    assert "scripts.download.history.qfq_sqlite" in command.argv
    assert command.argv[command.argv.index("--database") + 1] == str(database)
    assert "--rounds" not in command.argv
    assert not database.exists()
