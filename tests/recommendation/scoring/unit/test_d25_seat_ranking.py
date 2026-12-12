"""D25 production admission, fixed seats and ranking identity across all four profiles."""

from dataclasses import replace
from datetime import timedelta

import pytest

from tests.helpers.recommendation.publication.tomorrow_projection import (
    EVALUATED_AT,
    _native_input,
    _verified_feature,
    _with_model_features,
)
from tests.helpers.recommendation.runtime.input_runtime import PolicyFixture
from tests.helpers.recommendation.scoring_helpers import BuildTestProfile
from trader.recommendation.application.pipeline.final_selection.freeze_projection import (
    BuildScoredLocal,
    ScoredProjectionInputs,
)
from trader.recommendation.application.ports.loaded_profile import ModelPrediction
from trader.recommendation.application.ports.scoring import D25NativeInput
from trader.recommendation.domain.market.models import Board, ModelIndustryReference
from trader.recommendation.domain.market.v1.features import LEARNED_RANK_FEATURE_IDS
from trader.recommendation.domain.market.v5.features import ModelPriceVolumeSequence
from trader.recommendation.domain.outcomes.prediction_target import PredictionTarget
from trader.recommendation.domain.publication.freeze_identity import VisibleScoredSeats
from trader.recommendation.domain.publication.models import Strategy
from trader.recommendation.domain.scoring.residualization import TRAINED_HEAD_EXPOSURE_CONTRACT
from trader.recommendation.domain.selection.execution_cost import ExecutionCostPolicy
from trader.recommendation.infra.scoring.profile_factory import BuildProfileScoring


class _D25Predictor:
    model_hash = "a" * 64
    exposure_contract = TRAINED_HEAD_EXPOSURE_CONTRACT
    industry_ids = ("capco:A", "capco:B")
    missing_rank = False
    missing_probability = False
    partial_probability = False

    def __init__(self, profile):
        self.profile_id = profile
        self.model_id = {
            "v1": "learned_rank_and_l2_logistic",
            "v2": "d25_industry_lightgbm_and_lightgbm_binary",
            "v3": "d25_industry_ridge_and_lambdarank",
            "v5": "d25_industry_tcn_and_tcn_bce",
        }[profile]
        self.feature_ids = LEARNED_RANK_FEATURE_IDS if profile == "v1" else ("qfq_return_3d", "qfq_return_5d")

    def predict(self, inputs):
        predictions = []
        for item in inputs:
            index = int(item.code[-3:])
            probability = 0.5 if self.profile_id == "v3" else index / 12
            if self.partial_probability and index in (1, 2):
                probability = None if index == 1 else 0
            predictions.append(ModelPrediction(
                item.code,
                0.0 if index in (0, 11) else 0.02,
                rank_raw=float(index) if self.profile_id == "v3" and not self.missing_rank else None,
                target_probability=None if self.missing_probability else probability,
            ))
        return tuple(predictions)


def _features(factory):
    dates = tuple(EVALUATED_AT.date() - timedelta(days=61 - index) for index in range(61))
    result = []
    for index in range(12):
        code = f"{('600', '300', '688')[index // 4]}{index:03d}"
        feature = _with_model_features(_verified_feature(factory(code, EVALUATED_AT)), index)
        result.append(replace(
            feature,
            quote=replace(feature.quote, board=(Board.MAIN, Board.CHINEXT, Board.STAR)[index // 4]),
            history_days=251,
            model_industry=ModelIndustryReference(
                _D25Predictor.industry_ids[index % 2], "中国上市公司协会上市公司行业分类标准",
                EVALUATED_AT.date(), "fixture", "fixture",
            ),
            model_sequence=ModelPriceVolumeSequence(code, dates, (0.01,) * 360, "fixture"),
            values={**feature.values, **dict.fromkeys(LEARNED_RANK_FEATURE_IDS, 1.0), "entry_quality": 95.0 - index},
        ))
    return tuple(result)


def _scoring(predictor):
    return BuildProfileScoring(
        predictor.profile_id,
        BuildTestProfile(predictor, Strategy.D25),
        history_sessions=251,
        model_failure="",
        cost_policy=ExecutionCostPolicy(0.002, 1.0),
        maintenance=None,
        tomorrow_target=PredictionTarget(Strategy.TOMORROW, 500),
        d25_target=PredictionTarget(Strategy.D25, 100),
    )


@pytest.mark.parametrize(("profile", "scale"), (
    ("v1", "weighted_evidence_quality_0_100"),
    ("v2", "model_prediction_percentile_0_100"),
    ("v3", "learned_rank_percentile_0_100"),
    ("v5", "model_prediction_percentile_0_100"),
))
def test_d25_fixed_six_use_the_profile_signal_across_industries(application_feature_factory, profile, scale):
    policy = PolicyFixture()
    weights = {
        board: {name: float(name == "entry_quality") for name in components}
        for board, components in policy.board_local_strategy_weights[Strategy.D25].items()
    }
    policy = replace(policy, board_local_strategy_weights={**policy.board_local_strategy_weights, Strategy.D25: weights})
    features = _features(application_feature_factory)
    predictor = _D25Predictor(profile)
    projection = BuildScoredLocal(
        _native_input(tuple(reversed(features)), D25NativeInput),
        policy,
        sequence=1,
        runtime=ScoredProjectionInputs(model_scoring=_scoring(predictor)),
    )
    seats = VisibleScoredSeats(projection.local)
    expected = (1, 2, 3, 4, 5, 6) if profile == "v1" else (10, 9, 8, 7, 6, 5)
    assert tuple(item.code for item in seats) == tuple(features[index].quote.code for index in expected)
    assert tuple(item.local_score for item in seats) == tuple(95.0 - index for index in expected)
    versions = dict(projection.local.input_versions)
    assert versions["score_scale"] == scale
    assert versions["score_model_id"] == predictor.model_id
    if profile == "v1":
        assert all(item.final_score == item.local_score for item in seats)
        assert "rank_population" not in versions
    else:
        assert seats[0].final_score == 90.91
        assert versions["rank_population"]


def test_d25_v1_excludes_only_missing_logistic_and_retains_zero_and_fixed_costs(application_feature_factory):
    predictor = _D25Predictor("v1")
    scoring = _scoring(predictor)
    features = _features(application_feature_factory)
    complete = scoring.score(Strategy.D25, features)
    predictor.partial_probability = True
    partial = scoring.score(Strategy.D25, features)
    assert partial.missing_codes == (features[1].quote.code,)
    assert partial.diagnostics.keys() == complete.diagnostics.keys() - set(partial.missing_codes)
    assert partial.diagnostics[features[2].quote.code].target_probability == 0.0
    assert partial.cost_reference_version == complete.cost_reference_version
    assert all(
        diag.estimated_cost_pct == complete.diagnostics[code].estimated_cost_pct
        for code, diag in partial.diagnostics.items()
    )
    projection = BuildScoredLocal(
        _native_input(features, D25NativeInput),
        PolicyFixture(),
        sequence=1,
        runtime=ScoredProjectionInputs(model_scoring=scoring),
    )
    seats = VisibleScoredSeats(projection.local)
    assert len(seats) == 6
    assert features[1].quote.code not in {item.code for item in seats}
    zero = next(item for item in seats if item.code == features[2].quote.code)
    assert zero.target_probability == 0.0
    restored = replace(zero, model_diagnostics=replace(zero.model_diagnostics, target_probability=0.0))
    assert replace(
        projection.local,
        items=tuple(restored if item.code == zero.code else item for item in projection.local.items),
    ).content_hash == projection.local.content_hash


@pytest.mark.parametrize(("profile", "missing"), (
    ("v1", "probability"), ("v2", "probability"), ("v3", "probability"), ("v3", "rank"), ("v5", "probability"),
))
def test_d25_incomplete_model_output_closes_admission(application_feature_factory, profile, missing):
    predictor = _D25Predictor(profile)
    predictor.missing_rank = missing == "rank"
    predictor.missing_probability = missing == "probability"
    with pytest.raises(ValueError, match="incomplete population|target probability|raw score"):
        _scoring(predictor).score(Strategy.D25, _features(application_feature_factory))
