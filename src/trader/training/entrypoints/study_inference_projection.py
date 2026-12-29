"""Aggregate-only public projection of paired daily research diagnostics."""

from trader.training.domain.evaluation.paired_statistics import PreregisteredBootstrapResult
from trader.training.domain.evaluation.study_coefficients import SummarizeStudyCoefficients
from trader.training.domain.evaluation.study_inference import (
    StudyCostInference,
    StudyInference,
    StudyRisk,
    StudySegment,
)
from trader.training.domain.evaluation.study_run import CalibrationReceipt


def ProjectCoefficientStability(receipts: tuple[CalibrationReceipt, ...]) -> list[dict[str, object]]:
    evidence = SummarizeStudyCoefficients(tuple(receipt.coefficients for receipt in receipts))
    return [{
        "regime": item.regime,
        "feature_index": item.feature_index,
        "folds": item.folds,
        "missing_folds": item.missing_folds,
        "mean": item.mean,
        "standard_deviation": item.standard_deviation,
        "positive_count": item.positive_count,
        "negative_count": item.negative_count,
        "zero_count": item.zero_count,
        "sign_stable": item.sign_stable,
    } for item in evidence]


def _interval(estimate: PreregisteredBootstrapResult | None, *, paired: bool = False) -> dict[str, object] | None:
    if estimate is None:
        return None
    if paired:
        return {
            "mean": estimate.paired_metric_observed_mean,
            "lower_95": estimate.paired_metric_confidence_lower,
            "upper_95": estimate.paired_metric_confidence_upper,
        }
    return {
        "mean": estimate.observed_mean,
        "lower_95": estimate.confidence_lower,
        "upper_95": estimate.confidence_upper,
        "p_value": estimate.p_value,
        "seed": estimate.seed,
        "sample_days": estimate.sample_count,
        "valid": estimate.valid,
        "invalid_reason": estimate.invalid_reason,
    }


def _cost(cost: StudyCostInference) -> dict[str, object]:
    return {
        "cost_bps": cost.cost_bps,
        "stress_only": cost.cost_bps == 100,
        "mean_net_pct": cost.mean_net_pct,
        "mean_net_excess_pct": cost.mean_excess_pct,
        "mean_increment_pct": cost.mean_increment_pct,
        "net_pct": _interval(cost.net),
        "net_excess_pct": _interval(cost.increment, paired=True),
        "increment_pct": _interval(cost.increment),
    }


def _segment(segment: StudySegment) -> dict[str, object]:
    return {
        "days": segment.days,
        "precision_at_6": segment.precision_at_6,
        "precision_increment": segment.precision_increment,
        "mean_net_excess_20bp_pct": segment.mean_excess_20bp_pct,
        "mean_increment_20bp_pct": segment.mean_increment_20bp_pct,
    }


def _risk(risk: StudyRisk) -> dict[str, object]:
    return {
        "close_loss_at_least_5pct_rate": risk.loss_rate,
        "turnover_at_6": risk.turnover,
        "max_cumulative_excess_drawdown_20bp_pct": risk.max_drawdown_pct,
    }


def ProjectStudyInference(report: StudyInference) -> dict[str, object]:
    return {
        "candidate_id": report.candidate_id,
        "scope": "daily_development_proxy",
        "days": report.days,
        "block_days": report.hit_rate.block_days,
        "repetitions": report.hit_rate.repetitions,
        "precision_at_6": _interval(report.hit_rate, paired=True),
        "precision_increment": _interval(report.hit_rate),
        "costs": [_cost(item) for item in report.costs],
        "holm": {
            "alpha": 0.05,
            "joint_p_value": report.holm.p_value,
            "family_rank": report.holm.family_rank,
            "threshold": report.holm.threshold,
            "rejected_null": report.holm.rejected_null,
        },
        "return_rank_coverage_top20": _interval(report.recall),
        "return_rank_coverage_top50": _interval(report.recall, paired=True),
        "risk": _risk(report.risk),
        "control_risk": _risk(report.control_risk),
        "by_year": {str(item.key): _segment(item) for item in report.years},
        "by_regime": {str(item.key): _segment(item) for item in report.regimes},
        "proxy_passed": report.proxy_passed,
        "failures": list(report.failures),
        "terminal_eligible": report.terminal_eligible,
        "evidence_gaps": list(report.evidence_gaps),
    }
