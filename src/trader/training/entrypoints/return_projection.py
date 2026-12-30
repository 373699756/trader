"""Public, read-only output of one daily research trial."""

from __future__ import annotations

from datetime import date

from trader.training.application.return_evaluation import ReturnEvaluation
from trader.training.domain.evaluation.return_metrics import ReturnMetrics, ReturnReport, ReturnSummary
from trader.training.entrypoints.history_qualification_projection import ProjectHistoryQualification


def _period(days: tuple[date, ...]) -> dict[str, object]:
    return {"count": len(days), "start": days[0].isoformat(), "end": days[-1].isoformat()}


def _summary(summary: ReturnSummary) -> dict[str, object]:
    return {
        "slots": summary.slots,
        "selected": summary.selected,
        "empty_days": summary.empty_days,
        "complete_days": summary.complete_days,
        "universe": summary.universe,
        "scored": summary.scored,
        "hits": summary.hits,
        "pending": summary.pending,
        "priced": summary.priced,
        "negative": summary.negative,
        "losses_at_least_five_pct": summary.losses_at_least_five_pct,
        "hit_rate": summary.hit_rate,
        "known_mean_pct": summary.known_mean_pct,
        "mean_pct": summary.mean_pct,
        "fixed_six_mean_pct": summary.fixed_six_mean_pct,
        "costs": [
            {
                "bps": cost.bps,
                "selected_mean_pct": cost.selected_mean_pct,
                "fixed_six_mean_pct": cost.fixed_six_mean_pct,
                "known_selected_mean_pct": cost.known_selected_mean_pct,
            }
            for cost in summary.costs
        ],
    }


def _metrics(metrics: ReturnMetrics | None) -> dict[str, object] | None:
    if metrics is None:
        return None
    return {
        "summary": _summary(metrics.total),
        "daily": [
            {
                "trade_date": day.trade_date.isoformat(),
                "selected": list(day.selected),
                "probabilities": list(day.probabilities),
                "hits": list(day.hits),
                "returns_pct": list(day.returns_pct),
                "summary": _summary(day.summary),
            }
            for day in metrics.days
        ],
    }


def _trial(trial: ReturnReport) -> dict[str, object]:
    return {
        "model": trial.model,
        "factors": list(trial.factors),
        "scope": trial.scope,
        "hit_rows": trial.hit_rows,
        "return_rows": trial.return_rows,
        "calibration": {
            "rows": trial.calibration_rows,
            "method": trial.calibration_method,
            "raw_slope": trial.raw_slope,
            "slope": trial.slope,
            "constant": trial.constant,
        },
        "grouping_issue": trial.grouping_issue,
        "candidate": _metrics(trial.candidate),
        "matched_original_days": trial.matched_original_days,
        "matched_original": _metrics(trial.matched_original),
        "matched_local": _metrics(trial.matched_local),
        "matched_local_proxy": _metrics(trial.matched_local_proxy),
    }


def ProjectReturnEvaluation(report: ReturnEvaluation) -> dict[str, object]:
    split = report.split
    status = "blocked" if report.issue else "development_completed" if report.trials else "preflight_ready"
    return {
        "status": status,
        "profile": report.profile,
        "strategy": report.strategy.value,
        "scope": "published_daily_close_proxy",
        "production_authority": False,
        "point_in_time_parity": False,
        "terminal_holdout_opened": False,
        "holdout_start": report.holdout_start.isoformat() if report.holdout_start else None,
        "snapshot_hash": report.snapshot_hash,
        "plan_hash": report.plan_hash,
        "implementation_hash": report.implementation_hash,
        "universe_size": report.universe_size,
        "available_sessions": report.available_sessions,
        "prior_sessions": report.prior_sessions,
        "fitting_days": report.fitting_days,
        "evaluation_days": report.evaluation_days,
        "maximum_evaluation_days": report.maximum_evaluation_days,
        "workspace_bytes": report.workspace_bytes,
        "capacity_bytes": report.capacity_bytes,
        "issue": report.issue,
        "tomorrow_raw_qfq_conflicts": report.tomorrow_raw_qfq_conflicts,
        "periods": None if split is None else {
            "fitting": _period(split.fitting),
            "early": _period(split.early),
            "calibration": _period(split.calibration),
            "evaluation": _period(split.evaluation),
        },
        "qualification": ProjectHistoryQualification(report.qualification) if report.qualification else None,
        "trials": [_trial(trial) for trial in report.trials],
    }
