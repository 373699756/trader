"""Count documented pipeline exits without inferring the outcomes of excluded stocks."""

from collections import Counter
from dataclasses import dataclass

from trader.recommendation.domain.evidence.pipeline import PIPELINE_STAGE_ORDER
from trader.recommendation.domain.market.history_alignment import HISTORY_INPUT_FAILURES
from trader.recommendation.domain.market.models import Board
from trader.recommendation.domain.publication.historical_pipeline import (
    HistoricalPipelineStage,
    HistoricalSeverity,
    HistoricalStageSnapshot,
)

_HEAT_REASONS = (
    (Board.MAIN, "main_board_too_hot"),
    (Board.CHINEXT, "chinext_board_too_hot"),
    (Board.STAR, "star_board_too_hot"),
)
_LIQUIDITY_FAILURES = frozenset(("missing_liquidity_history", "invalid_liquidity_history"))
_HISTORY_FAILURES = HISTORY_INPUT_FAILURES | {"strategy_history_insufficient"}
_MODEL_UNAVAILABLE = "production_model_features_missing"


@dataclass(frozen=True, slots=True)
class StageLosses:
    stage: HistoricalPipelineStage
    input_count: int
    output_count: int
    rejected_count: int
    pending_count: int
    failed_count: int
    not_selected_count: int


@dataclass(frozen=True, slots=True)
class PipelineLosses:
    """Reasons are subsets of stage counts. Missing model inputs do not identify an absent industry model."""

    requested_days: int
    evidence_days: int
    stages: tuple[StageLosses, ...]
    heat_by_board: tuple[tuple[Board, int], ...]
    history_failures: tuple[tuple[str, int], ...]
    model_inputs_unavailable: int | None


def MeasurePipelineLosses(days: tuple[tuple[HistoricalStageSnapshot, ...], ...]) -> PipelineLosses:
    """Include a date only when its entire stage chain and attributable counts reconcile."""
    complete: list[tuple[HistoricalStageSnapshot, ...]] = []
    reasons: Counter[str] = Counter()
    for day in days:
        direct = _day_reasons(day)
        if direct is not None:
            complete.append(day)
            reasons.update(direct)
    if not complete:
        return PipelineLosses(len(days), 0, (), (), (), None)
    stages = tuple(
        StageLosses(
            group[0].stage,
            sum(item.input_count for item in group),
            sum(item.output_count for item in group),
            sum(item.rejected_count for item in group),
            sum(item.pending_count for item in group),
            sum(item.failed_count for item in group),
            sum(item.not_selected_count for item in group if item.not_selected_count is not None),
        )
        for group in zip(*complete, strict=True)
    )
    return PipelineLosses(
        len(days), len(complete), stages,
        tuple((board, reasons[code]) for board, code in _HEAT_REASONS),
        tuple(sorted((code, reasons[code]) for code in reasons.keys() & (_HISTORY_FAILURES | _LIQUIDITY_FAILURES))),
        reasons[_MODEL_UNAVAILABLE],
    )


def _day_reasons(day: tuple[HistoricalStageSnapshot, ...]) -> Counter[str] | None:
    if len(day) != len(PIPELINE_STAGE_ORDER) or any(
        not isinstance(item, HistoricalStageSnapshot) or item.stage.value != stage
        for item, stage in zip(day, PIPELINE_STAGE_ORDER, strict=True)
    ):
        return None
    reasons: Counter[str] = Counter()
    previous = None
    for position, item in enumerate(day, 1):
        if (
            item.stage_order != position or item.not_selected_count is None
            or item.input_count != (
                item.output_count + item.rejected_count + item.pending_count + item.failed_count + item.not_selected_count
            )
            or previous is not None and (
                previous.output_batch_id != item.input_batch_id or previous.output_count != item.input_count
            )
        ):
            return None
        previous = item
        # The dynamic filter records one first rejection. Informational reasons can
        # describe survivors, and fixed selection combines board limits and ranking.
        recorded = {reason.code: reason.count for reason in item.reasons if reason.severity is not HistoricalSeverity.INFO}
        if item.stage is HistoricalPipelineStage.DYNAMIC_FILTER:
            heat = {code: recorded[code] for _, code in _HEAT_REASONS if code in recorded}
            if sum(heat.values()) > item.rejected_count:
                return None
            reasons.update(heat)
        pending = {code: recorded[code] for code in recorded.keys() & _pending_reasons(item.stage)}
        if sum(pending.values()) > item.pending_count:
            return None
        reasons.update(pending)
    return reasons


def _pending_reasons(stage: HistoricalPipelineStage) -> frozenset[str]:
    if stage is HistoricalPipelineStage.DYNAMIC_FILTER:
        return _LIQUIDITY_FAILURES
    if stage is HistoricalPipelineStage.MARKET_FEATURES:
        return _LIQUIDITY_FAILURES | _HISTORY_FAILURES | {_MODEL_UNAVAILABLE}
    if stage in (HistoricalPipelineStage.MODEL_FILTER, HistoricalPipelineStage.LOCAL_SCORE):
        return _HISTORY_FAILURES | {_MODEL_UNAVAILABLE}
    return frozenset()


__all__ = [
    "MeasurePipelineLosses",
    "PipelineLosses",
    "StageLosses",
]
