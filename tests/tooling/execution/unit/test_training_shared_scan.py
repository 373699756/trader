"""The shared-scan worker must preserve all samples and own only its fixture directory."""

from __future__ import annotations

import json
import sys
from collections.abc import Iterator
from contextlib import redirect_stdout
from dataclasses import replace
from io import StringIO
from pathlib import Path
from threading import Event, Thread, current_thread

import pytest

from scripts.training.samples import sample_comparison_worker as worker
from scripts.training.samples import shared_scan
from trader.download.domain.current_industry import CurrentIndustrySnapshot
from trader.download.domain.history_revision import HistoryTrainingRow
from trader.recommendation.domain.scoring.profile_identity import ScoringProfileId
from trader.training.application.selected_training import SelectedTrainingOutcome, SelectedTrainingRun
from trader.training.application.selected_training import SelectedTrainingTask
from trader.training.infra.d25.v1 import samples as rank


def _arguments(root: Path, size: int = 1) -> list[str]:
    return [
        "samples", "--checkout", str(worker.TOOL_ROOT), "--root", str(root), "--size", str(size),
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


def test_boundary_checks_require_a_comparison_with_two_stocks(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    output = tmp_path / "output"
    args = _arguments(output)
    monkeypatch.setattr(sys, "argv", [*args[:-1], "--check-shared-scan-boundaries"])
    with pytest.raises(ValueError, match="boundaries_require_compare_shared_scan"):
        worker.Main()
    monkeypatch.setattr(sys, "argv", [*args, "--check-shared-scan-boundaries"])
    with pytest.raises(ValueError, match="industry_gap_requires_two_or_more"):
        worker.Main()
    assert not output.exists()


def test_failed_consumer_cannot_produce_a_matching_report() -> None:
    failed: SelectedTrainingRun[int] = SelectedTrainingRun((SelectedTrainingOutcome("v5", None, "cancelled", True),), 1, 1)
    with pytest.raises(RuntimeError, match="shared_scan_task_failed:v5:cancelled"):
        shared_scan._results(failed)


@pytest.fixture(scope="module")
def published_scan(tmp_path_factory: pytest.TempPathFactory) -> tuple[shared_scan._Fixture, str]:
    """Use one synthetic publication for the CLI comparison and independent failure cases."""
    root = tmp_path_factory.mktemp("shared-scan") / "output"
    original = shared_scan._with_training_industry
    check = shared_scan._check_boundaries
    fixtures: list[shared_scan._Fixture] = []
    builder = rank.BuildLearnedRankSamples
    projected = 0

    def project(row: HistoryTrainingRow, snapshot: CurrentIndustrySnapshot) -> HistoryTrainingRow:
        nonlocal projected
        assert row.industry is None
        projected += 1
        return original(row, snapshot)

    def capture(
        fixture: shared_scan._Fixture, output: Path, samples: tuple[shared_scan._Samples, ...],
    ) -> dict[str, object]:
        fixtures.append(fixture)
        return check(fixture, output, samples)

    with pytest.MonkeyPatch.context() as patch, redirect_stdout(StringIO()) as stdout:
        patch.setattr(shared_scan, "_with_training_industry", project)
        patch.setattr(shared_scan, "_check_boundaries", capture)
        patch.setattr(sys, "argv", [*_arguments(root, 2), "--check-shared-scan-boundaries"])
        assert worker.Main() == 0
    assert projected == 3 * 4000 and rank.BuildLearnedRankSamples is builder
    assert sorted(path.name for path in (root / "partial").glob("*.sqlite3")) == ["v1.sqlite3", "v3.sqlite3"]
    return fixtures[0], stdout.getvalue()


@pytest.mark.slow_training
def test_shared_scan_matches_all_five_builders_on_a_published_fixture(published_scan: tuple[shared_scan._Fixture, str]) -> None:
    report = json.loads(published_scan[1])
    assert report["fixture"] and report["identical_samples"] and report["models_trained"] == 0
    assert not report["performance_acceptance"] and not report["production_authority"]
    separate, shared = report["separate"], report["shared"]
    assert (separate["history_scan_passes"], separate["history_rows_read"]) == (2, 8000)
    assert (shared["history_scan_passes"], shared["history_rows_read"]) == (1, 4000)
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


@pytest.mark.slow_training
def test_reopened_profiles_receive_no_batches_and_missing_industry_only_affects_d25(
    published_scan: tuple[shared_scan._Fixture, str],
) -> None:
    report = json.loads(published_scan[1])
    partial = report["boundaries"]["partial_sample_reuse"]
    assert partial["samples"] == report["separate"]["samples"] and partial["history_rows_read"] == 4000
    assert partial["d25_reopened_samples"] == ["v2", "v5"]
    assert [item["profile"] for item in partial["d25_components"]["profiles"]] == ["v1", "v3"]
    for item in partial["d25_fanout"]["profiles"]:
        if item["profile"] in {"v2", "v5"}:
            assert item["first_batch_after_seconds"] is None and partial["d25_readable_days"][item["profile"]] == 0
    gap = report["boundaries"]["industry_gap"]
    assert gap["missing_codes"] == 1 and gap["separate"]["samples"] == gap["shared"]["samples"]
    assert gap["shared"]["samples"][0] == report["shared"]["samples"][0]
    for complete, reduced in zip(report["shared"]["samples"][1:], gap["shared"]["samples"][1:], strict=True):
        assert complete["samples"] == reduced["samples"] * 2


@pytest.mark.slow_training
def test_midstream_cancel_drains_nested_fanout_and_allows_a_clean_retry(
    published_scan: tuple[shared_scan._Fixture, str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    fixture, report = published_scan
    cancelled = Event()
    dispatchers: set[Thread] = set()
    project = shared_scan._with_training_industry
    builder = rank.BuildLearnedRankSamples

    def cancel(row: HistoryTrainingRow, snapshot: CurrentIndustrySnapshot) -> HistoryTrainingRow:
        dispatchers.add(current_thread())
        cancelled.set()
        return project(row, snapshot)

    with monkeypatch.context() as patch:
        patch.setattr(shared_scan, "_with_training_industry", cancel)
        with pytest.raises(InterruptedError, match="selected_training_cancelled"):
            shared_scan._measure(replace(fixture, cancelled=cancelled.is_set), tmp_path / "cancel", shared=True)
    assert dispatchers and all(not thread.is_alive() for thread in dispatchers)
    assert rank.BuildLearnedRankSamples is builder
    _, retried = shared_scan._measure(fixture, tmp_path / "retry", shared=True)
    assert retried["samples"] == json.loads(report)["shared"]["samples"]


@pytest.mark.slow_training
def test_v2_failure_is_attributed_to_v2_while_other_profiles_finish(
    published_scan: tuple[shared_scan._Fixture, str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    fixture, report = published_scan
    create = shared_scan._d25_task
    output = tmp_path / "failure"

    def fail(rows: Iterator[HistoryTrainingRow]) -> int:
        next(rows)
        raise RuntimeError("fixture_v2_consumer_failure")

    def task(source: shared_scan._Fixture, path: Path, profile: ScoringProfileId, *, reuse: bool) -> SelectedTrainingTask[int]:
        original = create(source, path, profile, reuse=reuse)
        return replace(original, execute=fail) if profile == "v2" else original

    monkeypatch.setattr(shared_scan, "_d25_task", task)
    with pytest.raises(RuntimeError, match="shared_scan_task_failed:v2:"):
        shared_scan._measure(fixture, output, shared=True)
    expected = {item["name"]: item["numeric_hash"] for item in json.loads(report)["shared"]["samples"]}
    for profile in ("v1", "v3", "v5"):
        digest, _ = shared_scan.SampleTableDigest(output / f"{profile}.sqlite3", fixture.policy)
        assert digest == expected[f"d25_{profile}"]
