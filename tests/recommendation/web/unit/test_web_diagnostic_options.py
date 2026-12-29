from __future__ import annotations

from datetime import datetime, timedelta

import pytest

from scripts.core.catalog import SelectionArguments
from scripts.recommendation.web.browser_refresh import _budget_result, _publish_freeze_replacement, _seed
from tests.helpers.shared.tool_cli import (
    BuildToolCommands,
    ParseBusinessOptions,
    ParseToolArguments,
    ToolOptionsFixture,
)
from trader.recommendation.application.pipeline.freeze_publish.event_stream import UnifiedFreezeEventStream
from trader.recommendation.application.pipeline.freeze_publish.snapshot_publisher import UnifiedFreezeIndex
from trader.recommendation.application.runtime.schedule import SHANGHAI
from trader.recommendation.domain.publication.models import Strategy


@pytest.mark.parametrize("profile", ("v1", "v2", "v3", "v5"))
def test_runtime_profile_selection_reaches_each_read_only_web_probe(profile):
    options = ParseBusinessOptions(ParseToolArguments([*SelectionArguments('web'), "--scoring-profile", profile]))
    commands = BuildToolCommands(options, python_executable="/python")
    assert tuple(command.name for command in commands) == (f"web_health:{profile}",)
    assert commands[0].argv[-2:] == ("--profile", profile)


def test_browser_parser_rejects_unrelated_scoring_profile() -> None:
    with pytest.raises(SystemExit) as error:
        ParseToolArguments([*SelectionArguments("browser"), "--scoring-profile", "v1,v2,v3,v5"])
    assert error.value.code == 2


def test_web_parser_rejects_unrelated_performance_replay() -> None:
    with pytest.raises(SystemExit) as error:
        ParseToolArguments([*SelectionArguments('web'), "--performance-replay-ticks", "2"])
    assert error.value.code == 2


def test_browser_diagnostic_seed_matches_the_current_freeze_item_contract() -> None:
    index = UnifiedFreezeIndex()
    observed_at = datetime(2026, 8, 24, 13, 5, tzinfo=SHANGHAI)

    _seed(index, Strategy.TOMORROW, observed_at, "600002")

    current = index.snapshot(Strategy.TOMORROW).current
    assert current is not None
    assert current.items[0].board.value == "main"
    assert current.items[0].selection_rank == 1


@pytest.mark.parametrize("strategy", [Strategy.TOMORROW, Strategy.D25])
def test_browser_updates_publish_each_new_snapshot_once(strategy: Strategy) -> None:
    index = UnifiedFreezeIndex()
    events = UnifiedFreezeEventStream()
    start = datetime(2026, 8, 24, 13, 5, tzinfo=SHANGHAI)
    _seed(index, strategy, start, "600002")
    for number in range(1, 4):
        version, elapsed, price = _publish_freeze_replacement(index, events, strategy, start + timedelta(seconds=number))
        current = index.snapshot(strategy).current
        assert current is not None and current.version == version
        assert events.last_sequence() == number
        assert price == f"10.0{number}" and elapsed >= 0
    assert _budget_result([], 100)["passed"] is False
    assert _budget_result([100.0], 100)["passed"] is True
    assert _budget_result([100.04], 100)["passed"] is False


def test_web_selection_never_adds_supplier_probes() -> None:
    commands = BuildToolCommands(ToolOptionsFixture("web"), python_executable="/python3")
    assert tuple(command.name for command in commands) == ("web_health",)
    assert all("sync" not in command.argv and "train" not in command.argv for command in commands)
