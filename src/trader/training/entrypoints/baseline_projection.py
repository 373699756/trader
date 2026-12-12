"""Public, aggregate-only JSON for the joint group C baseline."""

from __future__ import annotations

from trader.recommendation.domain.publication.models import Strategy
from trader.recommendation.domain.scoring.profile_identity import D25ScoreScale, RankingSource, TomorrowScoreScale
from trader.training.application.research_baseline import ProfileBaseline, ResearchBaseline
from trader.training.domain.evaluation.baseline_training import BaselineModel, BaselineTraining
from trader.training.domain.evaluation.frozen_baseline import BASELINE_SEATS, BaselineMetrics, DailyPrecision
from trader.training.domain.evaluation.research_identity import CanonicalResearchHash
from trader.training.domain.evaluation.seat_performance import SeatPerformance


def _rate(numerator: int, denominator: int) -> float | None:
    return numerator / denominator if denominator else None


def _daily(row: DailyPrecision) -> dict[str, object]:
    settled = not row.unknown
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
    }


def _metrics(metrics: BaselineMetrics, performance: SeatPerformance, strategy: Strategy) -> dict[str, object]:
    missing_days = metrics.requested_days - metrics.frozen_days
    seats = metrics.requested_days * BASELINE_SEATS
    unknown = missing_days * BASELINE_SEATS + metrics.pending
    empty = metrics.frozen_days * BASELINE_SEATS - metrics.selected
    mature = metrics.selected - metrics.pending
    return {
        "requested_days": metrics.requested_days,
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
        "mature_seat_calibration": {
            "rows": mature,
            "brier": metrics.seat_calibration.brier,
            "ece": metrics.seat_calibration.ece,
        },
    }


def _validation(model: BaselineModel) -> dict[str, object]:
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
        "training": None if model is None else {
            "production_model_identity": model.model_identity,
            "reused": model.reused,
            "source_cutoff": model.quality.source_cutoff.isoformat(),
            "trained_at": model.quality.trained_at.isoformat(),
            "daily_close_validation": _validation(model),
        },
    }


def _training(job: BaselineTraining | None) -> dict[str, object] | None:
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
        "training": _training(report.training),
        "profiles": [_profile(item) for item in report.profiles],
        "full_population_parity_proven": False,
        "return_validation_passed": False,
        "terminal_holdout_opened": False,
        "production_authority": False,
    }
