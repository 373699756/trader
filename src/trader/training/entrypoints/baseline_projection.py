"""Public, aggregate-only JSON for the joint group C baseline."""

from __future__ import annotations

from trader.recommendation.domain.publication.models import Strategy
from trader.recommendation.domain.scoring.profile_identity import D25ScoreScale, RankingSource, TomorrowScoreScale
from trader.training.application.research_baseline import ProfileBaseline, ResearchBaseline
from trader.training.domain.evaluation.baseline_downside import (
    ClosePerformance,
    DownsideArm,
    DownsideComparison,
    DownsideDay,
    DownsideGroups,
    DownsideWindow,
)
from trader.training.domain.evaluation.baseline_training import BaselineModel, BaselineTraining
from trader.training.domain.evaluation.frozen_baseline import (
    BASELINE_SEATS,
    BaselineMetrics,
    DailyPrecision,
    SeatHitForecast,
)
from trader.training.domain.evaluation.research_identity import CanonicalResearchHash
from trader.training.domain.evaluation.seat_performance import SeatPerformance, SeatReturnOrder
from trader.training.domain.evaluation.selection_experiment import SELECTION_COST_BPS


def _rate(numerator: int, denominator: int) -> float | None:
    return numerator / denominator if denominator else None


def _close_performance(result: ClosePerformance) -> dict[str, object]:
    return {
        "selected": result.selected,
        "empty_seats": result.slots - result.selected,
        "pending": result.pending,
        "known_hits": result.known_hits,
        "hits": None if result.pending else result.known_hits,
        "selected_hit_rate": None if result.pending else _rate(result.known_hits, result.selected),
        "fixed_six_hit_rate": None if result.pending else _rate(result.known_hits, result.slots),
        "priced": result.priced,
        "negative_returns": result.negative,
        "losses_at_least_five_pct": result.losses_at_least_five_pct,
        "mean_return_pct": result.mean_pct,
        "fixed_six_mean_return_pct": result.fixed_six_mean_pct,
        "after_cost_mean_return_pct": result.after_cost_mean_pct,
        "fixed_six_after_cost_mean_return_pct": result.fixed_six_after_cost_mean_pct,
    }


def _downside_arm(arm: DownsideArm | None) -> dict[str, object] | None:
    if arm is None:
        return None
    return {
        **_close_performance(arm.selected),
        "action_counts": dict(arm.actions),
        "executable": _close_performance(arm.executable) if arm.executable is not None else None,
    }


def _downside_groups(groups: DownsideGroups | None) -> dict[str, object]:
    return {
        "original": _downside_arm(groups.original if groups else None),
        "downside_pass": _downside_arm(groups.downside_pass if groups else None),
        "first_k": _downside_arm(groups.first_k if groups else None),
    }


def _downside_day(day: DownsideDay) -> dict[str, object]:
    k = len(day.pass_ranks) if day.groups is not None and not day.unknown_ranks else None
    return {
        "trade_date": day.trade_date.isoformat(),
        "status": day.status,
        "actions_by_rank": day.actions if day.groups is not None else None,
        "pass_ranks": day.pass_ranks if day.groups is not None else None,
        "unknown_ranks": day.unknown_ranks if day.groups is not None else None,
        "k": k,
        **_downside_groups(day.groups),
    }


def _downside_window(window: DownsideWindow) -> dict[str, object]:
    return {
        "days": len(window.dates),
        "dates": [day.isoformat() for day in window.dates],
        **_downside_groups(window.groups),
    }


def _downside_comparison(comparison: DownsideComparison) -> dict[str, object]:
    return {
        "scope": "frozen_seats_close_return_scenarios",
        "cost_scenarios_bps": SELECTION_COST_BPS,
        "tradability_verified": False,
        "net_excess_after_costs": None,
        "intraday_maximum_adverse_excursion": None,
        "daily": [_downside_day(day) for day in comparison.daily],
        "observed": _downside_window(comparison.observed),
        "strategy_common": _downside_window(comparison.strategy_common),
        "all_common": _downside_window(comparison.all_common),
    }


def _hit_forecast(forecast: SeatHitForecast) -> dict[str, object]:
    return {
        "rows": forecast.rows,
        "expected_hits": forecast.expected_hits,
        "actual_hits": forecast.actual_hits,
        "expected_minus_actual": forecast.expected_minus_actual,
    }


def _daily(row: DailyPrecision) -> dict[str, object]:
    settled = not row.unknown
    forecast = row.hit_forecast
    return {
        "trade_date": row.trade_date.isoformat(),
        "status": "missing" if row.selected is None else "pending" if row.pending else "settled",
        "selected": row.selected,
        "empty_seats": BASELINE_SEATS - row.selected if row.selected is not None else None,
        "unknown_seats": row.unknown,
        "known_hits": row.known_hits,
        "hits": row.known_hits if settled else None,
        "precision_at_6": row.known_hits / BASELINE_SEATS if settled else None,
        "precision_at_6_lower": row.known_hits / BASELINE_SEATS,
        "precision_at_6_upper": (row.known_hits + row.unknown) / BASELINE_SEATS,
        "selected_hit_rate": _rate(row.known_hits, row.selected) if settled and row.selected else None,
        "mature_without_probability": (
            row.selected - row.pending - forecast.rows if row.selected is not None and forecast is not None else None
        ),
        "mature_seat_calibration": _hit_forecast(forecast) if forecast is not None else None,
    }


def _attribution(metrics: BaselineMetrics) -> dict[str, object]:
    evidence = metrics.pipeline_losses
    return {
        "days_with_verified_stages": evidence.evidence_days,
        "days_without_verified_stages": metrics.requested_days - evidence.evidence_days,
        "stages": [{
            "stage": stage.stage.value, "inputs": stage.input_count, "outputs": stage.output_count,
            "rejected": stage.rejected_count, "pending": stage.pending_count, "failed": stage.failed_count,
            "not_selected": stage.not_selected_count,
        } for stage in evidence.stages],
        "heat_rejections": {board.value: count for board, count in evidence.heat_by_board} if evidence.evidence_days else None,
        "named_history_failures": dict(evidence.history_failures) if evidence.evidence_days else None,
        "model_inputs_unavailable": evidence.model_inputs_unavailable,
        "seat_actions_and_vetoes": {
            item.category: {
                "selected": item.selected, "hits": item.hits, "pending": item.pending,
                "misses": item.selected - item.hits - item.pending,
            } for item in metrics.actions
        } if metrics.frozen_days else None,
        "unproven": {
            "static_qualification_errors": "point_in_time_qualification_required",
            "excluded_hits": "unselected_settlements_required",
            "factor_or_model_error": "paired_ablation_required",
            "missing_industry_models": "model_routing_evidence_required",
            "rank_vs_board_limit": "preselection_population_required",
            "previous_model_replacements": "matching_group_b_required",
        },
    }


def _metrics(metrics: BaselineMetrics, performance: SeatPerformance, strategy: Strategy) -> dict[str, object]:
    missing_days = metrics.requested_days - metrics.frozen_days
    seats = metrics.requested_days * BASELINE_SEATS
    unknown = missing_days * BASELINE_SEATS + metrics.pending
    empty = metrics.frozen_days * BASELINE_SEATS - metrics.selected
    mature = metrics.selected - metrics.pending
    return {
        "requested_days": metrics.requested_days,
        "attribution": _attribution(metrics),
        "frozen_days": metrics.frozen_days,
        "missing_days": missing_days,
        "settled_days": metrics.settled_days,
        "selected": metrics.selected,
        "empty_seats": empty,
        "empty_rate_on_frozen_days": _rate(empty, metrics.frozen_days * BASELINE_SEATS),
        "pending": metrics.pending,
        "mature": mature,
        "known_hits": metrics.hits,
        "unknown_seat_rate": _rate(unknown, seats),
        "fixed_six_hit_rate_lower": _rate(metrics.hits, seats),
        "fixed_six_hit_rate_upper": _rate(metrics.hits + unknown, seats),
        "settled_day_hits": metrics.settled_day_hits,
        "settled_day_seats": metrics.settled_day_seats,
        "fixed_six_hit_rate": _rate(metrics.settled_day_hits, metrics.settled_days * BASELINE_SEATS),
        "selected_hit_rate": _rate(metrics.settled_day_hits, metrics.settled_day_seats),
        "mean_hits_per_settled_day": _rate(metrics.settled_day_hits, metrics.settled_days),
        "at_least_one_hit_rate": _rate(metrics.one_or_more_days, metrics.settled_days),
        "at_least_two_hits_rate": _rate(metrics.two_or_more_days, metrics.settled_days),
        "precision_at_3": _rate(metrics.top_three_hits, 3 * metrics.settled_days),
        "precision_at_1": _rate(metrics.first_hits, metrics.settled_days),
        "longest_miss_streak_on_requested_dates": metrics.longest_miss_streak,
        "turnover_pairs": performance.turnover_pairs,
        "turnover": performance.turnover,
        "boards": [{
            "board": item.board.value,
            "selected": item.selected,
            "mature": item.mature,
            "hits": item.hits,
            "mature_hit_rate": _rate(item.hits, item.mature),
            "return_count": item.return_count,
            "mean_return_pct": item.mean_return_pct,
        } for item in performance.boards],
        "d25_close_returns": {
            "count": performance.d25_return_count,
            "mean_pct_by_session": {
                f"t_plus_{offset}": value
                for offset, value in enumerate(performance.d25_mean_returns_pct, start=2)
            } if performance.d25_mean_returns_pct is not None else None,
            "mean_worst_close_pct": performance.d25_mean_worst_close_return_pct,
            "worst_close_pct": performance.d25_worst_close_return_pct,
        } if strategy is Strategy.D25 else None,
        "model_filter": {
            "days_with_counts": metrics.coverage_days,
            "inputs": metrics.model_inputs if metrics.coverage_days else None,
            "outputs": metrics.model_outputs if metrics.coverage_days else None,
            "coverage": _rate(metrics.model_outputs, metrics.model_inputs),
        },
        "realized_returns": {
            "count": metrics.return_count,
            "mature_without_return": mature - metrics.return_count,
            "mean_pct": metrics.mean_return_pct,
            "worst_pct": metrics.worst_return_pct,
            "negative_rate": _rate(metrics.negative_returns, metrics.return_count),
            "loss_at_least_5pct_rate": _rate(metrics.losses_at_least_five_pct, metrics.return_count),
        },
        "mature_without_probability": mature - metrics.hit_forecast.rows,
        "mature_seat_calibration": {
            **_hit_forecast(metrics.hit_forecast),
            "brier": metrics.seat_calibration.brier,
            "ece": metrics.seat_calibration.ece,
        },
    }


def ProjectBaselineValidation(model: BaselineModel) -> dict[str, object]:
    calibration = model.quality.diagnostic_calibration or model.quality.calibration
    return {
        "model_identity": model.diagnostic_model_identity,
        "dates": [day.isoformat() for day in model.assessment_dates],
        "scored_rows": model.quality.scored_rows,
        "positive_rows": model.positive_rows,
        "labeled_rows": model.labeled_rows,
        "labeled_coverage": _rate(model.quality.scored_rows, model.labeled_rows) if model.labeled_rows is not None else None,
        "date_coverage_complete": model.quality.coverage_complete,
        "brier": model.quality.brier,
        "baseline_brier": model.quality.baseline_brier,
        "calibration": {
            "method": calibration.method,
            "raw_slope": calibration.raw_slope,
            "slope": calibration.slope,
            "intercept": calibration.intercept,
            "constant_scores": calibration.constant_scores,
            "rows": calibration.rows,
            "positive_rows": calibration.positive_rows,
        },
    }


def _observation(item: ProfileBaseline) -> dict[str, object]:
    observation = item.observation
    days = observation.days
    complete = tuple(day for day in days if not day.pending)
    return {
        "scope": "post_training_formal_freezes",
        "model_identity": item.model.model_identity if item.model is not None else None,
        "training_time": item.model.quality.trained_at.isoformat() if item.model is not None else None,
        "first_date": days[0].trade_date.isoformat() if days else None,
        "last_date": days[-1].trade_date.isoformat() if days else None,
        "requested_days": item.observed.requested_days,
        "bound_days": len(days),
        "excluded_days_by_reason": dict(observation.excluded),
        "settled_days": len(complete),
        "settled_fixed_six_hit_rate": _rate(sum(day.known_hits for day in complete), len(complete) * BASELINE_SEATS),
        "ready_pipeline_days": sum(day.pipeline_state == "ready" for day in days),
        "degraded_pipeline_days": sum(day.pipeline_state == "degraded" for day in days),
        "failed_pipeline_days": sum(day.pipeline_state == "failed" for day in days),
        "unverified_pipeline_days": sum(day.pipeline_state == "unknown" for day in days),
        "gaps": list(observation.gaps),
        "preregistered_observation_proven": False,
        "daily": [{
            "trade_date": day.trade_date.isoformat(),
            "model_age_seconds_at_commit": day.model_age_seconds,
            "model_filter_inputs": day.inputs,
            "model_filter_outputs": day.outputs,
            "model_filter_coverage": _rate(day.outputs, day.inputs) if day.outputs is not None and day.inputs else None,
            "selected": day.selected,
            "pending": day.pending,
            "known_hits": day.known_hits,
            "hits": day.known_hits if not day.pending else None,
            "priced": day.priced,
            "mean_return_pct": day.mean_return_pct,
            "risk_vetoes": day.vetoes,
            "pipeline_state": day.pipeline_state,
            "maximum_source_age_seconds": day.maximum_source_age_seconds,
            "slowest_stage_ms": day.slowest_stage_ms,
            "gaps": list(day.gaps),
        } for day in days],
    }


def _return_order(order: SeatReturnOrder) -> dict[str, object]:
    return {
        "dates": [day.isoformat() for day in order.dates],
        "days": len(order.dates),
        "mean_return_by_rank_pct": order.mean_return_by_rank_pct,
        "top_three_mean_pct": order.top_three_mean_pct,
        "bottom_three_mean_pct": order.bottom_three_mean_pct,
        "top_minus_bottom_pp": order.top_minus_bottom_pp,
        "first_minus_last_pp": order.first_minus_last_pp,
        "earlier_higher": order.earlier_higher,
        "tied": order.tied,
        "later_higher": order.later_higher,
    }


def _profile(item: ProfileBaseline) -> dict[str, object]:
    model = item.model
    scale = TomorrowScoreScale(item.profile) if item.target.strategy is Strategy.TOMORROW else D25ScoreScale(item.profile)
    return {
        "profile": item.profile,
        "strategy": item.target.strategy.value,
        "prediction_target": item.target.identity,
        "score_scale": scale,
        "ranking_source": RankingSource(scale),
        "evidence_hash": item.evidence_hash,
        "observed_model_count": item.observed_models,
        "excluded_days_by_reason": dict(item.excluded_dates),
        "daily": [_daily(row) for row in item.observed.daily],
        "observed": _metrics(item.observed, item.observed_performance, item.target.strategy),
        "common_settled": _metrics(item.common, item.common_performance, item.target.strategy),
        "downside_comparison": _downside_comparison(item.downside),
        "six_seat_order": {
            "observed": _return_order(item.observed_order),
            "strategy_common": _return_order(item.strategy_order),
            "all_common": _return_order(item.common_order),
        },
        "forward_observation": _observation(item),
        "adoption": {
            "decision": "retain_current",
            "production_authority": False,
            "blockers": list(item.observation.adoption_blockers),
            "rollback": {
                "automatic": False,
                "requires_manual_authorization": True,
                "requirements": [
                    "verify_prior_release_and_matching_data_copy",
                    "restore_complete_release_with_matching_copy",
                    "never_write_new_data_into_prior_database",
                    "preserve_formal_and_shadow_identities",
                    "verify_other_profiles_and_strategies_unchanged",
                ],
            },
        },
        "training": None if model is None else {
            "production_model_identity": model.model_identity,
            "reused": model.reused,
            "source_cutoff": model.quality.source_cutoff.isoformat(),
            "trained_at": model.quality.trained_at.isoformat(),
            "daily_close_validation": ProjectBaselineValidation(model),
        },
    }


def ProjectBaselineTraining(job: BaselineTraining | None) -> dict[str, object] | None:
    if job is None:
        return None
    reused = sum(model.reused for model in job.models)
    return {
        "mode": "cold" if not reused else "reuse" if reused == len(job.models) else "mixed",
        "reused_models": reused,
        "elapsed_seconds": job.elapsed_seconds,
        "history_snapshot_hash": job.history_snapshot_hash,
        "industry_content_hash": job.industry_content_hash,
    }


def ProjectResearchBaseline(report: ResearchBaseline) -> dict[str, object]:
    return {
        "status": "baseline_completed" if report.complete else "historical_data_insufficient",
        "group": "C",
        "scope": "formal_freezes_and_mature_settlements",
        "content_hash": CanonicalResearchHash(report),
        "gaps": list(report.gaps),
        "calendar_source": "explicit_dates" if report.explicit_dates else "latest_freeze_dates_union",
        "dates": [day.isoformat() for day in report.dates],
        "common_settled_dates": [day.isoformat() for day in report.common_dates],
        "unproven_metrics": [
            "full_population_rank_ic", "full_population_ndcg_at_6", "market_regime_stability",
            "excess_over_eligible_universe", "net_excess_after_costs", "portfolio_maximum_drawdown",
            "intraday_maximum_adverse_excursion",
        ],
        "training": ProjectBaselineTraining(report.training),
        "profiles": [_profile(item) for item in report.profiles],
        "full_population_parity_proven": False,
        "return_validation_passed": False,
        "terminal_holdout_opened": False,
        "production_authority": False,
    }
