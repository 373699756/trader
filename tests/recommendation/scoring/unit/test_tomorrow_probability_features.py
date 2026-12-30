from dataclasses import replace
from datetime import timedelta
from math import prod

import numpy as np
import pytest

from tests.helpers.recommendation.publication.tomorrow_projection import EVALUATED_AT, _native_input, _verified_feature
from tests.helpers.recommendation.runtime.input_runtime import PolicyFixture
from trader.download.domain.history_revision import HistoryTrainingPoint, HistoryTrainingRow
from trader.recommendation.application.pipeline.final_selection.freeze_projection import (
    BuildScoredLocal,
    ScoredProjectionInputs,
)
from trader.recommendation.application.pipeline.local_score.model_router import ModelScoringRouter
from trader.recommendation.application.pipeline.local_score.tomorrow_probability import (
    BuildQuoteFeatures,
    TomorrowProbabilityCapability,
)
from trader.recommendation.application.ports.loaded_profile import ModelScoringContext, ModelScoringDeadlineError
from trader.recommendation.application.tomorrow.v1.plan import V1_TOMORROW_PLAN
from trader.recommendation.application.tomorrow.v2.plan import V2_TOMORROW_PLAN
from trader.recommendation.application.tomorrow.v3.plan import V3_TOMORROW_PLAN
from trader.recommendation.application.tomorrow.v5.plan import V5_TOMORROW_PLAN
from trader.recommendation.domain.market.history_alignment import ModelHistoryQuality
from trader.recommendation.domain.market.return_probabilities import ReturnProbabilities
from trader.recommendation.domain.market.tomorrow_probability import (
    TOMORROW_FEATURE_NAMES,
    TOMORROW_SEQUENCE_FEATURE_NAMES,
)
from trader.recommendation.domain.market.v5.features import (
    SEQUENCE_CHANNELS,
    SEQUENCE_STEPS,
    CalculatePriceVolumeSequence,
    ModelPriceVolumeSequence,
    PriceVolumePoint,
)
from trader.recommendation.domain.outcomes.prediction_target import PredictionTarget
from trader.recommendation.domain.publication.models import Strategy
from trader.recommendation.domain.publication.preview import PreviewContext
from trader.training.domain.probability_calibration import ProbabilityCalibration
from trader.training.domain.tomorrow_probability import TomorrowDiagnosticAssessment, TomorrowEpochAssessment
from trader.training.infra.tra.settings import TraArchitecture
from trader.training.infra.tra.tensors import TraTensor, TensorShapes
from trader.training.infra.tomorrow.dates import TomorrowDateWindows
from trader.training.infra.tomorrow.probability_model import LoadedTomorrowProbabilityModel, TomorrowProbabilityModel
from trader.training.infra.tomorrow.training import _collect_samples
from trader.training.infra.tomorrow.v5.model import LoadTomorrowNetwork, TomorrowTraModel


class _RecordingPredictor:
    identity = "a" * 64

    def __init__(self) -> None:
        self.batches: list[tuple[tuple[float, ...], ...]] = []

    def predict_probability(self, features: tuple[float, ...]) -> float:
        return 0.75

    def predict_probabilities(self, rows: tuple[tuple[float, ...], ...]) -> tuple[ReturnProbabilities, ...]:
        self.batches.append(rows)
        return tuple(ReturnProbabilities(0.1, 0.15, self.predict_probability(row)) for row in rows)


@pytest.mark.parametrize("invalid", (None, False, True, float("nan"), float("inf"), -0.01, 1.01))
def test_v1_tomorrow_omits_only_invalid_probabilities(application_feature_factory, monkeypatch, invalid):
    base = application_feature_factory("600000", EVALUATED_AT)
    quote = replace(base.quote, open_price=10.0, high=12.0, low=9.0, price=11.0, volume=2_000_000.0)
    features = tuple(replace(base, quote=replace(quote, code=code)) for code in ("600002", "600001", "600000"))
    predictor = _RecordingPredictor()
    monkeypatch.setattr(predictor, "predict_probabilities", lambda rows: (
        ReturnProbabilities(0.5, 0.5, 0.0), invalid, ReturnProbabilities(0.0, 0.0, 1.0),
    ))
    target = PredictionTarget(Strategy.TOMORROW, 500)
    batch = TomorrowProbabilityCapability(V1_TOMORROW_PLAN, predictor, target).score(features)
    assert batch.missing_codes == ("600001",)
    assert batch.eligible_input_codes == frozenset({"600000", "600001", "600002"})
    assert tuple((item.code, item.probability) for item in batch.predictions) == (("600000", 0.0), ("600002", 1.0))
    assert tuple(batch.diagnostics) == ("600000", "600002")


def test_tomorrow_probability_batch_errors_still_block_scoring(application_feature_factory, monkeypatch):
    base = application_feature_factory("600000", EVALUATED_AT)
    quote = replace(base.quote, open_price=10.0, high=12.0, low=9.0, price=11.0, volume=2_000_000.0)
    feature = replace(base, quote=quote)
    predictor = _RecordingPredictor()
    v1 = TomorrowProbabilityCapability(V1_TOMORROW_PLAN, predictor)
    monkeypatch.setattr(predictor, "predict_probabilities", lambda rows: (None,))
    with pytest.raises(ValueError, match="invalid_return_probabilities"):
        TomorrowProbabilityCapability(V2_TOMORROW_PLAN, predictor).score((feature,))
    with pytest.raises(ValueError, match="wrong batch size"):
        v1.score((feature, replace(feature, quote=replace(feature.quote, code="600001"))))
    monkeypatch.setattr(predictor, "predict_probabilities", lambda rows: (None, ReturnProbabilities(0.5, 0.25, 0.25)))
    with pytest.raises(ValueError, match="batch identity"):
        v1.score((feature, feature))


@pytest.mark.parametrize("profile", ("v1", "v2", "v3", "v5"))
def test_each_tomorrow_profile_supplies_the_model_input_contract(profile, application_feature_factory):
    feature = application_feature_factory("600001", EVALUATED_AT)
    quote = replace(feature.quote, open_price=10.0, high=12.0, low=9.0, price=11.0, volume=2_000_000.0)
    dates = tuple(EVALUATED_AT.date() - timedelta(days=61 - index) for index in range(61))
    values = tuple(index / 1000 for index in range(SEQUENCE_STEPS * len(SEQUENCE_CHANNELS)))
    sequence = ModelPriceVolumeSequence(quote.code, dates, values, "published-history")
    feature = replace(feature, quote=quote, model_sequence=sequence if profile == "v5" else None)
    predictor = _RecordingPredictor()
    capability = TomorrowProbabilityCapability(
        {"v1": V1_TOMORROW_PLAN, "v2": V2_TOMORROW_PLAN, "v3": V3_TOMORROW_PLAN, "v5": V5_TOMORROW_PLAN}[profile], predictor,
    )

    assert capability.history_required_sessions == (61 if profile == "v5" else 20)
    assert capability.is_input_eligible(feature)
    assert capability.score((feature,)).missing_codes == ()
    row = predictor.batches[0][0]
    base = BuildQuoteFeatures(feature)
    assert base is not None
    assert row[0] == pytest.approx(0.1)
    if profile == "v5":
        assert len(row) == len(TOMORROW_SEQUENCE_FEATURE_NAMES) == 366
        assert row == tuple(np.asarray((*base, *sequence.values), dtype=np.float32).tolist())
    elif profile == "v3":
        assert len(row) == 10 and row[:6] == base
        assert np.isnan(row[6:]).all()
    else:
        assert len(row) == len(TOMORROW_FEATURE_NAMES) == 6
        assert row == base


@pytest.mark.parametrize("precision", ("float32", "float64"))
def test_v5_tomorrow_standardizes_the_same_row_as_training(application_feature_factory, precision):
    torch = pytest.importorskip("torch")
    from trader.training.infra.tra.network import PreserveTraRuntime

    days = tuple(EVALUATED_AT.date() + timedelta(days=index - 61) for index in range(63))
    target = PredictionTarget(Strategy.TOMORROW, 500)
    rows = tuple(
        HistoryTrainingRow("600001", day, "main", None, HistoryTrainingPoint(
            day, 11., 20_000_000., 10., 12., 9., 2_000_000.,
            raw_open=10., raw_high=12., raw_low=9., raw_close_price=11., raw_preclose=11.,
        ), "complete")
        for day in days
    )
    samples = _collect_samples(rows, days, 1, lambda: None, target, warmup=61, source_identity="a" * 64)
    feature = application_feature_factory("600001", EVALUATED_AT)
    quote = replace(feature.quote, open_price=10., high=12., low=9., price=11., volume=2_000_000.)
    sequence = CalculatePriceVolumeSequence(
        quote.code, tuple(PriceVolumePoint(day, 10., 12., 9., 11., 2_000_000., 20_000_000.) for day in days[:-2]),
        expected_dates=days[:-2], source_identity="a" * 64,
    )
    feature = replace(feature, quote=quote, model_sequence=sequence)
    means = tuple(samples.features[:1][0].tolist())
    assert V5_TOMORROW_PLAN.build_features(feature) == means

    # Centering on the training row must give a zero logit for a network with no biases.
    architecture = TraArchitecture(4, precision, 3)
    tensors = tuple(
        TraTensor(
            name, shape,
            ((0.,) * (2 * shape[1]) + (1.,) * shape[1]) * architecture.experts
            if name == "experts.weight" else (float("weight" in name),) * prod(shape),
        )
        for name, shape in TensorShapes(len(TOMORROW_FEATURE_NAMES), architecture)
    )
    tra = TomorrowTraModel(means, (0.5,) * len(means), 0., tensors, architecture)
    calibration = ProbabilityCalibration(
        "fitted", 1., 0., 1., 4, 2, 0.5, False, ProbabilityCalibration("fitted", 1., 0., 1., 2, 1, 0.5, False),
    )
    model = TomorrowProbabilityModel(
        "v5", target, "a" * 64, "b" * 64, days[25:35], days[40:60], calibration, None, None, tra,
        windows=TomorrowDateWindows(10), training_calendar=days[:61],
        fit_settings_hash="c" * 64, early_stopping_dates=(), source_cutoff=days[60], trained_at=EVALUATED_AT,
        diagnostic=TomorrowDiagnosticAssessment(
            "d" * 64, days[:10], (), days[15:35], days[40:60], 2, 1, 0.25, 1, 2, 0, calibration, 0.25,
            0.25, 0.25, 1.,
            tuple(TomorrowEpochAssessment(epoch, 0.25, 0.25, 0.25, 1., 1, 2, 0, 0.) for epoch in (6, 12, 18)),
        ),
    )
    with PreserveTraRuntime(), torch.random.fork_rng(devices=[]):
        loaded = LoadedTomorrowProbabilityModel("e" * 64, model, None, LoadTomorrowNetwork(tra))
        base = BuildQuoteFeatures(feature)
        assert base is not None
        assert loaded.predict_probability((*base, *sequence.values)) != pytest.approx(1 / 3, abs=1e-12)
        result = TomorrowProbabilityCapability(V5_TOMORROW_PLAN, loaded, target).score((feature,))
    assert result.predictions[0].probability == pytest.approx(1 / 3)


def test_v5_projection_reuses_input_eligibility_and_checks_unsubmitted_candidates(application_feature_factory):
    base = _verified_feature(application_feature_factory("600001", EVALUATED_AT))
    dates = tuple(EVALUATED_AT.date() - timedelta(days=61 - index) for index in range(61))
    sequence = ModelPriceVolumeSequence("600001", dates, (0.1,) * 360, "published-history")
    valid = replace(base, quote=replace(base.quote, volume=2_000_000.0), history_days=61, model_sequence=sequence)
    missing = replace(valid, quote=replace(valid.quote, code="600002"), model_sequence=None)
    suspended = replace(
        valid,
        quote=replace(valid.quote, code="600003", is_suspended=True),
        model_sequence=replace(sequence, code="600003"),
    )
    built = []

    def build(feature):
        built.append(feature.quote.code)
        return V5_TOMORROW_PLAN.build_features(feature)

    capability = TomorrowProbabilityCapability(
        replace(V5_TOMORROW_PLAN, build_features=build), _RecordingPredictor(), PredictionTarget(Strategy.TOMORROW, 500),
    )
    scoring = ModelScoringRouter("v5", {Strategy.TOMORROW: capability})
    projection = BuildScoredLocal(
        _native_input((valid, missing, suspended)),
        PolicyFixture(),
        sequence=1,
        runtime=ScoredProjectionInputs(model_scoring=scoring),
    )
    assert sorted(built) == ["600001", "600002", "600003"]
    assert projection.input_quality.history_covered_count == 2
    assert tuple(code for code, _ in projection.model_diagnostics) == ("600001",)


def test_v5_tomorrow_keeps_incomplete_or_wrong_session_sequences_unready(application_feature_factory):
    feature = application_feature_factory("600001", EVALUATED_AT)
    quote = replace(feature.quote, open_price=10.0, high=12.0, low=9.0, price=11.0, volume=2_000_000.0)
    dates = tuple(EVALUATED_AT.date() - timedelta(days=61 - index) for index in range(61))
    values = (0.1,) * (SEQUENCE_STEPS * len(SEQUENCE_CHANNELS))
    sequence = ModelPriceVolumeSequence(quote.code, dates, values, "published-history")
    started = EVALUATED_AT + timedelta(days=2)
    preview = PreviewContext("tomorrow-preview", EVALUATED_AT.date(), started)
    feature = replace(feature, quote=quote, observed_at=started, preview_context=preview)
    predictor = _RecordingPredictor()
    capability = TomorrowProbabilityCapability(V5_TOMORROW_PLAN, predictor)

    assert capability.is_input_eligible(replace(feature, model_sequence=sequence))
    invalid_inputs = (
        feature,
        replace(feature, model_sequence=replace(sequence, code="600002")),
        replace(feature, model_sequence=replace(sequence, values=(1e39, *values[1:]))),
        replace(feature, model_sequence=replace(sequence, dates=(*dates[:-1], preview.market_trade_date))),
        replace(feature, model_sequence=sequence, model_history_quality=ModelHistoryQuality("history_model_date_mismatch")),
        replace(feature, model_sequence=sequence, quote=replace(quote, source_time=started)),
    )
    for invalid in invalid_inputs:
        assert not capability.is_input_eligible(invalid)
        assert capability.score((invalid,)).missing_codes == (quote.code,)
    assert predictor.batches == []


@pytest.mark.parametrize(("budget_seconds", "expected_batch_sizes"), ((0.0, ()), (1.0, (256,)), (3.0, (256, 1))))
def test_v5_tomorrow_bounds_native_batches_and_discards_expired_results(
    budget_seconds, expected_batch_sizes, application_feature_factory,
):
    current_time = 0.0

    class _TimedPredictor(_RecordingPredictor):
        def predict_probabilities(self, rows: tuple[tuple[float, ...], ...]) -> tuple[ReturnProbabilities, ...]:
            nonlocal current_time
            current_time += 1.0
            return super().predict_probabilities(rows)

    feature = application_feature_factory("600001", EVALUATED_AT)
    quote = replace(feature.quote, open_price=10.0, high=12.0, low=9.0, price=11.0, volume=2_000_000.0)
    dates = tuple(EVALUATED_AT.date() - timedelta(days=61 - index) for index in range(61))
    values = (0.1,) * (SEQUENCE_STEPS * len(SEQUENCE_CHANNELS))
    features = tuple(
        replace(
            feature,
            quote=replace(quote, code=code),
            model_sequence=ModelPriceVolumeSequence(code, dates, values, "published-history"),
        )
        for code in (f"{600000 + index}" for index in range(257))
    )
    predictor = _TimedPredictor()
    capability = TomorrowProbabilityCapability(V5_TOMORROW_PLAN, predictor, monotonic=lambda: current_time)
    context = ModelScoringContext(time_budget_seconds=budget_seconds)

    if budget_seconds < 2.0:
        with pytest.raises(ModelScoringDeadlineError, match="tomorrow_v5_model_scoring_deadline"):
            capability.score(features, context=context)
    else:
        assert len(capability.score(features, context=context).diagnostics) == len(features)
    assert tuple(len(batch) for batch in predictor.batches) == expected_batch_sizes
