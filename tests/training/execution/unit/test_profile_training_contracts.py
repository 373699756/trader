from __future__ import annotations

import json
from datetime import date, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.helpers.shared.configuration import SQLitePolicyFixture
from tests.helpers.shared.module_boundaries import SourceImportTargets
from tests.helpers.training.current_industry import CurrentIndustrySnapshotFixture
from tests.helpers.training.training_resources import TrainingResourceSettingsFixture, TrainingSampleSettingsFixture
from trader.download.domain.baostock_daily import BaoStockCalendar
from trader.download.domain.history_revision import HistoryTrainingPoint, HistoryTrainingRow
from trader.recommendation.domain.outcomes.prediction_target import PredictionTarget
from trader.recommendation.domain.publication.models import Strategy
from trader.training.application.tomorrow_training import TomorrowTrainingWindow
from trader.training.domain.production_diagnostic_dates import V2EvaluationWindow
from trader.training.domain.training_dates import BuildTrainingDateSplit
from trader.training.infra.d25.v2.contracts import V2_D25_PROFILE
from trader.training.infra.d25.v3.contracts import V3_D25_PROFILE
from trader.training.infra.engine import ProfileTrainingRequest
from trader.training.infra.fitting_settings import LightGBMFittingParameters
from trader.training.infra.research.study_scoring import LoadStudyFittingSettings
from trader.training.infra.research_settings import LoadEvaluationCostScenarios, LoadResearchPlan, LoadResearchSettings
from trader.training.infra.sample_builder import (
    BuildTrainingSamples,
    TrainingSampleBuildRequest,
)
from trader.training.infra.sample_index import SQLiteTrainingSampleIndex
from trader.training.infra.tra.settings import TraFittingParameters
from trader.training.infra.tomorrow.settings import LoadTomorrowFitSettings
from trader.training.infra.training_contract import BuildTrainingContractHash
from trader.training.infra.training_settings import LoadD25TrainingSettings

PROJECT_ROOT = Path(__file__).resolve().parents[4]


def test_v2_and_v3_share_engine_contract_shape_but_own_their_differences() -> None:
    assert V2_D25_PROFILE.profile_id == "v2"
    assert V2_D25_PROFILE.output_directory == "v2"
    assert V2_D25_PROFILE.history_sessions == 36
    assert V3_D25_PROFILE.profile_id == "v3"
    assert V3_D25_PROFILE.output_directory == "v3"
    assert V3_D25_PROFILE.history_sessions == 61

    assert tuple(head.strategy for head in V2_D25_PROFILE.heads) == (
        Strategy.D25,
    )
    assert tuple(head.strategy for head in V3_D25_PROFILE.heads) == (
        Strategy.D25,
    )
    assert V2_D25_PROFILE.heads[0].feature_manifest.names[-4:] == (
        "qfq_residual_momentum_20d_skip5", "qfq_residual_momentum_35d_skip5",
        "market_qfq_momentum_20d_skip5", "market_qfq_momentum_35d_skip5",
    )
    assert "qfq_residual_momentum_35d_skip5" not in V3_D25_PROFILE.heads[0].feature_manifest.names


def test_profile_windows_algorithms_costs_and_research_arms_have_typed_configuration_owners() -> None:
    v2 = LoadD25TrainingSettings(PROJECT_ROOT, "v2")
    v3 = LoadD25TrainingSettings(PROJECT_ROOT, "v3")
    v5 = LoadD25TrainingSettings(PROJECT_ROOT, "v5")
    scenarios = LoadEvaluationCostScenarios(PROJECT_ROOT / "config")
    research = LoadResearchSettings(PROJECT_ROOT / "config")

    assert LoadTomorrowFitSettings(PROJECT_ROOT, "v1").fit_dates == 250
    assert LoadTomorrowFitSettings(PROJECT_ROOT, "v2").fit_dates == 250
    assert v2.fit_dates == 500
    assert LoadTomorrowFitSettings(PROJECT_ROOT, "v3").fit_dates == v3.fit_dates == 250
    assert LoadTomorrowFitSettings(PROJECT_ROOT, "v5").fit_dates == v5.fit_dates == 250
    assert (v2.history_sessions, v2.momentum_horizons) == (36, (20, 35))
    assert v2.v2_window == V2EvaluationWindow(5, 18, 5, 18)
    assert v3.v2_window is v5.v2_window is None
    assert (v3.history_sessions, v3.momentum_horizons) == (61, (20, 40, 60))
    assert (v5.history_sessions, v5.fitting.minimum_industry_training_rows) == (61, 1250)
    assert isinstance(v2.fitting, LightGBMFittingParameters)
    assert isinstance(v3.fitting, LightGBMFittingParameters)
    assert isinstance(v5.fitting, TraFittingParameters)
    assert (v5.fitting.epochs, v5.fitting.architecture.experts) == (10, 3)
    assert V2_D25_PROFILE.algorithm == "lightgbm"
    assert V3_D25_PROFILE.algorithm == "lambdarank"
    assert tuple((item.scenario_id, item.round_trip_return) for item in scenarios) == (
        ("cost_20bp", 0.002),
        ("cost_50bp", 0.005),
        ("cost_100bp", 0.01),
    )
    assert research.deepseek_comparison_arms == ("local_only", "structured_facts_veto")
    assert research.tomorrow_embargo_sessions >= 5
    assert research.ablation_arms == ("rule_only", "rule_model_gate", "profile_model_utility", "pooled_model_utility")


def test_daily_study_uses_profile_windows_and_rejects_changed_fitting_inputs(tmp_path: Path) -> None:
    config = tmp_path / "config"
    config.mkdir()
    for name in ("features", "selection", "cost", "research", "training"):
        source = PROJECT_ROOT / "config" / f"{name}.json"
        (config / source.name).write_bytes(source.read_bytes())
    original = LoadResearchPlan(config, config / "strategy.json")
    training = config / "training.json"
    document = json.loads(training.read_text(encoding="utf-8"))
    v2 = next(p for p in document["profiles"] if p["profile"] == "v2")
    v2.update(fit_dates=210, d25_fit_dates=425)
    training.write_text(json.dumps(document), encoding="utf-8")
    with pytest.raises(ValueError, match="study_fitting_configuration_changed"):
        LoadStudyFittingSettings(tmp_path, original)
    updated = LoadResearchPlan(config, config / "strategy.json")
    assert updated.study_windows("v2", Strategy.TOMORROW)[0] == 210
    assert updated.study_windows("v2", Strategy.D25) == (425, *original.settings.candidates_for("v2"))
    assert updated.content_hash != original.content_hash
    research = config / "research.json"
    settings = json.loads(research.read_text(encoding="utf-8"))
    schedule = settings["daily_study"]
    schedule.update(early_sessions=12, calibration_sessions=14, evaluation_sessions=28)
    research.write_text(json.dumps(settings), encoding="utf-8")
    revised = LoadResearchPlan(config, config / "strategy.json")
    assert revised.configuration_hash != updated.configuration_hash
    assert (revised.settings.early_sessions, revised.settings.calibration_sessions, revised.settings.evaluation_sessions) == (
        12, 14, 28,
    )
    schedule["default_trials"][0]["trials"] = ["equal", "equal"]
    research.write_text(json.dumps(settings), encoding="utf-8")
    with pytest.raises(ValueError, match="invalid daily study settings"):
        LoadResearchSettings(config)


def test_v3_ranker_parameters_are_required_and_independent_by_strategy(tmp_path: Path) -> None:
    config = tmp_path / "config"
    config.mkdir()
    (config / "features.json").write_bytes((PROJECT_ROOT / "config/features.json").read_bytes())
    document = json.loads((PROJECT_ROOT / "config/training.json").read_text(encoding="utf-8"))
    v3 = next(profile for profile in document["profiles"] if profile["profile"] == "v3")
    path = config / "training.json"
    tomorrow = LoadTomorrowFitSettings(PROJECT_ROOT, "v3")
    d25 = LoadD25TrainingSettings(PROJECT_ROOT, "v3")
    ranker = tomorrow.ranker
    assert (ranker.max_depth, ranker.num_leaves, ranker.early_stopping_rounds) == (5, 23, 50)
    assert isinstance(d25.fitting, LightGBMFittingParameters)
    assert (d25.fitting.max_depth, d25.fitting.num_leaves, d25.fitting.early_stopping_rounds) == (3, 7, 20)

    v3["tomorrow_lambdarank"]["seed"] = 19
    path.write_text(json.dumps(document), encoding="utf-8")
    changed = LoadTomorrowFitSettings(tmp_path, "v3")
    assert changed.ranker.seed == 19 and changed.fitting_identity != tomorrow.fitting_identity
    assert LoadD25TrainingSettings(tmp_path, "v3") == d25
    v3["lambdarank"]["seed"] = 31
    path.write_text(json.dumps(document), encoding="utf-8")
    assert LoadD25TrainingSettings(tmp_path, "v3").fitting.seed == 31
    assert LoadTomorrowFitSettings(tmp_path, "v3") == changed

    del v3["tomorrow_lambdarank"]["early_stopping_rounds"]
    path.write_text(json.dumps(document), encoding="utf-8")
    with pytest.raises(ValueError, match=r"tomorrow_lambdarank\.early_stopping_rounds is required"):
        LoadTomorrowFitSettings(tmp_path, "v3")
    del v3["tomorrow_lambdarank"]
    path.write_text(json.dumps(document), encoding="utf-8")
    with pytest.raises(ValueError, match="tomorrow_lambdarank is required"):
        LoadTomorrowFitSettings(tmp_path, "v3")


def test_v2_fit_lengths_are_independent_and_bounded(tmp_path: Path) -> None:
    config = tmp_path / "config"
    config.mkdir()
    (config / "features.json").write_bytes((PROJECT_ROOT / "config/features.json").read_bytes())
    document = json.loads((PROJECT_ROOT / "config/training.json").read_text(encoding="utf-8"))
    v2 = next(p for p in document["profiles"] if p["profile"] == "v2")
    path = config / "training.json"
    v2.update(fit_dates=210, d25_fit_dates=425)
    path.write_text(json.dumps(document), encoding="utf-8")
    assert LoadTomorrowFitSettings(tmp_path, "v2").fit_dates == 210
    assert LoadD25TrainingSettings(tmp_path, "v2").fit_dates == 425
    for invalid in (0, 501, True):
        v2["d25_fit_dates"] = invalid
        path.write_text(json.dumps(document), encoding="utf-8")
        with pytest.raises(ValueError, match="d25_fit_dates"):
            LoadD25TrainingSettings(tmp_path, "v2")


def test_v2_custom_evaluation_changes_only_the_d25_contract(tmp_path: Path) -> None:
    config = tmp_path / "config"
    config.mkdir()
    (config / "features.json").write_bytes((PROJECT_ROOT / "config/features.json").read_bytes())
    document = json.loads((PROJECT_ROOT / "config/training.json").read_text(encoding="utf-8"))
    v2 = next(p for p in document["profiles"] if p["profile"] == "v2")
    v2.update(calibration_gap_dates=6, calibration_dates=16, validation_dates=20)
    path = config / "training.json"
    path.write_text(json.dumps(document), encoding="utf-8")
    settings = LoadD25TrainingSettings(tmp_path, "v2")
    assert settings.v2_window == V2EvaluationWindow(6, 16, 5, 20)
    head, = V2_D25_PROFILE.heads
    original = LoadD25TrainingSettings(PROJECT_ROOT, "v2")
    assert BuildTrainingContractHash(V2_D25_PROFILE, head, settings) != BuildTrainingContractHash(
        V2_D25_PROFILE, head, original,
    )
    assert LoadTomorrowFitSettings(tmp_path, "v2") == LoadTomorrowFitSettings(PROJECT_ROOT, "v2")
    v2["validation_dates"] = 21
    path.write_text(json.dumps(document), encoding="utf-8")
    with pytest.raises(ValueError, match="d25_v2_evaluation_window_invalid"):
        LoadD25TrainingSettings(tmp_path, "v2")


def test_profile_training_modules_do_not_import_each_other() -> None:
    root = PROJECT_ROOT / "src" / "trader"
    heads = tuple(f"{strategy}.{profile}" for strategy in ("tomorrow", "d25") for profile in ("v1", "v2", "v3", "v5"))
    for head in heads:
        files = tuple((root / "training" / "infra" / head.replace(".", "/")).rglob("*.py"))
        assert ("model.py" if head.startswith("tomorrow") else "probability.py") in {path.name for path in files}
        foreign_owners = tuple(f"trader.training.infra.{other}." for other in heads if head != other)
        violations = {
            str(path.relative_to(root)): imported
            for path in files
            for imported in SourceImportTargets(path, root)
            if imported.startswith(foreign_owners)
        }
        assert violations == {}


def test_profile_training_request_rejects_a_head_owned_by_another_profile(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="foreign or duplicate"):
        ProfileTrainingRequest(
            tmp_path / "history",
            tmp_path / "train",
            V2_D25_PROFILE,
            V3_D25_PROFILE.heads,
            LoadD25TrainingSettings(PROJECT_ROOT, "v2"),
            sample_root=(tmp_path / "train").parent / "samples",
            sample_settings=TrainingSampleSettingsFixture(),
            d25_target=PredictionTarget(Strategy.D25, 100),
            industry_snapshot=CurrentIndustrySnapshotFixture(("600001",)),
        )


def test_v2_sample_scan_consumes_typed_rows_with_its_profile_horizon(tmp_path: Path) -> None:
    dates = tuple(date(2021, 1, 1) + timedelta(days=index) for index in range(1_600))
    split = BuildTrainingDateSplit(dates, parent_manifest_hash="a" * 64)
    requested: list[frozenset[date]] = []

    class HistoryEvidence:
        snapshot = SimpleNamespace(calendar=BaoStockCalendar(dates), listing_intervals=())

        @staticmethod
        def training_row_upper_bound(_dates) -> int:
            return 0

        @staticmethod
        def iter_training_rows(readable_dates, progress, verification_progress=None):
            requested.append(readable_dates)
            progress(0)
            return iter(())

    with SQLiteTrainingSampleIndex(tmp_path / "samples.sqlite3", V2_D25_PROFILE.heads[0].feature_manifest.names, sqlite_policy=SQLitePolicyFixture(), sample_settings=TrainingSampleSettingsFixture()) as index:
        BuildTrainingSamples(
            TrainingSampleBuildRequest(
                HistoryEvidence(),  # type: ignore[arg-type]
                (),
                TomorrowTrainingWindow(split),
                index,
                V2_D25_PROFILE, d25_target=PredictionTarget(Strategy.D25, 100),
            )
        )

    assert requested == [TomorrowTrainingWindow(split).readable_dates]


def test_joint_sample_build_reads_history_once_and_matches_independent_profiles(tmp_path: Path) -> None:
    dates = tuple(date(2021, 1, 1) + timedelta(days=index) for index in range(2_000))
    points = tuple(
        HistoryTrainingRow("600000", day, "main", "银行", HistoryTrainingPoint(day, 10.0 + index * 0.01, 1_000_000.0))
        for index, day in enumerate(dates[-1_000:])
    )

    class HistorySourceFixture:
        snapshot = SimpleNamespace(calendar=BaoStockCalendar(dates), snapshot_hash="a" * 64, listing_intervals=())

        def __init__(self) -> None:
            self.scans = 0

        def training_row_upper_bound(self, allowed_dates: frozenset[date]) -> int:
            return sum(row.trade_date in allowed_dates for row in points)

        def iter_training_rows(self, allowed_dates: frozenset[date], progress=None):
            self.scans += 1
            for row in points:
                if row.trade_date in allowed_dates:
                    yield row

    profiles = (V2_D25_PROFILE, V3_D25_PROFILE)
    windows = tuple(
        TomorrowTrainingWindow(
            BuildTrainingDateSplit(
                dates,
                parent_manifest_hash="a" * 64,
                fit_dates=1000 if profile.profile_id == "v2" else 750,
                early_stopping_sessions=20 if profile.profile_id == "v2" else 0,
                history_sessions=profile.history_sessions,
            )
        )
        for profile in profiles
    )
    from concurrent.futures import ThreadPoolExecutor
    from contextlib import closing
    from functools import partial

    from trader.training.application.selected_training import RunSelectedTrainingTasks, SelectedTrainingTask
    from trader.training.infra.history.aligned_training_rows import AlignmentReadDates, AlignTrainingRows

    source = HistorySourceFixture()

    def build(profile, window, prefix, rows=None):
        with SQLiteTrainingSampleIndex(tmp_path / f"{prefix}-{profile.profile_id}.sqlite3", profile.heads[0].feature_manifest.names, sqlite_policy=SQLitePolicyFixture(), sample_settings=TrainingSampleSettingsFixture()) as index:
            BuildTrainingSamples(
                TrainingSampleBuildRequest(source, ("600000",), window, index, profile, d25_target=PredictionTarget(Strategy.D25, 100)), aligned_rows=rows,
                aligned_dates=window.readable_dates if rows is not None else None,
            )
            return tuple(tuple(row) for row in index._connection.run("SELECT * FROM samples ORDER BY trade_date,code"))

    def read(dates):
        allowed = AlignmentReadDates(source.snapshot.calendar.open_dates, dates)
        return closing(AlignTrainingRows(source.iter_training_rows(allowed), tuple(sorted(allowed)), ()))

    tasks = tuple(
        SelectedTrainingTask(profile.profile_id, window.readable_dates, partial(build, profile, window, "shared"))
        for profile, window in zip(profiles, windows, strict=True)
    )
    with ThreadPoolExecutor(max_workers=2) as executor:
        result = RunSelectedTrainingTasks(tasks, read, executor, lambda: False, settings=TrainingResourceSettingsFixture().fanout)
    assert source.scans == result.history_scan_passes == 1
    for outcome, profile, window in zip(result.outcomes, profiles, windows, strict=True):
        assert outcome.failure is None
        assert outcome.result == build(profile, window, "single")


def test_date_budget_reserves_warmup_and_every_five_day_label_boundary() -> None:
    dates = tuple(date(2021, 1, 1) + timedelta(days=index) for index in range(2_000))
    split = BuildTrainingDateSplit(
        dates, parent_manifest_hash="a" * 64, fit_dates=750, early_stopping_sessions=0, history_sessions=61
    )
    assert len(split.warmup_dates) == 60
    assert len(split.model_fit_dates) == 750
    assert len(split.fit_embargo_dates) == len(split.first_embargo_dates) == 5
    assert len(split.second_embargo_dates) == len(split.terminal_embargo_dates) == 5
    assert split.model_fit_dates[-1] < split.fit_embargo_dates[0] < split.calibration_dates[0]
    assert split.daily_proxy_holdout_dates[-1] < split.terminal_embargo_dates[0] < split.point_in_time_holdout_dates[0]
    assert TomorrowTrainingWindow(split).readable_dates.isdisjoint(split.point_in_time_holdout_dates)

    v2 = BuildTrainingDateSplit(
        dates, parent_manifest_hash="a" * 64, fit_dates=1_000, early_stopping_sessions=20, history_sessions=251
    )
    assert len(v2.warmup_dates) == 250
    assert len(v2.model_fit_dates) == 1_000
    assert len(v2.early_stopping_dates) == len(v2.calibration_dates) == 20
    with pytest.raises(ValueError, match="enough unique dates"):
        BuildTrainingDateSplit(
            dates[:1_464], parent_manifest_hash="a" * 64, early_stopping_sessions=20, history_sessions=251
        )
    with pytest.raises(ValueError, match="fit dates are insufficient"):
        BuildTrainingDateSplit(
            dates, parent_manifest_hash="a" * 64, fit_dates=1_100, early_stopping_sessions=20, history_sessions=251
        )
