"""Real published history must survive four-profile fitting, publication and reuse."""

from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from scripts.training.samples.training_read_comparison import PrepareTrainingHistory
from tests.helpers.shared.configuration import SQLitePolicyFixture
from tests.helpers.training.configuration import TraFittingParametersFixture
from tests.helpers.training.current_industry import CurrentIndustrySnapshotFixture
from tests.helpers.training.execution.selected_profiles import ROOT, _Progress
from tests.helpers.training.profiles.v1.learned_rank_training import _settings
from tests.helpers.training.training_resources import TrainingResourceSettingsFixture
from trader.download.infra.history_snapshot_inspection import LoadPublishedHistorySnapshot
from trader.infra.settings import LoadRuntimeSettings
from trader.recommendation.domain.outcomes.prediction_target import (
    PredictionTarget,
    PredictionTargets,
    ProfilePredictionTargets,
)
from trader.recommendation.domain.publication.models import Strategy
from trader.training.application.profile_training import TrainingRunResult
from trader.training.application.selected_training import TrainingLocations, TrainSelectedProfiles
from trader.training.infra import selected_training
from trader.training.infra.cpu_admission import TrainingCpuBudget
from trader.training.infra.history.history_training_input import SQLiteHistoryTrainingInputSnapshot
from trader.training.infra.memory_admission import TrainingMemoryBudget
from trader.training.infra.selected_training import SelectedTrainingAdapter, SelectedTrainingRequest
from trader.training.infra.training_settings import LoadD25TrainingSettings


@pytest.mark.slow_training
def test_four_profiles_publish_and_reuse_the_real_history_calendar(tmp_path: Path, monkeypatch) -> None:
    policy = SQLitePolicyFixture()
    history_root = PrepareTrainingHistory(tmp_path / "source", size=6, sessions=800, sqlite_policy=policy)
    history = LoadPublishedHistorySnapshot(history_root, sqlite_policy=policy)
    published = history.snapshot
    # The synthetic supplier publishes at 20:30 on the day after the final session.
    industry = CurrentIndustrySnapshotFixture(
        ("000001", *(item.code for item in history.universe.securities)),
        observed_at=datetime.combine(published.data_cutoff + timedelta(days=1), time(21), ZoneInfo("Asia/Shanghai")),
    )
    source = SQLiteHistoryTrainingInputSnapshot.open(history_root, industry_snapshot=industry, sqlite_policy=policy)
    assert source.published_snapshot == published
    assert source.describe_frozen_daily_input().requested_sessions == len(source.snapshot.calendar.open_dates) == 800

    def settings(project: Path, profile: str):
        result = LoadD25TrainingSettings(project, profile)
        if profile == "v5":
            return replace(
                result,
                fitting=TraFittingParametersFixture(minimum_industry_training_rows=10),
            )
        fitting = replace(result.fitting, boosting_rounds=3, minimum_leaf_rows=2)
        if profile == "v2":
            fitting = replace(fitting, minimum_industry_training_rows=10)
        return replace(result, fitting=fitting)

    monkeypatch.setattr(selected_training, "LoadD25TrainingSettings", settings)
    monkeypatch.setattr(selected_training, "LoadV1TrainingSettings", lambda _project: _settings())
    resources = TrainingResourceSettingsFixture()
    memory_capacity = 768 * 1024**2
    request = SelectedTrainingRequest(
        LoadRuntimeSettings(ROOT / "config/runtime.json"),
        ("v1", "v2", "v3", "v5"),
        tuple(_Progress() for _ in range(4)),
        lambda: False,
        TrainingMemoryBudget(memory_capacity),
        TrainingLocations(history_root, tmp_path / "models", tmp_path / "samples", tmp_path / "maintenance.sqlite3"),
        strategy=Strategy.D25,
        cpu_budget=TrainingCpuBudget(2, settings=resources.cpu),
        fanout_settings=resources.fanout,
        sample_settings=resources.samples,
        memory_capacity_bytes=memory_capacity,
    )
    # The low-volatility synthetic calendar needs a smaller event to exercise both calibration classes.
    events = ProfilePredictionTargets(PredictionTarget(Strategy.TOMORROW, 500), PredictionTarget(Strategy.D25, 20))
    targets = PredictionTargets(events, events, events, events)

    def adapter() -> SelectedTrainingAdapter:
        return SelectedTrainingAdapter(
            request, prediction_targets=targets, sqlite_policy=policy,
            load_industry_snapshot=lambda _observed: industry,
            clock=lambda: industry.observed_at,
        )

    with ThreadPoolExecutor(max_workers=4) as executor:
        initial = TrainSelectedProfiles(adapter(), executor)
        assert initial.history_scan_passes == 1
        for outcome in initial.outcomes:
            assert outcome.failure is None, (outcome.profile, outcome.failure)
            assert outcome.result is not None
            failures = (
                tuple(head.failure_reasons for head in outcome.result.heads)
                if isinstance(outcome.result, TrainingRunResult)
                else outcome.result.failure_reasons
            )
            assert outcome.result.status == "engineering_ready", (outcome.profile, failures)
        files = {path: path.read_bytes() for path in request.paths.models.glob("v*/d25/*.json")}
        assert len(files) == 8
        for path, content in files.items():
            if path.name == "metadata.json":
                metadata = json.loads(content)
                assert metadata["target"] == events.d25.identity
                assert metadata["trained_at"] == industry.observed_at.isoformat()
                assert metadata["price_snapshot_hash"] == source.snapshot.snapshot_hash
                assert metadata["input_hash"] == source.snapshot.training_input_hash
                assert metadata["source_cutoff"] == source.snapshot.calendar.open_dates[-1].isoformat()
                assert metadata["label_cutoff"] == source.snapshot.calendar.open_dates[-6].isoformat()
        repeated = TrainSelectedProfiles(adapter(), executor)

    assert repeated.history_scan_passes == repeated.history_rows_read == 0
    assert all(
        item.failure is None and item.result is not None and item.result.reused for item in repeated.outcomes
    )
    assert {path: path.read_bytes() for path in files} == files
    current = SQLiteHistoryTrainingInputSnapshot.open(history_root, industry_snapshot=industry, sqlite_policy=policy)
    assert current.published_snapshot == published
