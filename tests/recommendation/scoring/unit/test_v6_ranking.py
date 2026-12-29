from collections.abc import Callable
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from tests.helpers.recommendation.publication.tomorrow_projection import (
    EVALUATED_AT,
    PROJECT_ROOT,
    _native_input,
    _verified_feature,
)
from trader.infra.settings.data_paths import DataPaths
from trader.infra.sqlite_policy import SQLiteIoPolicy
from trader.recommendation.application.pipeline.final_selection.freeze_projection import (
    BuildScoredLocal,
    ScoredProjectionInputs,
)
from trader.recommendation.application.pipeline.freeze_publish.freeze_events import (
    BuildFreezeCommitted,
    FreezeObservation,
)
from trader.recommendation.application.pipeline.local_score.model_router import ModelScoringRouter
from trader.recommendation.application.pipeline.local_score.tomorrow_probability import (
    TomorrowProbabilityCapability,
    TomorrowScoringPlan,
)
from trader.recommendation.application.tomorrow.v1.plan import V1_TOMORROW_PLAN
from trader.recommendation.application.tomorrow.v2.plan import V2_TOMORROW_PLAN
from trader.recommendation.application.tomorrow.v3.plan import V3_TOMORROW_PLAN
from trader.recommendation.domain.market.models import FeatureSnapshot
from trader.recommendation.domain.outcomes.prediction_target import PredictionTarget
from trader.recommendation.domain.publication.freeze_identity import ScoredFreeze
from trader.recommendation.domain.publication.model_use import ModelUse
from trader.recommendation.domain.publication.models import Strategy
from trader.recommendation.domain.scoring.profile_identity import ScoringProfileId, TomorrowScoreScale
from trader.recommendation.domain.v6_ranking import RankV6Candidates, V6Candidate, V6SourceError
from trader.recommendation.infra.policy_settings import BuildRecommendationPolicy
from trader.recommendation.infra.settings.loading import LoadStrategySettings
from trader.recommendation.infra.v6_sources import RankV6Observations, V6SourceReader
from trader.training.application.research_audit import (
    CommittedResearchAudit,
    PointInTimePopulationHash,
    PrepareResearchAuditFactory,
    ResearchCandidateAudit,
    ResearchDecisionAudit,
    ResearchFreezeSetAudit,
    ResearchPopulationAudit,
)
from trader.training.domain.model_quality import ModelQuality
from trader.training.domain.probability_calibration import ProbabilityCalibration

_NOW = datetime(2026, 12, 28, 14, 50, tzinfo=ZoneInfo("Asia/Shanghai"))
_DAY = _NOW.date()
_TARGET = PredictionTarget(Strategy.TOMORROW, 500)
_RISKS = (
    "major_shareholder_reduction", "financial_fraud_history", "official_investigation_history",
    "major_illegal_history", "fund_occupation_history", "illegal_guarantee_history", "forced_delisting_risk",
    "unlock_risk", "pledge_risk", "financial_deterioration",
)


def _observation(
    profile: ScoringProfileId, *, batch: str = "m1", receipt: datetime = _NOW, local: float = 40.0,
    omit_refresh: bool = False,
) -> FreezeObservation:
    digest = profile[-1] * 64
    versions = (
        ("execution_mode", "production"), ("production_authority", "true"), ("scoring_profile", profile),
        ("native", "native-" + profile), ("score_scale", TomorrowScoreScale(profile)),
        ("prediction_target", _TARGET.identity), ("score_model_id", digest), ("score_contract_hash", digest),
        ("score_model", digest),
    )
    quality = ModelQuality(
        _NOW, _DAY, _DAY, ProbabilityCalibration("fitted", 1.0, 0.0, 1.0, 100, 25, 0.25, False),
        _DAY - timedelta(days=10), _DAY, 100, 0.20, 0.22, True,
    )
    freeze = ScoredFreeze(
        Strategy.TOMORROW, _DAY, 123, _NOW, "local", None, versions, "config", "strategy", (), (),
        population_count=3, rejected_count=0, model_use=ModelUse(digest, quality, _NOW, _NOW, _NOW, ()),
    )
    event = BuildFreezeCommitted(freeze)
    seats = ResearchFreezeSetAudit(freeze.version, ())
    # The third code is valid only in V1 and V3. Its extremal score must
    # not influence either of the two shared stocks' percentiles.
    population: list[ResearchPopulationAudit] = []
    for index, probability in enumerate((0.0, 0.6, 0.99)):
        missing = profile == "v2" and index == 2
        decision = ResearchDecisionAudit(
            received_at=receipt, price=10.0, amount=100.0,
            local_score=None if missing else local - index,
            ranking_score=None if missing or profile == "v1" else probability * 100,
            target_probability=None if missing else probability,
            execution_gate="risk" if profile == "v3" else None,
            skip_reason="data_pending" if missing else None,
        )
        directed = not omit_refresh or index != 2
        population.append(ResearchPopulationAudit(
            f"60000{index}", "main", "C39", _NOW, _NOW, "tencent", batch if directed else "market",
            False, None, None, None, False,
            tuple((key, None) for key in _RISKS), (), (), "observe_only" if profile == "v2" else "pass",
            directed, decision,
        ))
    passed = tuple(
        ResearchCandidateAudit(row.code, row.board, row.industry, (), (), 1.0, 1.0, None, 0, True, "passed")
        for row in population
    )
    audit = CommittedResearchAudit(
        freeze.version, freeze.content_hash, "native-" + profile, (), passed, seats, seats, "control_copy",
        input_observed_at=_NOW, point_in_time_population=tuple(population),
        point_in_time_population_hash=PointInTimePopulationHash(tuple(population)),
    )
    return FreezeObservation(event, audit)


def test_v6_intraday_local_projection_preserves_decisions_beyond_the_seats(
    application_feature_factory: Callable[[str, datetime], FeatureSnapshot],
) -> None:
    class Predictor:
        identity = "a" * 64

        def predict_probability(self, features: tuple[float, ...]) -> float:
            raise AssertionError("use the model batch only")

        def predict_probabilities(self, rows: tuple[tuple[float, ...], ...]) -> tuple[float, ...]:
            return tuple(index / 10 for index in range(len(rows)))

    at = EVALUATED_AT
    day = at.date()
    quality = ModelQuality(
        at, day, day, ProbabilityCalibration("fitted", 1.0, 0.0, 1.0, 100, 25, 0.25, False),
        day - timedelta(days=10), day, 100, 0.20, 0.22, True,
    )
    features = []
    for index in range(8):
        feature = _verified_feature(application_feature_factory(f"60000{index}", at))
        features.append(replace(feature, quote=replace(feature.quote, volume=1_000_000.0)))
    native = _native_input(tuple(features))

    def observe(plan: TomorrowScoringPlan) -> FreezeObservation:
        policy = BuildRecommendationPolicy(LoadStrategySettings(
            PROJECT_ROOT / "config" / "strategy.json", scoring_profile=plan.profile_id,
        ))
        capability = TomorrowProbabilityCapability(plan, Predictor(), _TARGET)
        scorer = ModelScoringRouter(plan.profile_id, {Strategy.TOMORROW: capability})
        projection = BuildScoredLocal(native, policy, sequence=1, runtime=ScoredProjectionInputs(model_scoring=scorer))
        freeze = replace(
            projection.local,
            model_use=ModelUse(Predictor.identity, quality, at + timedelta(seconds=1), at, at, ()),
        )
        build = PrepareResearchAuditFactory(replace(projection, local=freeze))
        return FreezeObservation(BuildFreezeCommitted(freeze), None, audit_factory=lambda: build(freeze)).materialize()

    sources = (observe(V1_TOMORROW_PLAN), observe(V2_TOMORROW_PLAN), observe(V3_TOMORROW_PLAN))
    assert all(0 < len(source.event.items) < 8 for source in sources)
    with pytest.raises(V6SourceError, match="v6_model_not_visible"):
        RankV6Observations(*sources, target=_TARGET, trade_date=day, as_of=at)
    result = RankV6Observations(*sources, target=_TARGET, trade_date=day, as_of=at + timedelta(seconds=2))
    assert result.common_count == 8 and len(result.seats) == 4
    assert result.seats[0].code == "600007" and result.seats[0].v3_probability == 0.7


def test_v6_live_uses_intersection_including_unselected_stocks() -> None:
    result = RankV6Observations(
        _observation("v1"), _observation("v2"), _observation("v3"), target=_TARGET, trade_date=_DAY, as_of=_NOW,
    )
    assert result.common_count == 2 and result.source_counts == (3, 2, 3)
    first, second = result.seats
    assert (first.code, first.score, first.local_percentile, first.v1_percentile) == ("600001", 87.5, 0, 100)
    assert (second.code, second.score, second.v3_probability) == ("600000", 12.5, 0)
    assert (first.disposition, first.execution_gate) == ("observe_only", "risk")


def test_v6_distinguishes_partial_refresh_from_a_different_market_batch() -> None:
    first = _observation("v1")
    second = _observation("v2", omit_refresh=True)
    result = RankV6Observations(first, second, _observation("v3"), target=_TARGET, trade_date=_DAY, as_of=_NOW)
    assert result.common_count == 2
    with pytest.raises(V6SourceError, match="v6_market_batch_mismatch"):
        RankV6Observations(first, second, _observation("v3", batch="other"),
                          target=_TARGET, trade_date=_DAY, as_of=_NOW)


def test_v6_rejects_mismatched_early_or_missing_observations() -> None:
    first, second, third = _observation("v1"), _observation("v2"), _observation("v3")
    for invalid in (
        first, _observation("v2", batch="other"), _observation("v2", local=39.0),
        _observation("v2", receipt=_NOW + timedelta(seconds=1)), replace(second, research_audit=None),
    ):
        with pytest.raises(V6SourceError):
            RankV6Observations(first, invalid, third, target=_TARGET, trade_date=_DAY, as_of=_NOW)
    with pytest.raises(V6SourceError):
        RankV6Observations(first, second, third, target=PredictionTarget(Strategy.TOMORROW, 400),
                           trade_date=_DAY, as_of=_NOW)
    with pytest.raises(V6SourceError):
        RankV6Observations(first, second, third, target=_TARGET, trade_date=_DAY, as_of=_NOW - timedelta(seconds=1))


def test_v6_d25_uses_event_rank_and_limits_board_after_tie_breaking() -> None:
    first = V6Candidate(
        "600001", "main", "C39", 10, 200, _NOW, 55, 0.3, 0.1, 0.0, 95.5, "pass", None,
    )
    group = (
        *(replace(first, code=f"60000{index}") for index in range(5, 0, -1)),
        replace(first, board="star", code="688010", v3_probability=1.0, v3_ranking_score=12.0),
    )
    result = RankV6Candidates(
        group, strategy=Strategy.D25, trade_date=_DAY, observed_at=_NOW, population_count=6,
        source_counts=(6, 6, 6), source_versions=("one", "two", "three"),
    )
    assert [item.code for item in result.seats] == ["600001", "600002", "600003", "600004", "688010"]
    assert result.seats[0].v3_percentile == 60 and result.seats[0].score == 52.5
    assert result.seats[-1].v3_percentile == 0 and result.seats[-1].score == 37.5


def test_v6_missing_source_does_not_initialize_a_database(tmp_path: Path) -> None:
    reader = V6SourceReader(DataPaths(tmp_path), sqlite_policy=SQLiteIoPolicy(2, 64, 64, "PASSIVE"))
    with pytest.raises(V6SourceError, match="v6_freeze_missing"):
        reader.rank(_TARGET, _DAY, as_of=_NOW)
    assert not tuple(tmp_path.iterdir())
