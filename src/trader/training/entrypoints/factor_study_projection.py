"""Whitelist aggregate evidence for the offline factor comparison command."""

from __future__ import annotations

from trader.training.application.factor_study import FactorStudyReport
from trader.training.domain.evaluation.study_factor_screen import (
    EMBARGO_SESSIONS,
    FITTING_SESSIONS,
    REDUNDANCY_THRESHOLD,
    FactorBucket,
    FactorComparison,
    FactorResult,
)
from trader.training.domain.evaluation.study_factors import STUDY_FACTORS


def _bucket(result: FactorBucket) -> dict[str, object]:
    return {
        "observations": result.observations,
        "mature": result.mature,
        "hits": result.hits,
        "hit_rate": result.hits / result.mature if result.mature else None,
        "priced": result.priced,
        "mean_return_pct": result.mean_return_pct,
    }


def _comparison(result: FactorComparison) -> dict[str, object]:
    return {
        "paired_days": result.paired_days,
        "pending_days": result.pending_days,
        "reference_seats": result.reference_seats,
        "alternative_seats": result.alternative_seats,
        "reference_hits": result.reference_hits,
        "alternative_hits": result.alternative_hits,
        "hits_delta_per_day": result.hits_delta_per_day,
        "priced_days": result.priced_days,
        "mean_return_delta_pct": result.mean_return_delta_pct,
    }


def _factor(result: FactorResult) -> dict[str, object]:
    return {
        "name": result.name,
        "family": result.family,
        "lookback_sessions": result.sessions,
        "observations": result.observations,
        "available": result.available,
        "missing": result.observations - result.available,
        "coverage": result.available / result.observations if result.observations else None,
        "constant_days": result.constant_days,
        "standardized": result.standardized,
        "above_five_sigma": result.outliers,
        "ic_basis": "market_x_body_return" if result.family == "market" else "raw_factor",
        "hit_rank_ic": result.hit_rank_ic,
        "return_rank_ic": result.return_rank_ic,
        "hit_ic_days": result.hit_ic_days,
        "hit_ic_ratio": result.hit_ic_ratio,
        "directional_agreement": result.directional_agreement,
        "quintiles_low_to_high": [_bucket(item) for item in result.buckets],
        "add_to_reference": _comparison(result.addition),
        "remove_from_combined": _comparison(result.removal),
        "decision": result.decision,
        "preferred": result.preferred,
    }


def ProjectFactorStudy(report: FactorStudyReport) -> dict[str, object]:
    """No per-security evidence, labels, intermediate fitted parameters or predictions."""
    return {
        "complete": report.complete,
        "scope": "development_daily_proxy",
        "production_admission": False,
        "qualification_issues": list(report.qualification_issues),
        "production_factor_audit": {item.name: item.disposition for item in report.audit},
        "candidates": [
            {"name": factor.name, "family": factor.family, "lookback_sessions": factor.sessions}
            for factor in STUDY_FACTORS
        ],
        "batches": [list(batch) for batch in report.batches],
        "dates": [day.isoformat() for day in report.dates],
        "validation_dates": [day.isoformat() for day in report.validation_dates],
        "method": {
            "screen": "shared_by_identical_event_target",
            "heat_group": "B",
            "market_and_industry_context": "eligible_before_heat",
            "security_ranks_and_residuals": "retained_after_heat",
            "reference": "same_day_change_average_rank",
            "rolling_fitting_sessions": FITTING_SESSIONS,
            "embargo_sessions": EMBARGO_SESSIONS,
            "contribution": "training_hit_ic_direction_times_tanh_of_training_z_score",
            "missing": "no_vote_same_eligible_population",
            "comparison_sign": "alternative_minus_reference",
            "redundancy": "absolute_mean_daily_pearson_in_family_or_time_pearson_for_market",
            "redundancy_threshold": REDUNDANCY_THRESHOLD,
            "preference": "directional_agreement_then_shorter_lookback",
        },
        "correlations": [
            {"left": pair.left, "right": pair.right, "days": pair.days, "correlation": pair.correlation}
            for pair in report.correlations
        ],
        "screens": [
            {
                "profiles": list(profiles),
                "strategy": screen.target.strategy.value,
                "target": screen.target.identity,
                "factors": [_factor(item) for item in screen.factors],
                "combined_vs_reference": _comparison(screen.combined),
                "remove_family_from_combined": {
                    family: _comparison(result) for family, result in screen.family_removals
                },
                "research_subset": [
                    item.name for item in screen.factors if item.decision in ("retain_for_research", "interaction_only")
                ],
            }
            for profiles, screen in report.screens
        ],
    }


__all__ = ["ProjectFactorStudy"]
