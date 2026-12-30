import json
import weakref
from contextlib import ExitStack, closing
from dataclasses import replace
from datetime import date, datetime, timedelta
from math import inf, nextafter
from pathlib import Path
from zoneinfo import ZoneInfo

import numpy as np
import pytest

from tests.helpers.shared.configuration import SQLitePolicyFixture
from tests.helpers.training.configuration import TraFittingParametersFixture
from tests.helpers.training.current_industry import CurrentIndustrySnapshotFixture
from tests.helpers.training.history_training_due import BindDiagnosticRun
from tests.helpers.training.profiles.v1.learned_rank_training import _History
from tests.helpers.training.training_resources import TrainingSampleSettingsFixture
from trader.download.domain.history_revision import HistoryTrainingPoint, HistoryTrainingRow
from trader.infra.serialization.canonical import ContentHash
from trader.recommendation.application.ports.loaded_profile import ModelInput
from trader.recommendation.domain.market.v5.features import ModelPriceVolumeSequence
from trader.recommendation.domain.outcomes.prediction_target import PredictionTarget
from trader.recommendation.domain.publication.models import Strategy
from trader.recommendation.domain.scoring.profile_identity import D25_MODEL_IDS, ScoringProfileId
from trader.training.domain.probability_calibration import ProbabilityCalibration
from trader.training.domain.production_diagnostic_dates import V2EvaluationWindow
from trader.training.domain.profile_training import BuildProfileDiagnosticPlan
from trader.training.domain.training_input_identity import BuildTrainingInputHash
from trader.training.domain.v1.learned_rank import LEARNED_RANK_CONTRACT, BuildLearnedRankDateSplit, V1TrainingSettings
from trader.training.infra.d25.calibration import (
    AssessD25Probabilities,
    CalibrateD25Probability,
    CalibratedD25Probabilities,
    D25ProbabilityCalibrationError,
)
from trader.training.infra.d25.contracts import StandardD25Profile
from trader.training.infra.d25.labels import D25ReturnClass, VerifiedD25Close
from trader.training.infra.d25.probability_model import (
    D25ProbabilityBinding,
    D25ProbabilityModelInvalidError,
    D25ProbabilityModelMissingError,
    LoadD25ScoringProfile,
    PublishD25Probability,
    ReadD25Metadata,
    ReadD25ProbabilityReceipt,
    RecoverD25ProbabilityModel,
)
from trader.training.infra.d25.training import (
    D25EventFitRequest,
    FitD25Probability,
)
from trader.training.infra.d25.tree import D25TreeModel
from trader.training.infra.d25.v1.model import D25LogisticModel
from trader.training.infra.d25.v1.probability import FitV1D25Probability
from trader.training.infra.d25.v1.samples import LearnedRankCandidate, LearnedRankPendingDay, LearnedRankSampleIndex
from trader.training.infra.d25.v1.training import RunV1Training
from trader.training.infra.fitting_settings import LightGBMFittingParameters
from trader.training.infra.history.aligned_training_rows import AlignTrainingRows
from trader.training.infra.sample_index import SQLiteTrainingSampleIndex, TrainingSample

_TARGET = PredictionTarget(Strategy.D25, 100)
_OTHER = PredictionTarget(Strategy.D25, 150)
_CALENDAR = tuple(date(2024, 1, 1) + timedelta(days=index) for index in range(-21, 320))
_V2_WINDOW = V2EvaluationWindow(5, 18, 5, 18)
_INDUSTRY = CurrentIndustrySnapshotFixture(tuple(f"{600000 + index:06d}" for index in range(16)))
_BINDING = D25ProbabilityBinding(
    _TARGET, BuildTrainingInputHash("a" * 64, _INDUSTRY.content_hash), "b" * 64,
    _CALENDAR[-1], _CALENDAR[-6], "a" * 64, _INDUSTRY.content_hash, "c" * 64, _INDUSTRY,
    training_calendar=_CALENDAR, date_settings=10,
)
_SETTINGS = V1TrainingSettings(30, 5, 5, 5, 5, 100, 0.001)


def test_partial_logistic_prediction_keeps_finite_peers_and_strict_assessment() -> None:
    scores = np.array([np.nan, -np.inf, np.inf, 0.0, -1e4, 1e4])
    probabilities = CalibratedD25Probabilities(scores, (0.0, 1.0), allow_missing=True)
    assert np.isnan(probabilities[:3]).all()
    assert probabilities[3:].tolist() == [0.5, 0.0, 1.0]
    with pytest.raises(ValueError, match="prediction_nonfinite"):
        CalibratedD25Probabilities(scores, (0.0, 1.0))


def test_d25_exact_return_class_requires_four_prices() -> None:
    prices = (100, 101, 101, 102)
    assert D25ReturnClass(_TARGET, 100, prices) == 2
    assert D25ReturnClass(_TARGET, 100, (*prices[:3], nextafter(102, -inf))) == 1
    assert D25ReturnClass(_TARGET, 100, (*prices[:3], nextafter(102, inf))) == 2
    assert D25ReturnClass(_TARGET, 100, (100, 101, 101, 101.999999)) == 1
    assert D25ReturnClass(_TARGET, 100, (98, 101, 101, 100)) == 1
    assert D25ReturnClass(_TARGET, 100, (98, 101, 101, nextafter(100, -inf))) == 0
    assert D25ReturnClass(_OTHER, 100, prices) == 1
    assert D25ReturnClass(_TARGET, 100, (100, 101, None, 102)) is None


def test_probability_baseline_uses_fitted_labels_on_the_same_held_out_rows() -> None:
    conditional = ProbabilityCalibration("fitted", 1.0, 0.0, 1.0, 2, 1, 0.5, False)
    calibration = ProbabilityCalibration("fitted", 1.0, 0.0, 1.0, 4, 2, 0.5, False, conditional)
    assessment = AssessD25Probabilities(
        np.zeros(2), np.full(2, 2), calibration, validation_dates=_CALENDAR[:2], scored_dates={_CALENDAR[0]},
        sample_rows=5, labeled_rows=3, training_rows=4, training_positive_rows=1,
    )
    assert (assessment.brier, assessment.baseline_brier) == (0.25, 0.75 ** 2)
    assert assessment.downside_brier == assessment.neutral_brier == 0.25**2
    assert assessment.log_loss == pytest.approx(np.log(2))
    assert assessment.positive_rows == 2 and assessment.unavailable_reason == "validation_dates_incomplete"


@pytest.mark.parametrize(("condition", "expected_status", "expected_label"), (
    ("complete", "complete", 2),
    ("suspended", "supplier_marked_suspended", 2),
    ("suspended_raw_only", "supplier_marked_suspended", None),
    ("suspended_qfq_only", "supplier_marked_suspended", None),
    ("inferred", "unknown_missing", None),
    ("unknown", "unknown_missing", None),
    ("reconstructed", "complete", None),
))
def test_d25_close_event_after_production_history_alignment(condition, expected_status, expected_label) -> None:
    dates = _CALENDAR[:6]
    industry = "capco:J66货币金融服务"
    rows = []
    for day, close in zip(dates, (100.0, 103.0, 100.0, 101.0, 101.0, 102.0), strict=True):
        point = HistoryTrainingPoint(
            day, close, 2_000.0, close, close, close, 200.0,
            raw_open=close, raw_high=close, raw_low=close, raw_close_price=close,
            raw_preclose=99.0, raw_amount=2_100.0,
        )
        status = "complete"
        if day == dates[2]:
            if condition.startswith("suspended"):
                status = "supplier_marked_suspended"
                if condition == "suspended_raw_only":
                    point = replace(point, qfq_close_price=None)
                elif condition == "suspended_qfq_only":
                    point = replace(point, raw_close_price=None)
            elif condition in {"inferred", "unknown"}:
                status = "tencent_inferred_suspended" if condition == "inferred" else "unknown_missing"
            elif condition == "reconstructed":
                point = replace(point, qfq_reconstruction_anchor=dates[4])
        rows.append(HistoryTrainingRow("600001", day, "main", industry, point, status))

    aligned = tuple(AlignTrainingRows(iter(rows), dates))
    assert aligned[0].point is rows[0].point
    assert aligned[2].cell_status == expected_status
    second_horizon = aligned[2].point
    assert second_horizon is not None
    if condition in {"suspended_raw_only", "inferred", "unknown"}:
        assert second_horizon.qfq_close_price == 103.0
        assert second_horizon.raw_close_price is None and second_horizon.raw_preclose is None
    else:
        assert second_horizon.qfq_close_price == 100.0
        assert second_horizon.raw_close_price == (None if condition == "suspended_qfq_only" else 100.0)
    if condition.startswith("suspended") or condition in {"inferred", "unknown"}:
        assert second_horizon.raw_volume == second_horizon.qfq_amount == 0.0
    if condition == "reconstructed":
        assert second_horizon.qfq_reconstruction_anchor == dates[4]

    signal = VerifiedD25Close(aligned[0])
    future = tuple(VerifiedD25Close(row) for row in aligned[2:])
    assert D25ReturnClass(_TARGET, signal, future) == expected_label


@pytest.mark.parametrize("nonfinite_slope", (False, True))
def test_v1_production_fit_builds_d25_probabilities_from_raw_history_rows(
    tmp_path: Path, monkeypatch, nonfinite_slope: bool,
) -> None:
    model_root = tmp_path / "models"
    target = PredictionTarget(Strategy.D25, 50)
    if nonfinite_slope:
        monkeypatch.setattr(
            "trader.training.infra.probability_calibration.FitBinaryLogistic",
            lambda *args: (float("nan"), np.array([float("nan")])),
        )

    now = datetime(2026, 12, 8, 3, 10, tzinfo=ZoneInfo("Asia/Shanghai"))
    def run():
        return RunV1Training(
            _History, model_root, history_root=tmp_path / "history", sample_root=tmp_path / "samples",
            settings=_SETTINGS, sample_settings=TrainingSampleSettingsFixture(), sqlite_policy=SQLitePolicyFixture(),
            strategies=(Strategy.D25,), d25_target=target, clock=lambda: now,
        )

    result = run()
    assert result.status == "engineering_ready", (result.failure_reasons, result.diagnostic)
    assert {path.relative_to(model_root).as_posix() for path in model_root.rglob("*.json")} == {
        "v1/d25/model.json", "v1/d25/metadata.json",
    }
    loaded = LoadD25ScoringProfile(model_root, "v1", target)
    assert result.probability and result.probability.assessment.scored_rows > 0
    assert result.probability.assessment.validation_dates == result.splits[0].validation
    assert loaded.publications[0].quality is not None and loaded.publications[0].quality.trained_at == now
    if nonfinite_slope:
        assert result.probability.calibration.method == "fixed_nonfinite"
        assert loaded.publications[0].quality.calibration.raw_slope is None
    assert loaded.heads[Strategy.D25].predictor.model_hash == result.probability.probability_hash
    d25_directory = model_root / "v1" / "d25"
    d25_directory.rename(model_root / (".v1.d25.replaced." + "a" * 32))
    repeated = run()
    assert repeated.reused and repeated.probability == result.probability


@pytest.mark.parametrize("slope", (0.0, float("nan"), float("inf"), float("-inf")))
def test_v1_fixed_slope_matches_calibration_hit_rate(monkeypatch, slope: float) -> None:
    monkeypatch.setattr(
        "trader.training.infra.probability_calibration.FitBinaryLogistic",
        lambda *args: (1.5, np.array([slope])),
    )
    scores, labels = np.arange(4), np.array([0, 0, 1, 0])
    fitted = CalibrateD25Probability("v1", scores, labels, lambda: None)
    assert fitted.slope == 1.0
    assert CalibratedD25Probabilities(scores, fitted.weights).mean() == pytest.approx(0.25, abs=1e-12)
    with pytest.raises(D25ProbabilityCalibrationError, match="labels_insufficient"):
        CalibrateD25Probability("v1", scores, np.ones(4), lambda: None)


@pytest.mark.parametrize("reverse_calibration", (False, True))
def test_v1_logistic_uses_mature_close_labels_and_reloads(
    tmp_path: Path, reverse_calibration: bool,
) -> None:
    settings = _SETTINGS
    model_root = tmp_path / "models"
    binding = replace(
        _BINDING, date_settings=settings, training_contract_hash=ContentHash((LEARNED_RANK_CONTRACT, settings)),
    )
    split = BuildLearnedRankDateSplit(_CALENDAR, settings, maturity_sessions=5)
    with closing(LearnedRankSampleIndex(
        tmp_path / "samples.sqlite3", sample_settings=TrainingSampleSettingsFixture(), sqlite_policy=SQLitePolicyFixture(),
    )) as samples:
        for position, day in enumerate(split.sample_dates):
            candidates = {}
            for stock in range(12):
                hit = stock < 3 if reverse_calibration and day in split.calibration else stock >= 6
                price = 103.0 if hit else 99.0 if stock % 2 == 0 else 100.0
                code = f"{600000 + stock:06d}"
                candidates[code] = LearnedRankCandidate(
                    code, "capco:J66货币金融服务", (float(stock),) * 10, 100.0,
                    [price] * 4,
                )
            samples.add_day(LearnedRankPendingDay(day, position, candidates), d25_target=_TARGET)
        model = FitV1D25Probability(
            samples, tmp_path / "matrices", split, settings, binding,
            cancel_requested=lambda: False,
        )
    if reverse_calibration:
        assert model.calibration.slope == 1.0 and model.calibration.method == "fixed_negative"
    else:
        assert model.calibration.slope > 0 and model.calibration.method == "fitted"
    assert model.fitting_dates[-1] < model.calibration_dates[0]
    profile = model_root / "v1"
    assert ReadD25Metadata(model_root, "v1", cancel_requested=lambda: False) is None
    with pytest.raises(D25ProbabilityModelMissingError):
        LoadD25ScoringProfile(model_root, "v1", _TARGET)
    identity = PublishD25Probability(model_root, model)
    assert ReadD25ProbabilityReceipt(model_root, "v1", binding) == model.receipt(identity)
    assert ReadD25ProbabilityReceipt(model_root, "v1", replace(binding, training_contract_hash="d" * 64)) is None
    assert ReadD25ProbabilityReceipt(model_root, "v1", replace(binding, training_run_hash="e" * 64)) is None
    refreshed = replace(_INDUSTRY, publication_hash="a" * 64)
    assert ReadD25ProbabilityReceipt(model_root, "v1", replace(binding, industry_snapshot=refreshed)) == model.receipt(identity)
    loaded = LoadD25ScoringProfile(model_root, "v1", _TARGET)
    current = loaded.heads[Strategy.D25].predictor
    assert ReadD25Metadata(model_root, "v1", cancel_requested=lambda: False) == (binding, loaded.publications[0])
    with pytest.raises(InterruptedError):
        ReadD25Metadata(model_root, "v1", cancel_requested=lambda: True)
    inputs = (ModelInput("600005", (5.0,) * 10), ModelInput("600006", (6.0,) * 10))
    predictions = current.predict(inputs)
    for prediction in predictions:
        assert prediction.downside_probability is not None and prediction.neutral_probability is not None
        assert prediction.target_probability is not None
        assert sum((prediction.downside_probability, prediction.neutral_probability,
                    prediction.target_probability)) == pytest.approx(1.0)
    assert current.model_id == D25_MODEL_IDS["v1"]
    assert current.predict(()) == ()
    with pytest.raises(ValueError, match="unique codes"):
        current.predict((inputs[0], inputs[0]))
    probabilities = tuple(item.target_probability for item in predictions)
    if reverse_calibration:
        population = tuple(ModelInput(str(600000 + i), (float(i),) * 10) for i in range(12))
        estimates = np.asarray([item.target_probability for item in current.predict(population)])
        assert estimates.mean() == pytest.approx(0.25, abs=1e-12)
        assert model.assessment.brier == pytest.approx(np.mean((estimates - (np.arange(12) >= 6)) ** 2))
    else:
        assert probabilities[0] is not None and 0 < probabilities[0] < 0.5
        assert probabilities[1] is not None and 0.5 < probabilities[1] < 1
    assert isinstance(model.industry_models[0][1], D25LogisticModel)
    assert all(item.rank_raw is None for item in predictions)
    assert current.model_hash == identity == loaded.publications[0].probability_hash
    with pytest.raises(D25ProbabilityModelInvalidError, match="target_mismatch"):
        LoadD25ScoringProfile(model_root, "v1", _OTHER)
    directory = profile / "d25"
    model_path = directory / "model.json"
    metadata_path = directory / "metadata.json"
    assert set(json.loads(model_path.read_text())) == {"models"}
    model_path.write_text(json.dumps({"utility": {}, "probability": {}}), encoding="utf-8")
    with pytest.raises(D25ProbabilityModelInvalidError, match="retrain_required"):
        LoadD25ScoringProfile(model_root, "v1", _TARGET)
    assert ReadD25ProbabilityReceipt(model_root, "v1", binding) is None
    # Maintenance checks metadata separately from a full numerical load.
    assert ReadD25Metadata(model_root, "v1", cancel_requested=lambda: False) == (binding, loaded.publications[0])
    backup = model_root / (".v1.d25.replaced." + "c" * 32)
    directory.rename(backup)
    with pytest.raises(ValueError):
        RecoverD25ProbabilityModel(model_root, "v1")
    assert not directory.exists() and backup.exists()
    backup.rename(directory)
    PublishD25Probability(model_root, model)
    metadata = json.loads(metadata_path.read_text())
    metadata["calibration"]["intercept"] = 11.0
    metadata_path.write_text(json.dumps(metadata), encoding="utf-8")
    with pytest.raises(D25ProbabilityModelInvalidError, match="retrain_required"):
        ReadD25Metadata(model_root, "v1", cancel_requested=lambda: False)


def test_v3_ranker_groups_complete_days_across_industries_and_sql_batches(tmp_path: Path) -> None:
    profile = StandardD25Profile("v3")
    contract = profile.heads[0]
    width = len(contract.feature_positions)
    split = BuildProfileDiagnosticPlan(
        _CALENDAR, source_cutoff=_CALENDAR[-1], fit_sessions=2,
        algorithm=profile.algorithm, history_sessions=profile.history_sessions,
    )
    with SQLiteTrainingSampleIndex(
        tmp_path / "samples.sqlite3", contract.feature_manifest.names,
        sqlite_policy=SQLitePolicyFixture(), sample_settings=TrainingSampleSettingsFixture(matrix_memory_bytes=1),
    ) as samples:
        samples.add_final(
            TrainingSample(
                f"{600000 + i:06d}", day, "main", "A" if i % 2 else "B", 1e7,
                (float(i),) * width, i % 2 if i < count else None,
            )
            for day, count in zip(split.fitting_dates, (257, 5), strict=True)
            for i in reversed(range(count + 1))
        )
        samples.prepare_for_model_fitting(split)
        with samples.d25_market_data(contract, "training", split.fitting_dates, lambda: None) as (matrix, groups):
            assert groups == (257, 5)
            assert matrix.features[:, 0].tolist() == [*range(257), *range(5)]
            assert matrix.labels.tolist() == [int(value) % 2 for value in matrix.features[:, 0]]
        with pytest.raises(ValueError, match="training_holdout_is_sealed"), samples.d25_market_data(
            contract, "holdout", split.fitting_dates, lambda: None,
        ):
            pytest.fail("sealed data was opened")
        assert not tuple(tmp_path.glob("sample-fit-*"))


@pytest.mark.parametrize("single_class", (False, True))
def test_d25_releases_industry_arrays_before_allocating_the_next_matrix(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, single_class: bool,
) -> None:
    from trader.training.infra import sample_index

    profile = StandardD25Profile("v2")
    contract = profile.heads[0]
    split = BuildProfileDiagnosticPlan(
        _CALENDAR, source_cutoff=_CALENDAR[-1], fit_sessions=10,
        algorithm=profile.algorithm, history_sessions=profile.history_sessions, v2_window=_V2_WINDOW,
    )
    assert split.warmup_dates == _CALENDAR[-97:-61]
    assert split.fitting_dates == _CALENDAR[-61:-51]
    assert split.calibration_dates == _CALENDAR[-46:-28]
    assert split.validation_dates == _CALENDAR[-23:-5]
    parameters = LightGBMFittingParameters(10, 0.1, 3, 7, 2, 8, None, 63, 16, 7)
    binding = BindDiagnosticRun("v2", replace(_BINDING, v2_window=_V2_WINDOW))
    request = D25EventFitRequest("v2", contract, split, parameters, 1, binding)
    allocate = sample_index._empty_matrix
    arrays: list[weakref.ReferenceType[np.ndarray]] = []

    def observed(
        rows: int, width: int, name: str, directory: Path | None, resources: ExitStack,
    ) -> sample_index.TrainingSampleMatrix:
        assert all(ref() is None for ref in arrays)
        matrix = allocate(rows, width, name, directory, resources)
        arrays.extend((weakref.ref(matrix.features), weakref.ref(matrix.labels)))
        return matrix

    monkeypatch.setattr(sample_index, "_empty_matrix", observed)
    with SQLiteTrainingSampleIndex(
        tmp_path / "samples.sqlite3", contract.feature_manifest.names,
        sqlite_policy=SQLitePolicyFixture(), sample_settings=TrainingSampleSettingsFixture(matrix_memory_bytes=1024**2),
    ) as samples:
        samples.add_final(
            TrainingSample(
                str(600000 + offset + i), day, "main", industry, 1e7, (float(i % 2),) * len(contract.feature_positions),
                0 if single_class else (2 - i % 3 if day in split.calibration_dates else i % 3),
            )
            for day in (*split.fitting_dates, *split.calibration_dates, *split.validation_dates)
            for industry, offset in (("first", 0), ("second", 100))
            for i in range(16)
        )
        samples.prepare_for_model_fitting(split)
        if single_class:
            with pytest.raises(ValueError, match="d25_probability_industry_labels_insufficient"):
                FitD25Probability(samples, request, lambda: None)
        else:
            assert len(FitD25Probability(samples, request, lambda: None).industry_models) == 2
    assert len(arrays) == 4 and all(ref() is None for ref in arrays)


@pytest.mark.parametrize(("profile_id", "single_class"), (("v2", False), ("v3", False), ("v5", False), ("v3", True)))
def test_d25_models_fit_publish_recover_and_score_three_classes(
    tmp_path: Path, profile_id: ScoringProfileId, single_class: bool,
) -> None:
    profile = StandardD25Profile(profile_id)
    contract = profile.heads[0]
    width = len(contract.feature_positions)
    binding = replace(_BINDING, v2_window=_V2_WINDOW if profile_id == "v2" else None)
    split = BuildProfileDiagnosticPlan(
        _CALENDAR, source_cutoff=_CALENDAR[-1], fit_sessions=10,
        algorithm=profile.algorithm, history_sessions=profile.history_sessions, v2_window=binding.v2_window,
    )
    assert len(split.warmup_dates) == (36 if profile_id == "v2" else 61)
    industry = "capco:J66货币金融服务"
    labels = (0,) * 4 + (1,) * 4 + (2,) * 8

    parameters = {
        "v2": LightGBMFittingParameters(10, 0.1, 3, 7, 2, 8, None, 63, 16, 7),
        "v3": LightGBMFittingParameters(None, 0.1, 3, 7, 2, 8, 3, 63, 16, 7),
        "v5": TraFittingParametersFixture(minimum_industry_training_rows=10),
    }[profile_id]
    request = D25EventFitRequest(profile_id, contract, split, parameters, 1, BindDiagnosticRun(profile_id, binding))
    if profile_id == "v5":
        pytest.importorskip("torch")
    from trader.training.infra.tra.network import PreserveTraRuntime

    updates = []

    def cancelled() -> None:
        raise InterruptedError("training_cancelled")

    with SQLiteTrainingSampleIndex(
        tmp_path / "samples.sqlite3",
        contract.feature_manifest.names,
        sqlite_policy=SQLitePolicyFixture(),
        sample_settings=TrainingSampleSettingsFixture(matrix_memory_bytes=1),
    ) as samples:
        samples.add_final(
            TrainingSample(
                f"{600000 + position:06d}", day, "main", industry, 1e7,
                (float(label * 2 - 1),) * width,
                (0 if single_class else 2 - label) if day in split.calibration_dates else label,
            )
            for day in (*split.fitting_dates, *split.early_stopping_dates, *split.calibration_dates, *split.validation_dates)
            for position, label in enumerate(labels)
        )
        samples.add_final((
            TrainingSample("699999", split.validation_dates[0], "main", "uncovered", 1e7,
                           (0.0,) * width, 0),
            TrainingSample("699998", split.validation_dates[0], "main", industry, 1e7,
                           (0.0,) * width, None),
        ))
        samples.prepare_for_model_fitting(split)
        with PreserveTraRuntime():
            if single_class:
                with pytest.raises(D25ProbabilityCalibrationError, match="calibration_labels_insufficient"):
                    FitD25Probability(samples, request, lambda: None, progress=updates.append)
                assert [event.state for event in updates if event.stage == "model_calibration"] == ["started", "failed"]
                assert not tuple(tmp_path.glob("sample-fit-*"))
                return
            model = FitD25Probability(samples, request, lambda: None, progress=updates.append)
        assert not tuple(tmp_path.glob("sample-fit-*"))
        with pytest.raises(InterruptedError, match="training_cancelled"):
            FitD25Probability(samples, request, cancelled)
        assert not tuple(tmp_path.glob("sample-fit-*"))
    assert (updates[-1].stage, updates[-1].state) == ("model_calibration", "completed")
    assert any(event.stage == "event_model_fit" and event.completed_units == 1 for event in updates)
    if profile_id == "v3":
        assert model.industry_models[0][0] == ""
        assert isinstance(model.industry_models[0][1], D25TreeModel)
        assert model.fitting_dates == (*split.fitting_dates, *split.early_stopping_dates)
    if profile_id == "v5":
        assert {event.fit_detail.epoch for event in updates if event.fit_detail and event.fit_detail.phase == "training"} == set(range(1, 11))
        assert tuple(c.epoch for c in model.assessment.checkpoints) == (6, 10)
        with pytest.raises(ValueError, match="d25_checkpoint_assessment_invalid"):
            replace(model.assessment, checkpoints=model.assessment.checkpoints[1:])
        assert all(c.seats == len(split.validation_dates) * 4 for c in model.assessment.checkpoints)
        assert model.assessment.checkpoints[-1].brier == model.assessment.brier
        assert model.assessment.checkpoints[-1].log_loss == model.assessment.log_loss
    else:
        assert not model.assessment.checkpoints
    root = tmp_path / "models"
    assert model.calibration.downside is not None
    if profile_id == "v2":
        assert model.calibration.slope == 1.0 and model.calibration.method == "fixed_negative"
    identity = PublishD25Probability(root, model)
    assert len(identity) == 64
    (root / profile_id / "d25").rename(root / (f".{profile_id}.d25.replaced." + "a" * 32))
    RecoverD25ProbabilityModel(root, profile_id)
    receipt = ReadD25ProbabilityReceipt(root, profile_id, model.binding)
    assert receipt == model.receipt(identity) and receipt.model_count == 1
    assessment = model.assessment
    assert assessment.scored_dates == split.validation_dates and assessment.baseline_brier == 0.25
    expected = len(labels) * len(split.validation_dates)
    assert assessment.scored_rows == expected + (profile_id == "v3")
    assert assessment.positive_rows == expected // 2
    assert assessment.labeled_rows == expected + 1 and assessment.sample_rows == assessment.labeled_rows + 1
    assert assessment.brier is not None and 0 <= assessment.brier <= 1
    with PreserveTraRuntime():
        loaded = LoadD25ScoringProfile(root, profile_id, _TARGET)
        predictor = loaded.heads[Strategy.D25].predictor
        assert predictor.model_hash == identity == loaded.publications[0].probability_hash
        assert predictor.model_id == D25_MODEL_IDS[profile_id]
        sequence = ModelPriceVolumeSequence("600005", _CALENDAR[:61], (1.0,) * 360, "test") if profile_id == "v5" else None
        item = ModelInput("600005", (1.0,) * (5 if profile_id == "v5" else width), industry, sequence)
        prediction, = predictor.predict((item,))
        assert prediction.has_valid_probability and prediction.has_valid_rank == (profile_id == "v3")
        assert prediction.downside_probability is not None and prediction.neutral_probability is not None
        assert prediction.target_probability is not None
        assert sum((prediction.downside_probability, prediction.neutral_probability,
                    prediction.target_probability)) == pytest.approx(1.0)
        if profile_id == "v3":
            assert predictor.predict((replace(item, industry="uncovered"),)) == (prediction,)
        else:
            with pytest.raises(ValueError, match="industry_model_missing"):
                predictor.predict((replace(item, industry="uncovered"),))
