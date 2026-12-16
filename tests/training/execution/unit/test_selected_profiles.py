from tests.helpers.training.training_resources import TrainingSampleSettingsFixture

from tests.helpers.training.training_resources import TrainingResourceSettingsFixture

from tests.helpers.shared.configuration import SQLitePolicyFixture
from tests.helpers.training.current_industry import CurrentIndustrySnapshotFixture

import shutil
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import date
from multiprocessing import get_context
from threading import Event
from types import SimpleNamespace

import pytest

from tests.helpers.training.model_publication import CrashProfilePublication
from tests.helpers.training.synthetic_history import BuildTrainingHistory
from trader.infra.settings import LoadRuntimeSettings
from trader.recommendation.domain.publication.models import Strategy
from trader.recommendation.domain.outcomes.prediction_target import PredictionTarget
from trader.training.infra.d25.probability_model import LoadD25ScoringProfile, D25ProbabilityModelMissingError
from trader.recommendation.infra.settings.loading import LoadPredictionTargets
from trader.training.application.selected_training import SelectedTrainingTask, TrainingLocations
from trader.training.infra.memory_admission import TrainingMemoryBudget
from trader.training.infra.cpu_admission import TrainingCpuBudget

from trader.training.infra.selected_training import SelectedTrainingRequest, SelectedTrainingAdapter
from trader.training.infra.tomorrow.settings import TomorrowAlgorithm
from trader.training.infra.tomorrow.training import TomorrowHistoryReads
from trader.training.domain.d25_assessment import D25ProbabilityAssessment, D25ProbabilityReceipt
from trader.training.domain.probability_calibration import ProbabilityCalibration
from trader.training.domain.tomorrow_probability import TomorrowProbabilityProfileResult, TomorrowProbabilityTrainingResult
from trader.training.application.selected_training import TrainSelectedProfiles
from tests.helpers.training.execution.selected_profiles import (
    ROOT,
    FourProfileSeed,
    _Progress,
    ReadModelFiles,
    BuildFourProfileRequest,
    four_profile_seed as four_profile_seed,
)


_CURRENT_INDUSTRY = CurrentIndustrySnapshotFixture(("000001", *(f"60000{number}" for number in range(6))))


@pytest.mark.slow_training
def test_selected_train_delivers_four_independent_tomorrow_and_d25_heads(tmp_path, monkeypatch):
    pytest.importorskip("torch")
    request = replace(BuildFourProfileRequest(tmp_path, "baseline", monkeypatch, [], []), strategy=None)
    from trader.training.infra import selected_training

    shared_input = SimpleNamespace(reads=TomorrowHistoryReads(), source_cutoff=date(2026, 9, 9))
    monkeypatch.setattr(selected_training, "OpenTomorrowHistoryInput", lambda *_args, **_kwargs: shared_input)
    received = []

    def train_tomorrow(history, models, *, profiles, prediction_targets, **_resources):
        assert history is shared_input and models == request.paths.models
        results = []
        for profile in profiles:
            target = prediction_targets.for_profile(profile, Strategy.TOMORROW)
            received.append(target.threshold_bps)
            results.append(TomorrowProbabilityProfileResult(
                target, profile, TomorrowProbabilityTrainingResult("a" * 64, "b" * 64, TomorrowAlgorithm(profile)),
            ))
        return tuple(results)

    # Route all production heads through the normal branch while keeping this
    # older history fixture focused on routing. The direct event fits are tested
    # against explicit mature labels in the dedicated D25 model tests.
    fit_profiles = []
    fit_targets = []

    def fitted_probability(validation_dates):
        assessment = D25ProbabilityAssessment(validation_dates, (), 0, 0, 0, 0, 2, 1, None, None)
        calibration = ProbabilityCalibration("fitted", 0.8, 0.0, 0.8, 2, 1, 0.5, False)
        return SimpleNamespace(assessment=assessment, industry_models=(object(),), receipt=lambda identity: D25ProbabilityReceipt(
            identity, assessment, calibration, _CURRENT_INDUSTRY.observed_at,
        ))

    def fit_v1(_index, _directory, split, _settings, binding, **_resources):
        fit_profiles.append("v1")
        fit_targets.append(binding.target.threshold_bps)
        return fitted_probability(split.validation)

    def fit_industry(_samples, request, _checkpoint, *, progress=None, clock):
        fit_profiles.append(request.profile)
        fit_targets.append(request.binding.target.threshold_bps)
        return fitted_probability(request.split.validation_dates)

    monkeypatch.setattr("trader.training.infra.d25.v1.training.FitV1D25Probability", fit_v1)
    monkeypatch.setattr("trader.training.infra.d25.v1.training.PublishD25Probability", lambda *_args, **_kwargs: "c" * 64)
    monkeypatch.setattr("trader.training.infra.engine.FitD25Probability", fit_industry)
    monkeypatch.setattr("trader.training.infra.engine.PublishD25Probability", lambda *_args: "c" * 64)
    targets = LoadPredictionTargets(request.runtime.strategy_config_path)
    targets = replace(targets, v1=replace(targets.v1, tomorrow=PredictionTarget(Strategy.TOMORROW, 600)))
    with ThreadPoolExecutor(max_workers=4) as executor:
        run = TrainSelectedProfiles(SelectedTrainingAdapter(
            request, sqlite_policy=SQLitePolicyFixture(),
            load_industry_snapshot=lambda _: _CURRENT_INDUSTRY, clock=lambda: _CURRENT_INDUSTRY.observed_at,
            train_tomorrow=train_tomorrow,
            prediction_targets=targets,
        ), executor)
    assert received == [600, 500, 500, 500]
    assert tuple(head.profile for head in run.tomorrow_probability) == ("v1", "v2", "v3", "v5")
    assert all(head.result.ready for head in run.tomorrow_probability)
    assert sorted(fit_profiles) == ["v1", "v2", "v3", "v5"]
    assert fit_targets == [100] * 4
    assert tuple(outcome.profile for outcome in run.outcomes) == request.profiles
    for outcome in run.outcomes:
        assert outcome.result is not None and outcome.result.status == "engineering_ready", outcome
        if outcome.profile == "v1":
            assert outcome.result.probability.probability_hash == "c" * 64
        else:
            head, = outcome.result.heads
            assert head.strategy is Strategy.D25 and head.model_hash == head.probability.probability_hash
        assert not (request.paths.models / outcome.profile / "tomorrow").exists()


@pytest.mark.parametrize("terminal", ("worker_failure", "source_failure", "cancelled", "success"))
def test_shared_reader_closes_nested_streams_even_when_callers_retain_them(tmp_path, monkeypatch, terminal):
    from trader.training.infra import selected_training

    history = BuildTrainingHistory(tmp_path / "history")
    original_read = history.iter_training_rows
    original_align = selected_training.AlignTrainingRows
    retained, worker_rows = [], []
    cancelled, source_closed = Event(), Event()

    def source(dates):
        from contextlib import closing

        try:
            with closing(original_read(dates)) as rows:
                retained.append(rows)
                for index, row in enumerate(rows):
                    if index == 300:
                        if terminal == "source_failure":
                            raise OSError("fixture_source_failure")
                        if terminal == "cancelled":
                            cancelled.set()
                    yield row
        finally:
            source_closed.set()

    def align(*args, **kwargs):
        rows = original_align(*args, **kwargs)
        retained.append(rows)
        return rows

    def fit(rows):
        worker_rows.append(rows)
        if terminal == "worker_failure":
            next(rows)
            raise ValueError("fixture_worker_failure")
        from trader.training.application.learned_rank_training import V1TrainingResult
        assert tuple(rows)
        return V1TrainingResult("blocked", "fixture", "a" * 64, 0)

    monkeypatch.setattr(history, "iter_training_rows", source)
    monkeypatch.setattr(selected_training, "AlignTrainingRows", align)
    monkeypatch.setattr(selected_training.SQLiteHistoryTrainingInputSnapshot, "open", lambda *_a, **_kw: history)
    monkeypatch.setattr(selected_training._TrainingTaskFactory, "prepare", lambda _self, profile, _progress:
                        SelectedTrainingTask(profile, frozenset(history.snapshot.calendar.open_dates), fit))
    request = SelectedTrainingRequest(
        LoadRuntimeSettings(ROOT / "config/runtime.json"),
        ("v1", "v5"),
        (_Progress(), _Progress()),
        cancelled.is_set,
        TrainingMemoryBudget(1024),
        TrainingLocations(history.history_root, tmp_path / "models", tmp_path / "samples", tmp_path / "maintenance.sqlite3"),
        strategy=Strategy.D25,
        cpu_budget=TrainingCpuBudget(2, settings=TrainingResourceSettingsFixture().cpu),
        fanout_settings=TrainingResourceSettingsFixture().fanout,
        sample_settings=TrainingSampleSettingsFixture(),
    )
    with ThreadPoolExecutor(max_workers=2) as executor:
        if terminal in ("source_failure", "cancelled"):
            with pytest.raises(OSError if terminal == "source_failure" else InterruptedError):
                TrainSelectedProfiles(SelectedTrainingAdapter(request, prediction_targets=LoadPredictionTargets(request.runtime.strategy_config_path), sqlite_policy=SQLitePolicyFixture(), load_industry_snapshot=lambda _observed: _CURRENT_INDUSTRY, clock=lambda: _CURRENT_INDUSTRY.observed_at), executor)
        else:
            result = TrainSelectedProfiles(SelectedTrainingAdapter(request, prediction_targets=LoadPredictionTargets(request.runtime.strategy_config_path), sqlite_policy=SQLitePolicyFixture(), load_industry_snapshot=lambda _observed: _CURRENT_INDUSTRY, clock=lambda: _CURRENT_INDUSTRY.observed_at), executor)
            assert all(item.failure == ("fixture_worker_failure" if terminal == "worker_failure" else None)
                       for item in result.outcomes)
    assert source_closed.is_set()
    assert len(retained) == 2 and len(worker_rows) == 2
    assert all(rows.gi_frame is None for rows in (*retained, *worker_rows))


@pytest.mark.slow_training
@pytest.mark.parametrize("publication_exit", ("old_moved", "new_moved"))
def test_four_real_workers_one_scan_then_standard_model_or_sample_reuse(
    tmp_path, monkeypatch, publication_exit, four_profile_seed: FourProfileSeed,
):
    import torch
    from trader.training.infra.tcn import network

    original_threads = torch.get_num_threads()
    original_deterministic = torch.are_deterministic_algorithms_enabled()
    scans: list[frozenset[date]] = []
    tcn_threads: list[int] = []
    request = BuildFourProfileRequest(tmp_path, four_profile_seed.execution_case, monkeypatch, scans, tcn_threads)
    shutil.copytree(four_profile_seed.models, request.paths.models)
    assert ReadModelFiles(request.paths.models) == four_profile_seed.files
    before = {
        path.relative_to(request.paths.models): path.read_bytes()
        for profile in request.profiles
        for path in (request.paths.models / profile).rglob("*.json")
    }
    for profile in request.profiles:
        process = get_context("spawn").Process(
            target=CrashProfilePublication, args=(request.paths.models, profile, publication_exit)
        )
        process.start()
        try:
            process.join(45)
            assert process.exitcode == 86
        finally:
            if process.is_alive():
                process.kill()
                process.join(5)
            process.close()
        root = request.paths.models / profile / "d25"
        assert root.exists() == (publication_exit == "new_moved")
        assert len(tuple(root.parent.parent.glob(f".{profile}.d25.replaced.*"))) == 1
        if publication_exit == "old_moved":
            with pytest.raises(D25ProbabilityModelMissingError):
                LoadD25ScoringProfile(request.paths.models, profile, PredictionTarget(Strategy.D25, 100))
            assert not root.exists()  # The serving reader never repairs a model directory.
    with ThreadPoolExecutor(max_workers=4) as executor:
        reused = TrainSelectedProfiles(SelectedTrainingAdapter(request, prediction_targets=LoadPredictionTargets(request.runtime.strategy_config_path), sqlite_policy=SQLitePolicyFixture(), load_industry_snapshot=lambda _observed: _CURRENT_INDUSTRY, clock=lambda: _CURRENT_INDUSTRY.observed_at), executor)
    assert not scans
    assert reused.history_scan_passes == reused.history_rows_read == 0
    assert all(item.result.reused for item in reused.outcomes)
    assert all((request.paths.models / relative).read_bytes() == content for relative, content in before.items())
    assert all(
        len(tuple(request.paths.models.glob(f".{profile}.d25.replaced.*"))) == (publication_exit == "new_moved")
        for profile in request.profiles
    )
    assert reused.timing is not None and reused.timing.source_read_seconds == 0
    assert all(item.cpu.acquired_count == item.memory.acquired_count == 0 for item in reused.timing.profiles)
    assert not tcn_threads
    assert torch.get_num_threads() == original_threads
    assert torch.are_deterministic_algorithms_enabled() == original_deterministic

    def missing_dependency():
        raise ImportError("fixture missing optional torch")

    monkeypatch.setattr(network, "PreserveTcnRuntime", missing_dependency)
    with ThreadPoolExecutor(max_workers=4) as executor:
        partial_failure = TrainSelectedProfiles(SelectedTrainingAdapter(request, prediction_targets=LoadPredictionTargets(request.runtime.strategy_config_path), sqlite_policy=SQLitePolicyFixture(), load_industry_snapshot=lambda _observed: _CURRENT_INDUSTRY, clock=lambda: _CURRENT_INDUSTRY.observed_at), executor)
    assert all(item.result.reused for item in partial_failure.outcomes[:3])
    assert partial_failure.outcomes[3].failure == "ImportError"
    assert partial_failure.history_scan_passes == 0
    assert not scans
    assert ReadModelFiles(four_profile_seed.models) == four_profile_seed.files
