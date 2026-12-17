"""The shared-scan worker must preserve all samples and own only its fixture directory."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from scripts.training.samples import sample_comparison_worker as worker
from scripts.training.samples import shared_scan
from trader.download.domain.current_industry import CurrentIndustrySnapshot
from trader.download.domain.history_revision import HistoryTrainingRow
from trader.training.application.selected_training import SelectedTrainingOutcome, SelectedTrainingRun
from trader.training.infra.d25.v1 import samples as rank


def _arguments(root: Path) -> list[str]:
    return [
        "samples", "--checkout", str(worker.TOOL_ROOT), "--root", str(root), "--size", "1",
        "--sessions", "2000", "--medium", "hdd", "--compare-shared-scan",
    ]


@pytest.mark.parametrize("options", (["--construct-features"], ["--statistics-industries", "2"]))
def test_shared_scan_excludes_other_modes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, options: list[str]) -> None:
    output = tmp_path / "output"
    monkeypatch.setattr(sys, "argv", [*_arguments(output), *options])
    with pytest.raises(ValueError, match="shared_scan_requires_separate_worker"):
        worker.Main()
    assert not output.exists()


def test_shared_scan_rejects_existing_directory_before_fixture_writes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "argv", _arguments(tmp_path))
    with pytest.raises(ValueError, match="shared_scan_requires_new_output"):
        worker.Main()
    assert not tuple(tmp_path.iterdir())


def test_failed_consumer_cannot_produce_a_matching_report() -> None:
    failed: SelectedTrainingRun[int] = SelectedTrainingRun((SelectedTrainingOutcome("v5", None, "cancelled", True),), 1, 1)
    with pytest.raises(RuntimeError, match="shared_scan_task_failed:v5:cancelled"):
        shared_scan._results(failed)


@pytest.mark.slow_training
def test_shared_scan_matches_all_five_builders_on_a_published_fixture(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    original = shared_scan._with_training_industry
    builder = rank.BuildLearnedRankSamples
    projected = 0

    def project(row: HistoryTrainingRow, snapshot: CurrentIndustrySnapshot) -> HistoryTrainingRow:
        nonlocal projected
        assert row.industry is None
        projected += 1
        return original(row, snapshot)

    monkeypatch.setattr(shared_scan, "_with_training_industry", project)
    monkeypatch.setattr(sys, "argv", _arguments(tmp_path / "output"))
    assert worker.Main() == 0
    report = json.loads(capsys.readouterr().out)
    assert projected == 2000 and rank.BuildLearnedRankSamples is builder
    assert report["fixture"] and report["identical_samples"] and report["models_trained"] == 0
    assert not report["performance_acceptance"] and not report["production_authority"]
    separate, shared = report["separate"], report["shared"]
    assert (separate["history_scan_passes"], separate["history_rows_read"]) == (2, 4000)
    assert (shared["history_scan_passes"], shared["history_rows_read"]) == (1, 2000)
    assert separate["samples"] == shared["samples"]
    assert {sample["name"] for sample in shared["samples"]} == {
        "tomorrow_v5", "d25_v1", "d25_v2", "d25_v3", "d25_v5",
    }
    assert all(sample["samples"] > 0 and len(sample["numeric_hash"]) == 64 for sample in shared["samples"])
    assert shared["tomorrow_v5"]["prefix_days"] + shared["tomorrow_v5"]["window_days"] == 2000
    profiles = shared["d25_components"]["profiles"]
    assert [item["profile"] for item in profiles] == ["v1", "v2", "v3", "v5"]
    for item in profiles:
        assert item["completed"]
        assert item["components"]["window_features"]["calls"] > 0
        assert item["components"]["sqlite_append"]["calls"] > 0
