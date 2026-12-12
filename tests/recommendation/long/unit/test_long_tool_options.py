"""Check the Long watchlist configuration and worker limit."""

from __future__ import annotations

from pathlib import Path

import pytest

from scripts.recommendation.long.cli import BuildParser as BuildLongParser
from scripts.recommendation.long.cli import ParseOptions as ParseLongOptions
from scripts.recommendation.long.commands import BuildCommands as BuildLongCommands


def test_long_strategy_configuration_and_worker_limit_reach_the_existing_owner(tmp_path: Path) -> None:
    strategy = tmp_path / "strategy.json"
    database = tmp_path / "published-company.sqlite3"
    options = ParseLongOptions(BuildLongParser("long-watchlist").parse_args([
        "--strategy", str(strategy), "--workers", "3", "--company-evidence-database", str(database),
    ]))
    assert options.strategy_config == strategy and options.workers == 3
    command, = BuildLongCommands(options, python_executable="/python3")
    index = command.argv.index("--strategy")
    assert command.argv[index:index + 4] == ("--strategy", str(strategy), "--workers", "3")
    assert command.timeout_seconds == 180 and not tuple(tmp_path.iterdir())


@pytest.mark.parametrize("workers", (0, 9))
def test_long_rejects_workers_outside_the_existing_budget(workers: int) -> None:
    with pytest.raises(ValueError, match="workers must be 1..8"):
        ParseLongOptions(BuildLongParser("long-watchlist").parse_args(["--workers", str(workers)]))
