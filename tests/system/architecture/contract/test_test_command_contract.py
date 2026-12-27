from __future__ import annotations

import shlex
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import cast

import pytest

from tests import conftest as test_configuration

ROOT = Path(__file__).resolve().parents[4]
MAKEFILE = ROOT / "Makefile"
_BUSINESS_OWNERS = {
    "download": "history",
    "training": "train",
    "recommendation": "recommendation",
    "http_api": "recommendation",
    "web": "recommendation",
    "infra": "crosscut",
    "system": "crosscut",
    "tooling": "crosscut",
}
_TEST_CATEGORIES = frozenset({"unit", "component", "contract", "integration", "performance", "js"})


def test_makefile_is_the_single_test_command_source() -> None:
    makefile = MAKEFILE.read_text(encoding="utf-8")
    assert not (ROOT / "scripts" / "test.sh").exists()
    assert "scripts/test.sh" not in makefile
    assert "test: test-fast" in makefile.splitlines()


def _pytest_command(target: str, workers: str = "4", distribution: str = "loadgroup") -> list[str]:
    result = subprocess.run(
        [
            "make", "--no-print-directory", "-n", target, "PYTHON=python3",
            f"PYTEST_WORKERS={workers}", f"PYTEST_DISTRIBUTION={distribution}",
        ],
        cwd=ROOT,
        check=True,
        capture_output=True,
        text=True,
        timeout=10,
    )
    return shlex.split(result.stdout)


@pytest.mark.parametrize(
    ("target", "arguments"),
    (
        ("test", ("tests", "-m", "not slow")),
        ("test-fast", ("tests", "-m", "not slow")),
        ("test-full", ("tests",)),
        ("test-train", ("tests/training",)),
        ("test-history", ("tests/download",)),
        ("test-recommendation", ("tests/recommendation", "tests/http_api", "tests/web")),
        ("test-recommendation-runtime", ("tests/recommendation", "tests/infra", "-m", "slow_runtime")),
        ("test-recommendation-suppliers", ("tests/recommendation", "tests/infra", "-m", "slow_supplier")),
        ("test-static-contracts", ("tests/system", "-m", "contract")),
        ("test-unit", ("tests", "-m", "unit")),
        ("test-component", ("tests", "-m", "component")),
        ("test-contract", ("tests", "-m", "contract")),
        ("test-integration", ("tests", "-m", "integration")),
    ),
)
def test_each_target_runs_only_its_authorized_pytest_selection(target: str, arguments: tuple[str, ...]) -> None:
    assert _pytest_command(target) == ["python3", "-m", "pytest", "-q", "-n", "4", "--dist", "loadgroup", *arguments]


def test_static_contract_target_keeps_architecture_and_io_gates_selected() -> None:
    recipe = MAKEFILE.read_text(encoding="utf-8").partition("test-static-contracts:\n")[2].split("\n\n", 1)[0]
    assert 'tests/system -m "contract"' in recipe
    for name in (
        "test_architecture.py", "test_business_boundaries.py",
        "test_external_io_boundary.py", "test_reusable_diagnostics_contract.py",
    ):
        assert (ROOT / "tests/system/architecture/contract" / name).is_file()


@pytest.mark.parametrize(("workers", "distribution"), (("1", "load"), ("2", "loadgroup")))
def test_parallel_test_settings_can_be_selected_explicitly(workers: str, distribution: str) -> None:
    assert _pytest_command("test-train", workers, distribution) == [
        "python3", "-m", "pytest", "-q", "-n", workers, "--dist", distribution, "tests/training",
    ]


@pytest.mark.parametrize(("business", "expected_owner"), tuple(_BUSINESS_OWNERS.items()))
def test_business_owner_follows_the_business_directory(business: str, expected_owner: str) -> None:
    path = ROOT / "tests" / business / "feature/unit/test_example.py"
    assert test_configuration._directory_markers(path) == ("unit", expected_owner)


@dataclass
class _CollectedMarker:
    name: str


@dataclass
class _CollectedItem:
    path: Path
    markers: set[str] = field(default_factory=set)

    @property
    def nodeid(self) -> str:
        return self.path.relative_to(ROOT).as_posix() + "::test_example"

    def add_marker(self, marker: str | pytest.MarkDecorator) -> None:
        self.markers.add(marker if isinstance(marker, str) else marker.name)

    def iter_markers(self) -> tuple[_CollectedMarker, ...]:
        return tuple(_CollectedMarker(name) for name in self.markers)


@dataclass
class _DeselectionHook:
    deselected: list[_CollectedItem] = field(default_factory=list)

    def pytest_deselected(self, items: list[pytest.Item]) -> None:
        self.deselected.extend(cast(list[_CollectedItem], items))


@dataclass
class _CollectionConfig:
    run_format_tools: bool = False
    stash: pytest.Stash = field(default_factory=pytest.Stash)
    hook: _DeselectionHook = field(default_factory=_DeselectionHook)

    def getoption(self, name: str) -> bool:
        assert name == "run_format_tools"
        return self.run_format_tools


def _collect(config: _CollectionConfig, items: list[_CollectedItem]) -> None:
    test_configuration.pytest_collection_modifyitems(cast(pytest.Config, config), cast(list[pytest.Item], items))


def test_every_test_file_has_a_directory_owned_business_and_category() -> None:
    test_root = ROOT / "tests"
    paths = tuple(sorted(test_root.rglob("test_*.py")))
    assert paths
    items = [_CollectedItem(path) for path in paths]
    _collect(_CollectionConfig(), items)

    assert len(items) == len(paths)
    for item in items:
        relative = item.path.relative_to(test_root)
        assert relative.parts[0] in _BUSINESS_OWNERS, relative
        assert relative.parts[2] in _TEST_CATEGORIES, relative
        assert _BUSINESS_OWNERS[relative.parts[0]] in item.markers, relative
        assert relative.parts[2] in item.markers, relative


@pytest.mark.parametrize(
    ("relative_path", "message"),
    (
        ("unknown/feature/unit/test_example.py", "business owner"),
        ("recommendation/runtime/unknown/test_example.py", "test category"),
        ("recommendation/unit/runtime/test_example.py", "test category"),
        ("unit/application/test_example.py", "test category"),
    ),
)
def test_unknown_business_or_category_is_rejected(relative_path: str, message: str) -> None:
    items = [_CollectedItem(ROOT / "tests" / relative_path)]
    with pytest.raises(pytest.UsageError, match=message):
        _collect(_CollectionConfig(), items)


@pytest.mark.parametrize(
    "marker",
    ("slow_history", "slow_migration", "slow_runtime", "slow_supplier", "slow_static", "slow_training"),
)
def test_explicit_slow_categories_are_preserved_and_excluded_from_fast_tests(marker: str) -> None:
    item = _CollectedItem(ROOT / "tests/recommendation/runtime/unit/test_example.py", {marker})
    _collect(_CollectionConfig(), [item])
    assert item.markers == {"unit", "recommendation", "slow", marker}


def test_performance_tests_are_marked_slow_without_a_path_inventory() -> None:
    item = _CollectedItem(ROOT / "tests/download/company/performance/test_example.py")
    _collect(_CollectionConfig(), [item])
    assert item.markers == {"performance", "history", "slow"}


def test_format_tools_are_deselected_by_default_without_running_them() -> None:
    regular = _CollectedItem(ROOT / "tests/tooling/quality/unit/test_regular.py")
    formatting = _CollectedItem(ROOT / "tests/tooling/quality/unit/test_formatting.py", {"format_tools"})
    config = _CollectionConfig()
    items = [regular, formatting]

    _collect(config, items)

    assert items == [regular]
    assert config.hook.deselected == [formatting]
    assert config.stash[test_configuration._FORMAT_TOOLS_DESELECTED] == {formatting.nodeid}


def test_explicit_format_tool_authorization_preserves_the_selected_items() -> None:
    formatting = _CollectedItem(ROOT / "tests/tooling/quality/unit/test_formatting.py", {"format_tools"})
    config = _CollectionConfig(run_format_tools=True)
    items = [formatting]

    _collect(config, items)

    assert items == [formatting]
    assert not config.hook.deselected
    assert config.stash.get(test_configuration._FORMAT_TOOLS_DESELECTED, set()) == set()


def test_release_target_builds_then_verifies_the_wheel_outside_the_project() -> None:
    result = subprocess.run(
        ["make", "-n", "test-release"],
        cwd=ROOT,
        check=True,
        capture_output=True,
        text=True,
        timeout=10,
    )

    assert ".venv/bin/python3 -m build" in result.stdout
    assert "scripts/tools.py engineering packaging install -- --dist-dir dist" in result.stdout
