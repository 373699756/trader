"""Read each profile's saved C-group seats and their published closing outcomes."""

from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path

from trader.infra.serialization.fields import IsSha256Text
from trader.infra.settings.data_paths import DataPaths
from trader.infra.sqlite_policy import SQLiteIoPolicy
from trader.recommendation.application.pipeline.freeze_publish.read_only_queries import TargetOutcomeAudit
from trader.recommendation.application.ports.outcomes import OutcomeEvidenceConflictError
from trader.recommendation.domain.market.factors import RoundScore
from trader.recommendation.domain.outcomes.prediction_target import PredictionTarget
from trader.recommendation.domain.outcomes.target_outcome import TargetOutcome
from trader.recommendation.domain.publication.freeze_identity import FreezeItem, VisibleScoredSeats
from trader.recommendation.domain.publication.historical_freeze import HistoricalFreezeRecord
from trader.recommendation.domain.publication.historical_pipeline import (
    HistoricalPipelineStage,
    HistoricalStageSnapshot,
)
from trader.recommendation.domain.publication.models import Strategy
from trader.recommendation.domain.scoring.profile_identity import (
    D25_MODEL_IDS,
    D25ScoreScale,
    ScoringProfileId,
    TomorrowScoreScale,
)
from trader.recommendation.infra.persistence.freeze_records import SQLiteFreezeRecords
from trader.recommendation.infra.persistence.outcome_evidence_index import SQLiteOutcomeEvidenceIndex
from trader.training.domain.evaluation.frozen_baseline import (
    BASELINE_SEATS,
    BaselineDay,
    BaselineObservation,
    BaselineSeat,
)
from trader.training.domain.evaluation.research_registration import ValidateDailyModelRanks, ValidateResearchBoard


@dataclass(frozen=True)
class CheckedBaselineFreeze:
    record: HistoricalFreezeRecord
    model_identity: str
    seats: tuple[FreezeItem, ...]
    probabilities: tuple[float | None, ...]


class BaselineFreezeReader:
    """Keep old shared Tomorrow and grouped freezes outside the eight independent lanes."""

    def __init__(self, root: Path, *, sqlite_policy: SQLiteIoPolicy) -> None:
        self._paths = DataPaths(root)
        self._sqlite_policy = sqlite_policy

    def _records(self, profile: ScoringProfileId, strategy: Strategy) -> SQLiteFreezeRecords:
        if strategy not in (Strategy.TOMORROW, Strategy.D25):
            raise ValueError("baseline_strategy_invalid")
        return SQLiteFreezeRecords(
            self._paths.recommendation(profile) / "freeze.sqlite3", sqlite_policy=self._sqlite_policy,
        )

    def dates(self, profile: ScoringProfileId, strategy: Strategy) -> tuple[date, ...]:
        return self._records(profile, strategy).list_dates(strategy, limit=366)

    def read_freeze(
        self, profile: ScoringProfileId, strategy: Strategy, target: PredictionTarget, trade_date: date,
    ) -> CheckedBaselineFreeze | str:
        """Validate the saved production decision without opening an outcome index."""
        record = self._records(profile, strategy).load_history(strategy, trade_date)
        if record is None:
            return "freeze_missing"
        freeze = record.freeze
        versions = dict(freeze.input_versions)
        if (
            freeze.is_formal is not True or freeze.strategy is not strategy or freeze.trade_date != trade_date
            or len(versions) != len(freeze.input_versions)
            or versions.get("execution_mode") != "production" or versions.get("production_authority") != "true"
            or not versions.get("native")
            or versions.get(f"{strategy.value}_close_evidence") != f"official-close:{versions['native']}"
        ):
            return "freeze_not_production"
        if target.strategy is not strategy or versions.get("prediction_target") != target.identity:
            return "freeze_target_mismatch"
        identity = _model_identity(versions, profile, strategy)
        if identity is None:
            return "freeze_model_mismatch"

        seats = VisibleScoredSeats(freeze)
        if len(seats) != len(freeze.items) or not _fixed_seats(seats, profile):
            return "freeze_seats_invalid"
        if any(item.model_diagnostics is not None for item in seats):
            return "freeze_probability_invalid"
        if strategy is Strategy.D25:
            probabilities = tuple(item.d25_probability for item in seats)
            if any(value is None for value in probabilities):
                return "freeze_probability_invalid"
            if profile in ("v2", "v5"):
                try:
                    ValidateDailyModelRanks(
                        ((trade_date, item.d25_probability, item.final_score) for item in seats),
                        full_population=False,
                    )
                except ValueError:
                    return "freeze_seats_invalid"
        else:
            probabilities = tuple(item.tomorrow_probability for item in seats)
            if any(item.d25_probability is not None for item in seats) or (
                profile == "v1" and any(value is None for value in probabilities)
            ):
                return "freeze_probability_invalid"
        return CheckedBaselineFreeze(record, identity, seats, probabilities)

    def _outcome_index(self, profile: ScoringProfileId, strategy: Strategy) -> SQLiteOutcomeEvidenceIndex:
        return SQLiteOutcomeEvidenceIndex(
            self._paths.research(profile), self._records(profile, strategy), sqlite_policy=self._sqlite_policy,
            tomorrow_database=self._paths.root / "research/tomorrow/outcomes.sqlite3",
        )

    def read_outcomes(
        self, profile: ScoringProfileId, checked: CheckedBaselineFreeze, *, evaluation_at: datetime,
    ) -> TargetOutcomeAudit:
        index = self._outcome_index(profile, checked.record.strategy)
        return index.audit_target_outcomes(checked.record, evaluation_at=evaluation_at)

    def read(
        self, profile: ScoringProfileId, strategy: Strategy, target: PredictionTarget, trade_date: date,
    ) -> BaselineObservation:
        checked = self.read_freeze(profile, strategy, target, trade_date)
        if isinstance(checked, str):
            return BaselineObservation(None, checked)
        record, seats = checked.record, checked.seats
        freeze = record.freeze
        outcomes = self._outcome_index(profile, strategy).target_outcomes(record)
        by_code = {outcome.code: outcome for outcome in outcomes}
        if len(by_code) != len(outcomes) or by_code.keys() - {item.code for item in seats}:
            raise OutcomeEvidenceConflictError("baseline_outcome_seats_mismatch")
        observations: list[BaselineSeat] = []
        for item, probability in zip(seats, checked.probabilities, strict=True):
            outcome = by_code.get(item.code)
            observations.append(BaselineSeat(
                probability,
                outcome.label if outcome is not None else TargetOutcome.PENDING,
                outcome.actual_return_pct if outcome is not None else None,
                item.board,
                item.code,
                outcome.d25_returns_pct if outcome is not None else None,
                action=item.action,
                veto_origins=tuple(dict.fromkeys(detail.origin for detail in item.risk_details if detail.veto_applied)),
                veto_without_origin=item.reason == "risk_veto" and not item.risk_details,
                downside_status=item.downside.status if item.downside is not None else None,
            ))
        snapshots = freeze.pipeline.stage_snapshots if freeze.pipeline is not None else ()
        inputs, outputs = _model_counts(snapshots)
        day = BaselineDay(
            trade_date, checked.model_identity, record.version, tuple(observations), inputs, outputs,
            freeze.model_use.quality if freeze.model_use is not None else None, record.committed_at, record.payload_hash,
            stage_snapshots=snapshots,
        )
        return BaselineObservation(day, None)


def _model_identity(
    versions: Mapping[str, str], profile: ScoringProfileId, strategy: Strategy,
) -> str | None:
    model = versions.get("score_model", "")
    model_id = versions.get("score_model_id")
    contract = versions.get("score_contract_hash")
    if strategy is Strategy.TOMORROW:
        if (
            versions.get("scoring_profile") != profile or versions.get("score_scale") != TomorrowScoreScale(profile)
            or model_id != model or contract != model
        ):
            return None
        return model if IsSha256Text(model) else None
    name, _, identity = model.partition(":")
    if (
        versions.get("scoring_profile", profile) != profile or versions.get("score_scale") != D25ScoreScale(profile)
        or model_id != D25_MODEL_IDS[profile] or name != model_id or not IsSha256Text(identity)
        or not IsSha256Text(contract) or (profile != "v1" and not versions.get("rank_population"))
    ):
        return None
    return identity


def _fixed_seats(seats: tuple[FreezeItem, ...], profile: ScoringProfileId) -> bool:
    boards = Counter(item.board for item in seats)
    try:
        for item in seats:
            ValidateResearchBoard(item.code, item.board.value)
    except ValueError:
        return False
    if any(
        (profile == "v1" or item.d25_probability is not None) and item.final_score != RoundScore(item.final_score)
        for item in seats
    ):
        return False
    probability_order = profile != "v1" and any(item.tomorrow_probability is not None for item in seats)
    if probability_order and any(
        item.tomorrow_probability is None or item.tomorrow_probability * 100.0 != item.final_score for item in seats
    ):
        return False
    # Old Tomorrow lists can have distinct probabilities with the same stored percentage.
    # Preserve the original order within such ties. Never reconstruct a probability.
    score_only = profile != "v1" and all(item.target_probability is None for item in seats)
    expected = (
        sorted(seats, key=lambda item: -item.final_score) if score_only
        else sorted(seats, key=lambda item: item.seat_order(by_probability=probability_order))
    )
    return (
        len(seats) <= BASELINE_SEATS and all(count <= 4 for count in boards.values())
        and all(item.selection_rank == item.rank == rank for rank, item in enumerate(seats, start=1))
        and (profile != "v1" or all(item.final_score == item.local_score for item in seats))
        and seats == tuple(expected)
    )


def _model_counts(snapshots: tuple[HistoricalStageSnapshot, ...]) -> tuple[int | None, int | None]:
    for stage in snapshots:
        if stage.stage is HistoricalPipelineStage.MODEL_FILTER:
            return stage.input_count, stage.output_count
    return None, None


__all__ = ["BaselineFreezeReader", "CheckedBaselineFreeze"]
