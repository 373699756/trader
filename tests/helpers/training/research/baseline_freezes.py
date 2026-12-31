"""Write isolated formal seats and terminal evidence through production SQLite codecs."""

from dataclasses import replace
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path

from tests.helpers.recommendation.publication.freeze_identity import (
    SHANGHAI,
    BuildFreezePipeline,
    BuildScoredFreeze,
    BuildStageSnapshots,
)
from tests.helpers.shared.configuration import SQLitePolicyFixture
from tests.helpers.training.research.baseline_training import BaselineModelIdentity
from trader.infra.settings.data_paths import DataPaths
from trader.recommendation.domain.evidence.pipeline import PipelineStage
from trader.recommendation.domain.market.models import Board
from trader.recommendation.domain.outcomes.models import (
    D25CloseEvidence,
    D25RecommendationOutcome,
    OutcomeTarget,
    TomorrowCloseEvidence,
    TomorrowRecommendationOutcome,
)
from trader.recommendation.domain.outcomes.prediction_target import PredictionTarget
from trader.recommendation.domain.outcomes.target_outcome import TargetOutcome
from trader.recommendation.domain.publication.freeze_identity import CommittedFreezeRecord, VisibleScoredSeats
from trader.recommendation.domain.publication.model_use import ModelUse
from trader.recommendation.domain.publication.models import RecommendationAction, Strategy
from trader.recommendation.domain.scoring.profile_identity import (
    D25_MODEL_IDS,
    D25ScoreScale,
    ScoringProfileId,
    TomorrowScoreScale,
)
from trader.recommendation.infra.persistence.freeze_records import SQLiteFreezeRecords
from trader.recommendation.infra.persistence.outcome_evidence_index import SQLiteOutcomeEvidenceIndex
from trader.training.domain.model_quality import ModelQuality


def WriteBaselineFreeze(
    root: Path, profile: ScoringProfileId, strategy: Strategy, trade_date: date, *,
    target: PredictionTarget | None = None,
    model_identity: str | None = None,
    probabilities: tuple[float, ...] = (0.75, 0.25),
    outcomes: tuple[TargetOutcome, ...] | None = None,
    quality: ModelQuality | None = None,
) -> CommittedFreezeRecord:
    tomorrow = strategy is Strategy.TOMORROW
    target = target or PredictionTarget(strategy, 500 if tomorrow else 100)
    identity = model_identity or BaselineModelIdentity(profile, strategy)
    record = BuildBaselineRecord(profile, target, trade_date, identity, probabilities, quality)
    paths = DataPaths(root)
    records = SQLiteFreezeRecords(paths.recommendation(profile) / "freeze.sqlite3", sqlite_policy=SQLitePolicyFixture())
    records.initialize()
    records.commit(record)
    if outcomes is None:
        outcomes = tuple(TargetOutcome.HIT if rank == 1 else TargetOutcome.MISS for rank in range(1, len(probabilities) + 1))
    index = SQLiteOutcomeEvidenceIndex(
        paths.research(profile), records, sqlite_policy=SQLitePolicyFixture(),
        tomorrow_database=root / "research/tomorrow/outcomes.sqlite3",
    )
    _write_outcomes(index, record, target, outcomes)
    return record


def BuildBaselineRecord(
    profile: ScoringProfileId, target: PredictionTarget, trade_date: date, identity: str,
    probabilities: tuple[float, ...], quality: ModelQuality | None = None,
) -> CommittedFreezeRecord:
    strategy = target.strategy
    tomorrow = strategy is Strategy.TOMORROW
    close = datetime.combine(trade_date, time(15), tzinfo=SHANGHAI)
    model_id = identity if tomorrow else D25_MODEL_IDS[profile]
    versions: tuple[tuple[str, str], ...] = (
        ("execution_mode", "production"), ("production_authority", "true"),
        ("native", "fixture"), (f"{strategy.value}_close_evidence", "official-close:fixture"),
        ("prediction_target", target.identity),
        ("score_scale", TomorrowScoreScale(profile) if tomorrow else D25ScoreScale(profile)),
        ("score_model", identity if tomorrow else f"{model_id}:{identity}"),
        ("score_model_id", model_id), ("score_contract_hash", identity),
    )
    if tomorrow:
        versions += (("scoring_profile", profile),)
    elif profile != "v1":
        versions += (("rank_population", "model-prediction-population:" + "b" * 64),)
    source = BuildScoredFreeze(strategy)
    seed = source.items[0]
    assert seed.quote is not None
    items = []
    count = len(probabilities)
    for rank, probability in enumerate(probabilities, 1):
        code = f"{'600' if rank <= 4 else '688'}{rank:03d}"
        local = 95.0 - rank
        percentile = round(100 * (count - rank) / (count - 1), 2) if count > 1 else 50.0
        items.append(replace(
            seed, code=code, rank=rank, selection_rank=rank, board=Board.MAIN if rank <= 4 else Board.STAR,
            action=RecommendationAction.EXECUTABLE if rank == 1 else RecommendationAction.OBSERVE,
            quote=replace(seed.quote, code=code, price=100.0, source_time=close),
            local_score=local, final_score=local if profile == "v1" else probability * 100.0 if tomorrow else percentile,
            tomorrow_probability=probability if tomorrow else None,
            d25_probability=probability if not tomorrow else None,
            downside_probability=(1.0 - probability) / 2,
            neutral_probability=(1.0 - probability) / 2,
        ))
    pipeline = BuildFreezePipeline()
    snapshots = BuildStageSnapshots(close, count=count)
    position = next(item.stage_order for item in snapshots if item.stage is PipelineStage.MODEL_FILTER)
    snapshots = tuple(replace(
        item,
        input_count=count + int(item.stage_order <= position),
        output_count=count + int(item.stage_order < position),
        pending_count=int(item.stage_order == position),
    ) for item in snapshots)
    stages = tuple(
        replace(stage, input_count=snapshot.input_count, output_count=snapshot.output_count)
        for stage, snapshot in zip(pipeline.stages, snapshots, strict=True)
    )
    freeze = replace(
        source, trade_date=trade_date, observed_at=close, is_formal=True,
        input_versions=versions, items=tuple(items),
        pipeline=replace(pipeline, stages=stages, stage_snapshots=snapshots),
        model_use=ModelUse(identity, quality, close, close, close, ()) if quality is not None else None,
    )
    return CommittedFreezeRecord(freeze, close, "scheduled")


def _write_outcomes(
    index: SQLiteOutcomeEvidenceIndex, record: CommittedFreezeRecord, target: PredictionTarget,
    outcomes: tuple[TargetOutcome, ...],
) -> None:
    day = record.trade_date
    price = Decimal(100)
    tomorrow_results: list[TomorrowRecommendationOutcome] = []
    d25_results: list[D25RecommendationOutcome] = []
    for item, label in zip(VisibleScoredSeats(record.freeze), outcomes, strict=True):
        if label is TargetOutcome.PENDING:
            continue
        identity = OutcomeTarget(
            record.version, record.strategy, day.isoformat(), item.code, 100.0, None, prediction_target=target.identity,
        )
        future = price + Decimal(target.threshold_bps) / 100 if label is TargetOutcome.HIT else Decimal(95)
        if record.strategy is Strategy.TOMORROW:
            settled = record.committed_at + timedelta(days=1)
            tomorrow = TomorrowCloseEvidence(item.code, day, settled.date(), "fixture", price, price, future, False)
            tomorrow_results.append(TomorrowRecommendationOutcome(identity, tomorrow, label, settled))
        else:
            d25 = D25CloseEvidence(
                item.code, day, (day + timedelta(days=2), day + timedelta(days=3), day + timedelta(days=4),
                                 day + timedelta(days=5)),
                "fixture", price, price, (future, future, future, future),
            )
            d25_results.append(D25RecommendationOutcome(identity, d25, label, record.committed_at + timedelta(days=5)))
    if tomorrow_results:
        index.save_tomorrow_outcomes(tomorrow_results)
    if d25_results:
        index.save_d25_outcomes(d25_results)
