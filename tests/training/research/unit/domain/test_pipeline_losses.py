"""Only a fully reconciled freeze can contribute pipeline loss counts."""

from dataclasses import replace
from datetime import datetime
from zoneinfo import ZoneInfo

from trader.recommendation.domain.evidence.pipeline import PIPELINE_STAGE_ORDER
from trader.recommendation.domain.market.models import Board
from trader.recommendation.domain.publication.historical_pipeline import (
    HistoricalPipelineStage,
    HistoricalSeverity,
    HistoricalSourceHealth,
    HistoricalSourceState,
    HistoricalStageReason,
    HistoricalStageSnapshot,
    HistoricalStageState,
)
from trader.training.domain.evaluation.pipeline_losses import MeasurePipelineLosses, StageLosses


def _reason(code: str, count: int = 1, severity: HistoricalSeverity = HistoricalSeverity.WARNING) -> HistoricalStageReason:
    return HistoricalStageReason(code, code, count, severity)


def _day(day: int) -> tuple[HistoricalStageSnapshot, ...]:
    as_of = datetime(2026, 8, day, 15, tzinfo=ZoneInfo("Asia/Shanghai"))
    health = HistoricalSourceHealth(HistoricalSourceState.READY, 1, 1, as_of, 0.0)
    reasons = {
        "static_filter": (_reason("historical_st_unverified", 8, HistoricalSeverity.INFO), _reason("data_pending")),
        "dynamic_filter": (
            _reason("main_board_too_hot", 2),
            _reason("star_board_too_hot"),
            _reason("chinext_board_too_hot"),
            _reason("missing_liquidity_history"),
        ),
        "market_features": (_reason("history_snapshot_unavailable"), _reason("strategy_history_insufficient")),
        "model_filter": (_reason("production_model_features_missing"), _reason("history_window_insufficient")),
        "risk_review": (_reason("main_board_too_hot"),),
    }
    counts = {
        "static_filter": (2, 1, 0),
        "dynamic_market": (0, 0, 1),
        "dynamic_filter": (5, 1, 0),
        "market_features": (0, 3, 0),
        "model_filter": (0, 3, 0),
    }
    snapshots = []
    inputs = 30
    for index, key in enumerate(PIPELINE_STAGE_ORDER, 1):
        rejected, pending, failed = counts.get(key, (0, 0, 0))
        unselected = inputs - 6 if key == "fixed_selection" else 0
        outputs = inputs - rejected - pending - failed - unselected
        snapshots.append(
            HistoricalStageSnapshot(
                HistoricalPipelineStage(key),
                index,
                f"batch-{index - 1}",
                f"batch-{index}",
                as_of,
                HistoricalStageState.READY,
                inputs,
                outputs,
                rejected,
                pending,
                failed,
                reasons.get(key, ()),
                health,
                1,
                False,
                unselected,
            )
        )
        inputs = outputs
    return tuple(snapshots)


def test_measures_direct_reasons_without_turning_unverified_st_or_all_pending_into_losses() -> None:
    result = MeasurePipelineLosses((_day(3), (), _day(4)))
    assert (result.requested_days, result.evidence_days) == (3, 2)
    assert tuple(stage.stage.value for stage in result.stages) == PIPELINE_STAGE_ORDER
    assert result.stages[1] == StageLosses(HistoricalPipelineStage.STATIC_FILTER, 60, 54, 4, 2, 0, 0)
    assert result.stages[2].failed_count == 2
    assert result.stages[8] == StageLosses(HistoricalPipelineStage.FIXED_SELECTION, 28, 12, 0, 0, 0, 16)
    assert dict(result.heat_by_board) == {Board.MAIN: 4, Board.CHINEXT: 2, Board.STAR: 2}
    assert dict(result.history_failures) == {
        "missing_liquidity_history": 2,
        "history_snapshot_unavailable": 2,
        "strategy_history_insufficient": 2,
        "history_window_insufficient": 2,
    }
    assert result.model_inputs_unavailable == 2


def test_invalid_chains_are_excluded_wholesale() -> None:
    day = _day(3)
    result = MeasurePipelineLosses((
        (),
        day[:-1],
        tuple(reversed(day)),
        (replace(day[0], not_selected_count=None), *day[1:]),
        (replace(day[0], not_selected_count=1), *day[1:]),
        (replace(day[0], output_batch_id="another-batch"), *day[1:]),
        (*day[:3], replace(day[3], reasons=(_reason("main_board_too_hot", 6),)), *day[4:]),
        (*day[:4], replace(day[4], reasons=(_reason("history_snapshot_unavailable", 4),)), *day[5:]),
    ))
    assert (result.requested_days, result.evidence_days) == (8, 0)
    assert result.stages == result.heat_by_board == result.history_failures == ()
    assert result.model_inputs_unavailable is None


def test_informational_reasons_even_with_known_codes_are_not_exits() -> None:
    day = tuple(
        replace(item, reasons=tuple(replace(reason, severity=HistoricalSeverity.INFO) for reason in item.reasons))
        for item in _day(3)
    )
    result = MeasurePipelineLosses((day,))
    assert result.evidence_days == 1
    assert result.history_failures == ()
    assert result.model_inputs_unavailable == 0
    assert dict(result.heat_by_board) == {Board.MAIN: 0, Board.CHINEXT: 0, Board.STAR: 0}
