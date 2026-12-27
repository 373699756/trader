from __future__ import annotations

from functools import cache
from pathlib import Path
from typing import TYPE_CHECKING, Protocol, cast

import pytest
from xdist import is_xdist_worker

if TYPE_CHECKING:
    from _pytest.terminal import TerminalReporter
    from xdist.workermanage import WorkerController

pytest_plugins = ("tests.helpers.recommendation.domain_fixtures",)

_TEST_DIRECTORY_MARKERS = frozenset({"unit", "component", "integration", "contract", "performance", "js"})
_BUSINESS_DIRECTORY_MARKERS = {
    "download": "history",
    "training": "train",
    "recommendation": "recommendation",
    "http_api": "recommendation",
    "web": "recommendation",
    "infra": "crosscut",
    "system": "crosscut",
    "tooling": "crosscut",
}
_SLOW_CATEGORIES = frozenset(
    {"slow_history", "slow_migration", "slow_runtime", "slow_supplier", "slow_static", "slow_training"}
)
_FORMAT_TOOLS_DESELECTED = pytest.StashKey[set[str]]()
_FORMAT_TOOLS_OUTPUT = "trader_format_tools_deselected"


class _XdistWorkerConfig(Protocol):
    workeroutput: dict[str, object]


def pytest_addoption(parser: pytest.Parser) -> None:
    group = parser.getgroup("Trader test authorization")
    group.addoption(
        "--run-format-tools",
        action="store_true",
        default=False,
        help="Run format_tools tests only after explicit authorization to execute formatting tools.",
    )


@cache
def _directory_markers(path: Path) -> tuple[str, str]:
    relative = path.relative_to(Path(__file__).parent)
    category = relative.parts[2] if len(relative.parts) >= 4 else ""
    if category not in _TEST_DIRECTORY_MARKERS or relative.parts[1] in _TEST_DIRECTORY_MARKERS:
        raise pytest.UsageError(f"Test has no registered test category: tests/{relative}")
    owner = _BUSINESS_DIRECTORY_MARKERS.get(relative.parts[0])
    if owner is None:
        raise pytest.UsageError(f"Test has no registered business owner: tests/{relative}")
    return category, owner


@pytest.hookimpl(tryfirst=True)
def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    excluded: list[pytest.Item] = []
    selected: list[pytest.Item] = []
    run_format_tools = config.getoption("run_format_tools")
    for item in items:
        category, owner = _directory_markers(item.path)
        markers = {marker.name for marker in item.iter_markers()}
        item.add_marker(category)
        item.add_marker(owner)
        if category == "performance" or not _SLOW_CATEGORIES.isdisjoint(markers):
            item.add_marker("slow")
        if "format_tools" in markers and not run_format_tools:
            excluded.append(item)
        else:
            selected.append(item)
    if excluded:
        config.stash.setdefault(_FORMAT_TOOLS_DESELECTED, set()).update(item.nodeid for item in excluded)
        config.hook.pytest_deselected(items=excluded)
        items[:] = selected


def pytest_sessionfinish(session: pytest.Session) -> None:
    if is_xdist_worker(session):
        worker_config = cast(_XdistWorkerConfig, session.config)
        excluded_nodeids: set[str] = session.config.stash.get(_FORMAT_TOOLS_DESELECTED, set())
        worker_config.workeroutput[_FORMAT_TOOLS_OUTPUT] = sorted(excluded_nodeids)


@pytest.hookimpl(optionalhook=True)
def pytest_testnodedown(node: WorkerController, error: object) -> None:
    if error is not None:
        return
    excluded = node.workeroutput.get(_FORMAT_TOOLS_OUTPUT, ())
    if not isinstance(excluded, (list, tuple)) or not all(isinstance(nodeid, str) for nodeid in excluded):
        raise pytest.UsageError("Invalid format_tools deselection report from pytest worker")
    node.config.stash.setdefault(_FORMAT_TOOLS_DESELECTED, set()).update(excluded)


def pytest_terminal_summary(terminalreporter: TerminalReporter, config: pytest.Config) -> None:
    count = len(config.stash.get(_FORMAT_TOOLS_DESELECTED, set()))
    if count:
        terminalreporter.write_line(
            f"{count} format_tools deselected: explicit --run-format-tools required; "
            "format-tool release checks were not run."
        )
