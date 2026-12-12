from __future__ import annotations

import pytest

from scripts.core.catalog import SelectionArguments
from scripts.core.paths import PROJECT_ROOT
from tests.helpers.shared.tool_cli import (
    BuildToolCommands,
    ParseBusinessOptions,
    ParseToolArguments,
    ToolOptionsFixture,
)


def test_removed_index_experiment_is_rejected_before_execution(capsys):
    with pytest.raises(SystemExit) as failure:
        ParseToolArguments(["--profile", "history-indexes"])
    assert failure.value.code == 2
    assert "business module action" in capsys.readouterr().err


@pytest.mark.parametrize("profile", ("snapshot", "research", "web", "browser-live", "performance", "browser"))
def test_removed_both_alias_is_rejected_before_execution(profile) -> None:
    with pytest.raises(SystemExit) as error:
        ParseToolArguments([*SelectionArguments(profile), "--scoring-profile", "both"])
    assert error.value.code == 2


def test_removed_composite_identities_cannot_start_unselected_probes() -> None:
    from scripts.core.catalog import ToolByIdentity
    for identity in ("full", "live", "sources", "runtime", "local"):
        with pytest.raises(ValueError, match="unknown tool identity"):
            ToolByIdentity(identity)


@pytest.mark.parametrize(
    ("profile", "expected"),
    [
        ("web", "web_health"),
        ("history", "history_sources"),
        ("security-master", "exchange_security_master"),
        ("tencent", "tencent_quotes"),
        ("tencent-transport", "tencent_transport"),
        ("tushare", "tushare_daily"),
        ("history-daily-capability", "history_daily_capability"),
        ("baostock-concurrency", "baostock_concurrency"),
        ("baostock-qfq-shadow", "baostock_qfq_shadow"),
        ("qfq-sqlite", "qfq_sqlite_audit"),
        ("history-sqlite", "history_sqlite_performance"),
        ("history-source-compare", "history_source_compare"),
        ("research-source-compare", "research_source_compare"),
        ("history-space", "history_space"),
        ("history-industry", "history_industry"),
        ("research", "research_readiness"),
        ("long-watchlist", "long_watchlist_admission"),
        ("browser", "browser_refresh"),
        ("browser-live", "browser_live"),
        ("performance", "production_performance:v1,v2,v3,v5"),
    ],
)
def test_single_check_profiles_preserve_targeted_gate_execution(profile: str, expected: str) -> None:
    if profile == "history-industry":
        options = ParseBusinessOptions(ParseToolArguments([
            *SelectionArguments(profile),
            "--official-announcements", "https://www.capco.org.cn/dataFile/zsxfb/hyfl/hyfljg/fixture.js",
            "--industry-work-root", "/tmp/industry-fixture",
        ]))
    elif profile == "qfq-sqlite":
        options = ToolOptionsFixture(profile, "--qfq-database", "data/daily_window.sqlite3")
    else:
        options = ToolOptionsFixture(profile)
    commands = BuildToolCommands(options, python_executable="/python")

    assert tuple(command.name for command in commands) == (expected,)
    if "--internal-worker" in commands[0].argv:
        assert commands[0].argv[:3] == ("/python", str(PROJECT_ROOT / "scripts/tools.py"), "--internal-worker")
    else:
        assert commands[0].argv[:2] == ("/python", "-m")
