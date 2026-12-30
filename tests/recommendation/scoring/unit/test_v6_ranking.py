import json
from collections.abc import Callable
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import Mock
from zoneinfo import ZoneInfo

import pytest

from tests.helpers.recommendation.market_data import BuildMarketQuote
from tests.helpers.recommendation.publication.tomorrow_projection import (
    EVALUATED_AT,
    PROJECT_ROOT,
    _native_input,
    _verified_feature,
)
from tests.helpers.shared.cold_start import BuildColdStartConfig
from trader import bootstrap
from trader.infra.settings import LoadRuntimeSettings
from trader.infra.settings.data_paths import DataPaths
from trader.infra.settings.parser import ConfigurationError
from trader.infra.shutdown import ShutdownDeadline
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
from trader.recommendation.application.ports.static_reference import StaticReferenceRead
from trader.recommendation.application.tomorrow.v1.plan import V1_TOMORROW_PLAN
from trader.recommendation.application.tomorrow.v2.plan import V2_TOMORROW_PLAN
from trader.recommendation.application.tomorrow.v3.plan import V3_TOMORROW_PLAN
from trader.recommendation.domain.market.models import Board, FeatureSnapshot
from trader.recommendation.domain.market.return_probabilities import ReturnProbabilities
from trader.recommendation.domain.outcomes.prediction_target import PredictionTarget
from trader.recommendation.domain.publication.freeze_identity import ScoredFreeze
from trader.recommendation.domain.publication.model_use import ModelUse
from trader.recommendation.domain.publication.models import Strategy
from trader.recommendation.domain.scoring.profile_identity import ScoringProfileId, TomorrowScoreScale
from trader.recommendation.domain.v6_ranking import RankV6Candidates, V6Candidate, V6Selection, V6SourceError, V6Weights
from trader.recommendation.domain.v8 import V8_WINDOW, V8Basket, V8Position
from trader.recommendation.infra.derived_boards import BoardEngine
from trader.recommendation.infra.policy_settings import BuildRecommendationPolicy
from trader.recommendation.infra.settings.loading import LoadStrategySettings
from trader.recommendation.infra.v6_settings import LoadV6Settings
from trader.recommendation.infra.v6_sources import RankV6Observations, V6SourceReader
from trader.recommendation.infra.v8_local import V8LocalHistory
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
from trader.training.domain.v9 import V9Prediction

_NOW = datetime(2026, 12, 28, 14, 50, tzinfo=ZoneInfo("Asia/Shanghai"))
_DAY = _NOW.date()
_TARGET = PredictionTarget(Strategy.TOMORROW, 500)
_TOMORROW = V6Weights(local=0.125, logistic=0.125, lightgbm=0.25, lambdarank=0.5, tcn=0)
_D25 = V6Weights(local=0.25, logistic=0.25, lightgbm=0.25, lambdarank=0.25, tcn=0)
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
            downside_probability=None if missing else (1.0 - probability) / 2,
            neutral_probability=None if missing else (1.0 - probability) / 2,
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

        def predict_probabilities(self, rows: tuple[tuple[float, ...], ...]) -> tuple[ReturnProbabilities, ...]:
            return tuple(ReturnProbabilities(0.1, 0.9 - index / 10, index / 10) for index in range(len(rows)))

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
        RankV6Observations(*sources, target=_TARGET, trade_date=day, as_of=at, weights=_TOMORROW)
    result = RankV6Observations(
        *sources, target=_TARGET, trade_date=day, as_of=at + timedelta(seconds=2), weights=_TOMORROW,
    )
    assert result.common_count == 8 and len(result.seats) == 4
    assert result.seats[0].code == "600007" and result.seats[0].v3_probability == 0.7


def test_v8_receives_materialized_v1_before_trace_database_initialization(tmp_path, monkeypatch):
    received = []
    monkeypatch.setattr(BoardEngine, "_observe", lambda self, profile, event: received.append((profile, event)))
    monkeypatch.setattr(bootstrap.SQLiteFreezeTraceIndex, "record", lambda self, event: received.append(("disk", event)))
    group = bootstrap.BuildProfiledSystem(BuildColdStartConfig(tmp_path), profiles=("v1",))
    observer = group.systems[0].scheduler._dependencies.observer
    source = _observation("v1")
    pending = FreezeObservation(source.event, None, lambda: source.research_audit)
    assert observer.start()
    try:
        assert observer.offer(pending)
        assert observer.wait_idle(5)
        assert received == [("v1", source.materialize()), ("disk", source.materialize())]
        assert received[0][1] is received[1][1]
    finally:
        observer.stop(deadline=ShutdownDeadline.start(5))


def test_v8_observes_v1_even_without_v6_and_never_persists_an_estimate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = _NOW
    settings = LoadRuntimeSettings(PROJECT_ROOT / "config/runtime.json", offline=True)
    settings = replace(settings, data_paths=DataPaths(tmp_path), config_path=tmp_path / "runtime.json")
    strategy = LoadStrategySettings(settings.strategy_config_path)
    engine = BoardEngine(settings, strategy, settings.sqlite_policy.for_medium("ssd"), lambda: now, root=tmp_path)
    (tmp_path / "v8").mkdir()
    (tmp_path / "v8" / "m2alpha-m2m.pt").touch()
    dates = tuple(_DAY - timedelta(days=i) for i in reversed(range(105)) if (_DAY - timedelta(days=i)).weekday() < 5)
    engine.observers("v1")[0](_observation("v1"))
    engine.refresh_v8(lambda: dates)
    missing = engine.queries.read(Strategy.TOMORROW).v8
    assert missing.status == "v8_financial_coverage_short" and not missing.missing_days
    assert not engine.factors_path.exists()

    quote = replace(BuildMarketQuote("600000"), received_time=now, source_time=now, board=Board.MAIN)
    engine.bind_market(Mock())
    engine.queries.bind_market(lambda _: (quote,), lambda: StaticReferenceRead(None, "empty", False, 1))
    read = Mock(return_value=V8LocalHistory(dates[-V8_WINDOW:-1], frozenset(), now, "a" * 64, ()))
    estimate = Mock(return_value=())
    seat = V8Position("600000", "C39", 1, 0.5, 1.0, "new_entry", quote.price)
    infer = Mock(return_value=V8Basket((seat,), (), 1000))
    module = "trader.recommendation.infra.derived_boards."
    monkeypatch.setattr(module + "V8_UNIVERSE_SIZE", 1)
    monkeypatch.setattr(module + "ReadV8Financials", Mock(return_value=(Mock(),)))
    monkeypatch.setattr(module + "ReadV8LocalHistory", read)
    monkeypatch.setattr(module + "BuildV8LocalBars", estimate)
    monkeypatch.setattr(module + "RunV8Inference", infer)
    engine.refresh_v8(lambda: dates)
    engine.refresh_v8(lambda: dates)
    live = engine.queries.read(Strategy.TOMORROW).v8
    assert live.status == "live" and live.quote_times == (("600000", now),)
    assert live == engine.queries.read(Strategy.D25).v8
    read.assert_called_once()
    assert read.call_args.kwargs["trade_dates"] == dates[-V8_WINDOW:-1]
    assert not engine.factors_path.exists()
    assert estimate.call_args.args[1] == (quote,)
    infer.assert_called_once()
    assert infer.call_args.args[3] == frozenset({"600000", "600001", "600002"})
    assert estimate.call_args.kwargs["max_age"] == 180
    now += timedelta(seconds=179)
    engine.refresh_v8(lambda: dates)
    assert engine.queries.read(Strategy.TOMORROW).v8 == live
    now += timedelta(seconds=1)
    assert engine.queries.read(Strategy.D25).v8.status == "stale"
    engine.refresh_v8(lambda: dates)
    stale = engine.queries.read(Strategy.TOMORROW).v8
    assert stale.status == "stale" and stale.failure == "v8_round_expired" and stale.result == live.result
    now = now.replace(hour=15, minute=0)
    assert engine.queries.read(Strategy.TOMORROW).v8.result is None
    engine.refresh_v8(lambda: dates)
    assert engine.queries.read(Strategy.TOMORROW).v8.result is None
    assert not tuple((tmp_path / "v8").glob("*.json"))
    # The first close attempt lacked the V1 attachment. A verified retry must
    # keep the displayed order and use the close price, including after restart.
    now = now.replace(hour=15, minute=5)
    capture = Mock()
    capture.native.evaluated_at = now
    close_quote = replace(quote, name="样本", source_time=now, received_time=now, price=16.0, previous_close=15.0)
    monkeypatch.setattr(V6SourceReader, "v8_close", Mock(return_value=(capture, "b" * 64, (("600000", "C39"),))))
    monkeypatch.setattr(module + "CaptureV8Inputs", Mock(return_value=((close_quote,), (Mock(),))))
    estimate.return_value = (Mock(trade_date=_DAY, ts_code="600000", close=16.0),)
    saved = engine.closed_v8(dates, save=True)
    engine.refresh_v8(lambda: dates)
    winner = engine.queries.read(Strategy.D25).v8
    assert winner.result == saved
    assert winner.status == "closed" and winner.result.close.signal_at == live.result.generated_at
    assert winner.result.basket.positions == (replace(seat, price=16.0),)
    assert infer.call_count == 1 and estimate.call_args.kwargs["closing"]
    assert estimate.call_args.kwargs["signal_codes"] == frozenset({"600000"})
    restarted = BoardEngine(settings, strategy, settings.sqlite_policy.for_medium("ssd"), lambda: now, root=tmp_path)
    restarted.refresh_v8(lambda: dates)
    assert restarted.queries.read(Strategy.TOMORROW).v8 == winner
    assert restarted.history.dates("v8", Strategy.D25) == (_DAY,)
    assert infer.call_count == 1


def test_v9_live_uses_only_matching_v1_quotes_and_expires_with_the_observation(tmp_path, monkeypatch) -> None:
    now = _NOW
    settings = LoadRuntimeSettings(PROJECT_ROOT / "config/runtime.json", offline=True)
    settings = replace(settings, data_paths=DataPaths(tmp_path))
    strategy = LoadStrategySettings(settings.strategy_config_path)
    engine = BoardEngine(settings, strategy, settings.sqlite_policy.for_medium("ssd"), lambda: now, v8_enabled=False)
    engine.observers("v1")[0](_observation("v1"))
    quote = replace(
        BuildMarketQuote("600000"), name="样本", price=10.0, amount=100.0, source="tencent",
        source_time=now, received_time=now, data_version="m1", board=Board.MAIN,
    )
    quotes = (quote, replace(quote, code="600001", data_version="later"))
    engine.queries.bind_market(lambda codes: quotes, lambda: StaticReferenceRead(None, "empty", False, 1))
    model = Mock(strategy=Strategy.TOMORROW, trained_at=now, source_cutoff=_DAY - timedelta(days=1), model_hash="a" * 64)
    model.predict.return_value = (V9Prediction(quote.code, 0.03, 2.0, 0.15),)
    monkeypatch.setattr(engine.v9, "_model", lambda strategy: model)
    history = Mock(source_hash="b" * 64)
    monkeypatch.setattr("trader.training.infra.v9_history.ReadV9History", Mock(return_value=history))
    engine.refresh_v9(lambda: (_DAY,))
    view = engine.queries.read(Strategy.TOMORROW).v9
    assert view.status == "live" and view.result.common_count == 1 and view.result.population_count == 3
    assert view.result.seats[0].candidate.risk_probability == 0.15
    model.predict.assert_called_once_with(history, (quote,))
    assert engine.queries.read(Strategy.D25).v9.status == "v9_waiting_v1"
    now += timedelta(seconds=settings.pipeline.round_timeout_seconds)
    engine.refresh_v9(lambda: (_DAY,))
    assert engine.queries.read(Strategy.TOMORROW).v9.status == "stale"
    assert not engine.root.exists()


def test_v6_live_uses_intersection_including_unselected_stocks() -> None:
    result = RankV6Observations(
        _observation("v1"), _observation("v2"), _observation("v3"), target=_TARGET, trade_date=_DAY,
        as_of=_NOW, weights=_TOMORROW,
    )
    assert result.common_count == 2 and result.source_counts == (3, 2, 3)
    first, second = result.seats
    assert (first.code, first.score, first.local_percentile, first.v1_percentile) == ("600001", 87.5, 0, 100)
    assert (second.code, second.score, second.v3_probability) == ("600000", 12.5, 0)
    assert (first.disposition, first.execution_gate) == ("observe_only", "risk")


def test_v6_distinguishes_partial_refresh_from_a_different_market_batch() -> None:
    first = _observation("v1")
    second = _observation("v2", omit_refresh=True)
    result = RankV6Observations(
        first, second, _observation("v3"), target=_TARGET, trade_date=_DAY, as_of=_NOW, weights=_TOMORROW,
    )
    assert result.common_count == 2
    with pytest.raises(V6SourceError, match="v6_market_batch_mismatch"):
        RankV6Observations(first, second, _observation("v3", batch="other"),
                          target=_TARGET, trade_date=_DAY, as_of=_NOW, weights=_TOMORROW)


def test_v6_rejects_mismatched_early_or_missing_observations() -> None:
    first, second, third = _observation("v1"), _observation("v2"), _observation("v3")
    for invalid in (
        first, _observation("v2", batch="other"), _observation("v2", local=39.0),
        _observation("v2", receipt=_NOW + timedelta(seconds=1)), replace(second, research_audit=None),
    ):
        with pytest.raises(V6SourceError):
            RankV6Observations(first, invalid, third, target=_TARGET, trade_date=_DAY, as_of=_NOW, weights=_TOMORROW)
    with pytest.raises(V6SourceError):
        RankV6Observations(first, second, third, target=PredictionTarget(Strategy.TOMORROW, 400),
                           trade_date=_DAY, as_of=_NOW, weights=_TOMORROW)
    with pytest.raises(V6SourceError):
        RankV6Observations(first, second, third, target=_TARGET, trade_date=_DAY,
                           as_of=_NOW - timedelta(seconds=1), weights=_TOMORROW)


def test_v6_d25_uses_event_rank_and_limits_board_after_tie_breaking() -> None:
    first = V6Candidate(
        "600001", "main", "C39", 10, 200, _NOW, 55, 0.3, 0.1, 0.0, 95.5, "pass", None,
        voter_downside=(0.2, 0.2, 0.0), voter_neutral=(0.5, 0.7, 1.0),
    )
    group = (
        *(replace(first, code=f"60000{index}") for index in range(5, 0, -1)),
        replace(first, board="star", code="688010", v3_probability=1.0, v3_ranking_score=12.0,
                voter_neutral=(0.5, 0.7, 0.0)),
    )
    result = RankV6Candidates(
        group, strategy=Strategy.D25, trade_date=_DAY, observed_at=_NOW, population_count=6,
        source_counts=(6, 6, 6), source_versions=("one", "two", "three"), weights=_D25,
    )
    assert [item.code for item in result.seats] == ["600001", "600002", "600003", "600004", "688010"]
    assert result.seats[0].v3_percentile == 60 and result.seats[0].score == 52.5
    assert result.seats[-1].v3_percentile == 0 and result.seats[-1].score == 37.5


def test_v6_missing_source_does_not_initialize_a_database(tmp_path: Path) -> None:
    reader = V6SourceReader(DataPaths(tmp_path), sqlite_policy=SQLiteIoPolicy(2, 64, 64, "PASSIVE"))
    with pytest.raises(V6SourceError, match="v6_freeze_missing"):
        reader.rank(_TARGET, _DAY, as_of=_NOW, weights=_TOMORROW)
    assert not tuple(tmp_path.iterdir())


def test_v6_late_generation_keeps_the_original_target_after_restart(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    settings = LoadRuntimeSettings(PROJECT_ROOT / "config/runtime.json", offline=True)
    settings = replace(settings, data_paths=DataPaths(tmp_path))
    strategy = LoadStrategySettings(settings.strategy_config_path)
    policy = settings.sqlite_policy.for_medium("ssd")
    at = _NOW.replace(hour=15, minute=0)
    generated = at + timedelta(hours=18)
    original = RankV6Observations(
        _observation("v1"), _observation("v2"), _observation("v3"),
        target=_TARGET, trade_date=_DAY, as_of=at, weights=_TOMORROW,
    )
    source = f"freeze:tomorrow:{_DAY}:local:1:target:{_TARGET.identity}:profile:"
    fixed = replace(original, observed_at=at, source_versions=tuple(source + profile for profile in _TOMORROW.profiles))
    rank = Mock(return_value=fixed)
    monkeypatch.setattr(V6SourceReader, "rank", rank)
    engine = BoardEngine(settings, strategy, policy, lambda: generated)
    result = engine.closed_v6(Strategy.TOMORROW, _DAY, save=True)
    assert result.observed_at == at and result.generated_at == generated
    assert engine.closed_v6(Strategy.TOMORROW, _DAY, save=True) == result
    rank.assert_called_once()
    targets = strategy.prediction_targets
    changed = replace(targets, v1=replace(targets.v1, tomorrow=PredictionTarget(Strategy.TOMORROW, 400)))
    restarted = BoardEngine(settings, replace(strategy, prediction_targets=changed), policy, lambda: generated)
    restarted.refresh_v6(lambda: (_DAY, generated.date()))
    history = restarted.history.history("v6", Strategy.TOMORROW, _DAY, None)
    assert history.frozen_at == generated and history.freeze_kind == "close_fallback"
    assert dict(history.input_versions)["prediction_target"] == _TARGET.identity
    with pytest.raises(ValueError, match="v6_record_invalid"):
        restarted.closed_v6(Strategy.TOMORROW, _DAY, save=True)


@pytest.mark.parametrize("strategy", (Strategy.TOMORROW, Strategy.D25))
def test_v6_fixes_all_percentiles_before_veto_and_excludes_tcn_votes(strategy: Strategy) -> None:
    base = V6Candidate(
        "600001", "main", "C39", 10, 200, _NOW, 55, 0.3, 0.1, 0.0, 95.5, "pass", None,
        voter_downside=(0.5, 0.52, 0.0), voter_neutral=(0.2, 0.38, 1.0), v5_probability=0.0,
    )
    rejected = replace(
        base, code="600002", voter_downside=(0.500001, 0.52, 0.0), voter_neutral=(0.199999, 0.38, 1.0),
        local_score=99, v5_probability=1.0,
    )

    def rank(*rows: V6Candidate):
        return RankV6Candidates(
            rows, strategy=strategy, trade_date=_DAY, observed_at=_NOW, population_count=2,
            source_counts=(2, 2, 2, 2), source_versions=("one", "two", "three", "five"),
            weights=V6Weights(0.2, 0.2, 0.2, 0.2, 0.2),
        )

    result = rank(base, rejected)
    assert result.veto_count == 1 and result.common_count == 2
    assert result.percentile_count == 2
    assert [(seat.code, seat.downside_votes, seat.score) for seat in result.seats] == [("600001", 1, 30)]
    assert rank(rejected).seats == ()
    with pytest.raises(V6SourceError, match="missing_return_probabilities"):
        rank(replace(base, voter_downside=(), voter_neutral=()))
    with pytest.raises(V6SourceError, match="invalid_return_probabilities"):
        replace(base, voter_downside=(0, 0, 0))


def test_v6_rejects_missing_tcn_classes_when_tcn_contributes() -> None:
    source = _observation("v5")
    audit = source.research_audit
    rows = tuple(
        replace(row, decision=replace(row.decision, downside_probability=None, neutral_probability=None))
        for row in audit.point_in_time_population
    )
    missing = replace(audit, point_in_time_population=rows, point_in_time_population_hash=PointInTimePopulationHash(rows))
    with pytest.raises(V6SourceError, match="v6_invalid_return_probabilities"):
        RankV6Observations(
            _observation("v1"), _observation("v2"), _observation("v3"), target=_TARGET, trade_date=_DAY, as_of=_NOW,
            weights=V6Weights(0.125, 0.125, 0.25, 0.4, 0.1), v5=replace(source, research_audit=missing),
        )


def test_v6_unselected_stock_crossing_vote_threshold_cannot_reorder_survivors() -> None:
    def stock(code, local, targets, downside=(0.4, 0.4, 0.4)):
        return V6Candidate(
            code, "main" if code.startswith("6") else "chinext", "C39", 10, 1e7, _NOW, local,
            *targets, targets[2] * 100, "pass", None,
            voter_downside=downside,
            voter_neutral=tuple(1 - target - loss for target, loss in zip(targets, downside, strict=True)),
        )

    leaders = tuple(stock(code, 80, (0.3, 0.3, 0.3)) for code in ("300001", "300002", "300003", "600011", "600012"))
    a = stock("600001", 70, (0.1, 0.1, 0.2))
    b = stock("600002", 60, (0.2, 0.2, 0.1))

    def rank(loss, selection=V6Selection.FIXED):
        c = stock("600003", 50, (0.15, 0.15, 0.05), (loss, 0.52, 0.49))
        return RankV6Candidates(
            (*leaders, a, b, c), strategy=Strategy.TOMORROW, trade_date=_DAY, observed_at=_NOW,
            population_count=8, source_counts=(8, 8, 8), source_versions=("one", "two", "three"),
            weights=_TOMORROW, selection=selection,
        )

    before, after = rank(0.5), rank(0.500001)
    assert before.seats[-1].code == "600002" and before.seats == after.seats
    assert (before.veto_count, after.veto_count, after.percentile_count) == (0, 1, 8)
    original = rank(0.500001, V6Selection.ORIGINAL)
    assert original.seats[-1].code == "600001" and original.percentile_count == 7
    assert rank(0.500001, V6Selection.INDUSTRY_LIMITED).seats == after.seats[:2]
    continuous = rank(0.500001, V6Selection.CONTINUOUS)
    assert continuous.veto_count == 0 and continuous.percentile_count == 8
    assert continuous.seats[0].score == pytest.approx(after.seats[0].score - 8)


def test_v6_config_uses_algorithm_names_and_rejects_invalid_groups(tmp_path: Path) -> None:
    config = PROJECT_ROOT / "config"
    defaults = LoadV6Settings(config)
    assert defaults.tomorrow == _TOMORROW and defaults.d25 == _D25
    document = json.loads((config / "v6.json").read_text(encoding="utf-8"))
    path = tmp_path / "v6.json"
    for change in (
        {"logistic": True}, {"lightgbm": "0.25"}, {"lambdarank": float("nan")},
        {"tcn": 0.1}, {"local": -0.125, "logistic": 0.375}, {"v1": 0},
    ):
        path.write_text(json.dumps({**document, "tomorrow": {**document["tomorrow"], **change}}), encoding="utf-8")
        with pytest.raises(ConfigurationError, match="v6_weights_invalid"):
            LoadV6Settings(tmp_path)
    for invalid in (
        json.dumps({"tomorrow": document["tomorrow"]}),
        json.dumps(document).replace('"lightgbm":', '"lightgbm": 0.1, "lightgbm":'),
        json.dumps(document).replace('"tcn": 0', '"tcn": 1e-400'),
        json.dumps(document).replace('"logistic"', '"v1"'),
    ):
        path.write_text(invalid, encoding="utf-8")
        with pytest.raises(ConfigurationError, match="v6_weights_invalid"):
            LoadV6Settings(tmp_path)


def test_v6_engine_binds_weights_on_start_and_waits_for_tcn_only_when_enabled(tmp_path: Path) -> None:
    settings = LoadRuntimeSettings(PROJECT_ROOT / "config/runtime.json", offline=True)
    settings = replace(settings, data_paths=DataPaths(tmp_path / "data"), config_path=tmp_path / "runtime.json")
    strategy = LoadStrategySettings(settings.strategy_config_path)
    path = tmp_path / "v6.json"
    config = json.loads((PROJECT_ROOT / "config/v6.json").read_text(encoding="utf-8"))
    config["tomorrow"].update(local=0.75, logistic=0, lightgbm=0, lambdarank=0, tcn=0.25)
    path.write_text(json.dumps(config), encoding="utf-8")
    engine = BoardEngine(settings, strategy, settings.sqlite_policy.for_medium("ssd"), lambda: _NOW)
    config["tomorrow"].update(local=1, tcn=0)
    path.write_text(json.dumps(config), encoding="utf-8")
    for profile in _TOMORROW.profiles:
        engine.observers(profile)[0](_observation(profile))
    engine.refresh_v6(lambda: (_DAY,))
    assert engine.queries.read(Strategy.TOMORROW).v6.status == "v6_waiting_sources"
    engine.observers("v5")[0](_observation("v5", batch="different"))
    engine.refresh_v6(lambda: (_DAY,))
    assert engine.queries.read(Strategy.TOMORROW).v6.status == "v6_market_batch_mismatch"
    engine.observers("v5")[0](_observation("v5"))
    engine.refresh_v6(lambda: (_DAY,))
    result = engine.queries.read(Strategy.TOMORROW).v6.result
    assert result is not None and result.weights == V6Weights(0.75, 0, 0, 0, 0.25)
    assert result.source_counts == (3, 2, 3, 3)
    assert [(seat.code, seat.score, seat.v5_probability) for seat in result.seats] == [
        ("600000", 75, 0.0), ("600001", 25, 0.6),
    ]
    restarted = BoardEngine(settings, strategy, settings.sqlite_policy.for_medium("ssd"), lambda: _NOW)
    assert not restarted.observers("v5")
