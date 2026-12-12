"""History repack actions validate explicit paths and operation-specific completion."""

from __future__ import annotations

from argparse import Namespace
from pathlib import Path
from unittest.mock import Mock

import pytest

from scripts.download.history import repack
from tests.helpers.shared.configuration import RuntimeSettingsFixture
from trader.infra import settings


@pytest.mark.parametrize(
    "identity,arguments",
    (
        ("history-repack-build", ["--source", "/external/source", "--tar", "/external/target"]),
        ("history-repack-activate", ["--source", "/external/source", "--tar", "/external/target"]),
        ("history-repack-rollback", ["--source", "/external/source", "--tar", "/external/target"]),
        ("history-repack-finalize", ["--source", "/external/source", "--tar", "/external/target", "--training-root", "/external/training", "--memory-evidence", "/external/memory.json"]),
    ),
)
def test_maintenance_rejects_abbreviated_paths_before_loading_configuration_or_running(identity, arguments, monkeypatch) -> None:
    coordinator = Mock(side_effect=AssertionError("maintenance started"))
    monkeypatch.setattr(repack, "_coordinator", coordinator)
    with pytest.raises(SystemExit) as failure:
        repack.Run(identity, arguments)
    assert failure.value.code == 2
    coordinator.assert_not_called()


@pytest.mark.parametrize(
    "action,state,expected_code",
    (
        ("build", "completed", 0),
        ("build", "verified", 1),
        ("activate", "verified", 0),
        ("activate", "finalized", 0),
        ("activate", "rolled_back", 1),
        ("rollback", "rolled_back", 0),
        ("rollback", "verified", 1),
        ("finalize", "finalized", 0),
        ("finalize", "verified", 1),
    ),
)
def test_repack_requires_the_selected_action_completion_state(monkeypatch, tmp_path: Path, action, state, expected_code) -> None:
    from trader.download.infra.history_partition_repack_state import HistoryPartitionRepackStatus

    status = HistoryPartitionRepackStatus(action, state, "a" * 64, "a" * 64, 1, 1, 100, 90)
    coordinator = Mock()
    for method in (coordinator.build, coordinator.activate, coordinator.rollback, coordinator.finalize):
        method.return_value = status
    expected_runtime = RuntimeSettingsFixture()
    load_runtime = Mock(return_value=expected_runtime)
    monkeypatch.setattr(settings, "LoadRuntimeSettings", load_runtime)

    def build_coordinator(args: Namespace, selected_action: str, runtime: settings.RuntimeSettings) -> Mock:
        assert args.source == tmp_path / "history"
        assert args.target == tmp_path / "history-repacked"
        assert selected_action == action
        assert runtime is expected_runtime
        return coordinator

    monkeypatch.setattr(repack, "_coordinator", build_coordinator)
    arguments = ["--source", str(tmp_path / "history"), "--target", str(tmp_path / "history-repacked")]
    arguments.extend(("--runtime-config", str(tmp_path / "runtime.json")))
    if action == "finalize":
        arguments.extend(("--training-root", str(tmp_path / "training"), "--memory-evidence", str(tmp_path / "memory.json")))

    outcome = repack.Run("history-repack-" + action, arguments)
    load_runtime.assert_called_once_with(tmp_path / "runtime.json")
    assert outcome.exit_code == expected_code
    assert "schema_version" not in outcome.payload
    assert outcome.payload["state"] == state
    assert outcome.payload["status"] == ("passed" if expected_code == 0 else "failed")
    assert [call[0] for call in coordinator.method_calls] == [action]
    assert not tuple(tmp_path.iterdir())
