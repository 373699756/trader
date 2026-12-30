"""Aggregate experiment evidence only. No per-security samples, scores, weights or file paths."""

from __future__ import annotations

from datetime import date
from statistics import fmean

from trader.infra.serialization.canonical_codec import EncodeCanonicalValue
from trader.training.application.daily_study import DailyStudyReport, StudyExecution
from trader.training.domain.evaluation.frozen_baseline import BASELINE_SEATS
from trader.training.domain.evaluation.research_identity import CanonicalResearchHash
from trader.training.domain.evaluation.study_inference import MINIMUM_REGIME_DAYS
from trader.training.domain.evaluation.study_metrics import CandidateMetrics, SegmentMetrics
from trader.training.domain.evaluation.study_run import StudyIndustryFit
from trader.training.domain.evaluation.study_schedule import INTERACTION_PAIRS
from trader.training.domain.evaluation.study_selection import (
    CompanyExclusions,
    HeatDay,
    SelectionDay,
    StudyCount,
    SumCounts,
)
from trader.training.entrypoints.baseline_projection import ProjectBaselineTraining, ProjectBaselineValidation
from trader.training.entrypoints.factor_study_projection import ProjectFactorStudy
from trader.training.entrypoints.history_qualification_projection import ProjectHistoryQualification
from trader.training.entrypoints.study_inference_projection import ProjectCoefficientStability, ProjectStudyInference


def _counts(count: StudyCount) -> dict[str, object]:
    return {
        "rows": count.count, "hits": count.hits, "pending": count.pending,
        "mature_hit_rate": count.hits / count.mature if count.mature else None,
    }


def _company_exclusions(days: tuple[CompanyExclusions | None, ...]) -> dict[str, object] | None:
    observed = tuple(day for day in days if day is not None)
    if not observed:
        return None
    reasons = sorted({reason for day in observed for reason, _ in day.by_reason})
    return {
        **_counts(SumCounts(tuple(day.total for day in observed))),
        "evidence_days": len(observed),
        "by_reason": {
            reason.value: _counts(SumCounts(tuple(
                count for day in observed for risk, count in day.by_reason if risk is reason
            )))
            for reason in reasons
        },
    }


def _heat(days: tuple[HeatDay, ...]) -> dict[str, object] | None:
    if not days:
        return None
    return {
        "pre_heat_company_exclusions": _company_exclusions(tuple(day.company_exclusions for day in days)),
        "before": _counts(SumCounts(tuple(day.before for day in days))),
        "rejected": _counts(SumCounts(tuple(day.rejected for day in days))),
        "retained": _counts(SumCounts(tuple(day.retained for day in days))),
        "missing_change": sum(day.missing_change for day in days),
        "missing_structure": sum(day.missing_structure for day in days),
        "daily": [{
            "trade_date": day.trade_date.isoformat(), "before": _counts(day.before),
            "pre_heat_company_exclusions": _company_exclusions((day.company_exclusions,)),
            "rejected": _counts(day.rejected), "retained": _counts(day.retained),
            "missing_change": day.missing_change, "missing_structure": day.missing_structure,
        } for day in days],
    }


def _segment(row: SegmentMetrics) -> dict[str, object]:
    scores = row.calibration
    return {
        "dimension": row.dimension, "segment": row.segment, "expected": row.expected, "covered": row.covered,
        "coverage": row.covered / row.expected if row.expected else None,
        "mature": scores.count, "brier": scores.brier, "log_loss": scores.log_loss,
        "ece": scores.ece, "fitting_prevalence_brier": scores.prevalence_brier,
        "probability_at_least_half": scores.high_count, "high_hit_rate": scores.high_hit_rate,
        "unique_probabilities": scores.unique_probabilities,
    }


def _seat_comparison(days: tuple[SelectionDay, ...]) -> dict[str, object]:
    entrants = tuple(day.entrants for day in days if day.entrants is not None)
    replaced = tuple(day.replaced for day in days if day.replaced is not None)
    common = tuple(day for day in days if day.common_hits is not None and day.common_control_hits is not None)
    common_rows = tuple(day.common_rows for day in days if day.common_rows is not None)
    return {
        "entrants": _counts(SumCounts(entrants)) if entrants else None,
        "replaced": _counts(SumCounts(replaced)) if replaced else None,
        "net_seat_hits": sum(item.hits for item in entrants) - sum(item.hits for item in replaced)
        if entrants and replaced and not any(item.pending for item in (*entrants, *replaced)) else None,
        "common_population": {
            "rows": sum(common_rows),
            "mature_days": len(common),
            "hits": sum(day.common_hits for day in common if day.common_hits is not None) if common else None,
            "control_hits": sum(day.common_control_hits for day in common if day.common_control_hits is not None)
            if common else None,
        } if common_rows else None,
    }


def _industry_fits(fits: tuple[StudyIndustryFit, ...]) -> list[dict[str, object]]:
    return [{
        "industry": fit.industry, "rows": fit.rows, "positive_rows": fit.positive_rows,
        "dates": fit.dates, "fitted": fit.fitted, "reason": fit.reason,
    } for fit in fits]


def ProjectStudyMetrics(metrics: CandidateMetrics) -> dict[str, object]:
    """Project the same coverage, selection and calibration evidence for each offline study."""
    days = metrics.days
    mature = tuple(day for day in days if not day.selected.pending)
    limited = tuple(day.action_limited for day in days if day.action_limited is not None)
    return {
        "issues": list(metrics.issues),
        "paired_probability_rows": metrics.paired_probability_rows,
        "paired_brier_candidate_minus_control": metrics.paired_brier_delta,
        "probability_ties": metrics.probability_ties, "raw_score_ties": metrics.raw_score_ties,
        "coverage_and_calibration": [_segment(item) for item in metrics.segments],
        "folds": [{
            "method": item.method, "raw_slope": item.raw_slope, "slope": item.slope, "constant": item.constant,
            "calibration_rows": item.rows, "training_rows": item.training_rows, "early_rows": item.early_rows,
            "training_prevalence": item.training_prevalence,
            "training_dates": item.training_dates,
            "fitted_industries": sum(fit.fitted for fit in item.industry_fits),
            "industry_fits": _industry_fits(item.industry_fits),
            "rolling_local_weights": list(item.rolling_local_weights) if item.rolling_local_weights else None,
            "timings": {
                "history_seconds": item.timings.history_seconds, "features_seconds": item.timings.feature_seconds,
                "model_fit_and_prediction_seconds": item.timings.scoring_seconds,
                "calibration_seconds": item.timings.calibration_seconds, "process_cpu_seconds": item.timings.cpu_seconds,
            } if item.timings else None,
        } for item in metrics.receipts],
        "coefficient_stability": ProjectCoefficientStability(metrics.receipts),
        "mature_days": len(mature),
        "fixed_six_hit_rate": fmean(day.selected.hits / BASELINE_SEATS for day in mature) if mature else None,
        "mean_hits": fmean(day.selected.hits for day in mature) if mature else None,
        "days_with_hits": [sum(day.selected.hits == n for day in mature) for n in range(BASELINE_SEATS + 1)],
        "selected": _counts(SumCounts(tuple(day.selected for day in days))),
        **_seat_comparison(days),
        "weak_structure_action_only_no_refill": _counts(SumCounts(limited)) if limited else None,
        "missing_features": _counts(SumCounts(tuple(day.missing_features for day in days))),
        "pre_heat_company_exclusions": _company_exclusions(tuple(day.company_exclusions for day in days)),
        "additional_company_vetoes": _counts(SumCounts(tuple(day.company_vetoes for day in days))),
        "model_unavailable": _counts(SumCounts(tuple(day.model_unavailable for day in days))),
        "board_limited": _counts(SumCounts(tuple(day.board_limited for day in days))),
        "lower_rank": _counts(SumCounts(tuple(day.lower_rank for day in days))),
        "daily": [{
            "trade_date": day.trade_date.isoformat(), "regime": day.regime,
            "coverage_groups": [{
                "group": group.group, "population": _counts(group.population), "scored": group.scored,
                "selected": _counts(group.selected), "priced": group.priced, "losses": group.losses,
                "entrants": group.entrants, "replaced": group.replaced,
            } for group in day.coverage_groups],
            **_seat_comparison((day,)),
            "pre_heat_company_exclusions": _company_exclusions((day.company_exclusions,)),
            "additional_company_vetoes": _counts(day.company_vetoes),
            "selected": day.selected.count, "hits": day.selected.hits, "pending": day.selected.pending,
            "precision_at_6": day.selected.hits / BASELINE_SEATS if not day.selected.pending else None,
            "first_hit": day.first_hit, "top_three_hits": day.top_three_hits, "severe_losses": day.severe_losses,
            "priced": day.priced, "mean_return_pct": day.mean_return_pct, "benchmark_pct": day.benchmark_pct,
            "net_excess_pct": list(day.net_excess_pct) or None,
            "rank_ic": day.rank_ic, "ndcg_at_6": day.ndcg, "recall_at_20": day.recall20,
            "recall_at_50": day.recall50, "turnover": day.turnover, "mean_seat_probability": day.seat_probability,
        } for day in days],
    }


def _period(days: tuple[date, ...]) -> dict[str, object]:
    return {"start": days[0].isoformat(), "end": days[-1].isoformat(), "sessions": len(days)}


def _history_comparison(item: StudyExecution) -> dict[str, object] | None:
    days = [row.completed_history for row in item.input_coverage if row.completed_history is not None]
    # A partial period would lose complete feature rows from the parent denominator.
    if not days or len(days) != len(item.input_coverage):
        return None
    return {
        "required_prior": days[0].required_prior,
        "compared_days": len(days),
        "common_rows": sum(day.common_rows for day in days),
        "removed_short_listing": sum(day.removed_short_listing for day in days),
        "removed_gaps": sum(day.removed_gaps for day in days),
        "removed_hits": sum(day.removed_hits for day in days),
        "removed_pending": sum(day.removed_pending for day in days),
        "residual_changed": sum(day.residual_changed for day in days),
        "market_changed": sum(day.market_changed for day in days if day.market_changed is not None)
        if days[0].market_changed is not None else None,
        "daily": [{
            "date": day.trade_date.isoformat(), "membership_hash": day.membership_hash,
            "common_rows": day.common_rows, "removed_short_listing": day.removed_short_listing,
            "removed_gaps": day.removed_gaps, "removed_hits": day.removed_hits, "removed_pending": day.removed_pending,
            "residual_changed": day.residual_changed, "max_residual_delta": day.max_residual_delta,
            "market_changed": day.market_changed, "max_market_delta": day.max_market_delta,
        } for day in days],
    }


def _execution(item: StudyExecution) -> dict[str, object]:
    c = item.candidate
    return {
        "candidate": c.identifier, "change": c.change, "trial_key": c.trial_key, "profile": c.profile,
        "strategy": c.target.strategy.value, "target": c.target.identity, "algorithm": c.algorithm,
        "window": c.window, "calibration": c.calibration, "heat_group": c.group, "local_rule": c.local_rule,
        "feature_width": c.width, "additional_factors": list(c.factors),
        "study_output": {"v1": "binary_hit", "v2": "binary_hit", "v3": "rank", "v5": "input_audit"}[c.profile],
        "interactions": [list(pair) for pair in INTERACTION_PAIRS] if c.algorithm == "logistic_interactions" else [],
        "input_audit": {
            "days": len(item.input_coverage),
            "retained": sum(row.retained for row in item.input_coverage),
            "complete_features": sum(row.complete for row in item.input_coverage),
            "missing_industry": sum(row.missing_industry for row in item.input_coverage),
            "missing_target": sum(row.missing_target for row in item.input_coverage),
            "resumed": sum(row.resumed for row in item.input_coverage),
            "resumed_after_inferred": sum(row.resumed_after_inferred for row in item.input_coverage),
            "valuation_restored": sum(row.valuation_restored for row in item.input_coverage),
            "short_listing": sum(row.short_listing for row in item.input_coverage),
            "completed_history": _history_comparison(item),
            "local_scores": sum(row.local_scores for row in item.input_coverage if row.local_scores is not None)
            if c.profile == "v1" else None,
        } if item.input_coverage else None,
        "splits": [{
            "fitting": _period(split.fitting), "early": _period(split.early),
            "calibration": _period(split.calibration), "evaluation": _period(split.evaluation),
        } for split in item.splits],
        "workspace_estimate_bytes": item.required_bytes, "unavailable": item.unavailable,
        "industry_failure": {
            "fold": item.industry_failure.fold, "industry_fits": _industry_fits(item.industry_failure.industry_fits),
        } if item.industry_failure else None,
        "elapsed_seconds": item.elapsed_seconds, "heat": _heat(item.heat),
        "metrics": ProjectStudyMetrics(item.metrics) if item.metrics else None,
        "inference": ProjectStudyInference(item.inference) if item.inference else None,
        "development_passed": item.passed,
    }


def _observed_input_hash(report: DailyStudyReport) -> str:
    # The published digest uses the same fixed coverage key as the qualification report.
    observations = []
    for day in report.qualification.days:
        observation = EncodeCanonicalValue(day)
        if not isinstance(observation, dict) or not isinstance(coverage := observation["coverage"], dict):
            raise TypeError("study_coverage_encoding_invalid")
        coverage["archive_only"] = coverage.pop("history_only")
        observations.append(observation)
    return CanonicalResearchHash((report.source_hash, observations, report.industry_receipt, report.development_regimes))


def ProjectDailyStudy(report: DailyStudyReport) -> dict[str, object]:
    training = report.training
    industry = report.industry_receipt
    regimes = report.development_regimes
    return {
        "status": "daily_study_completed" if report.complete else "historical_data_insufficient",
        "study": report.kind, "scope": "published_daily_close_proxy", "fit_requested": report.fit_requested,
        "registration_hash": report.registration_hash, "implementation_hash": report.implementation_hash,
        "confirmation_registration_hash": report.confirmation_hash,
        "development_regimes": {
            "declining": regimes.declining, "neutral": regimes.neutral, "rising": regimes.rising,
            "minimum_days_each": MINIMUM_REGIME_DAYS, "sufficient": regimes.sufficient,
            "signal_only_no_labels": regimes.signal_only_no_labels,
        } if regimes else None,
        "observed_input_hash": _observed_input_hash(report),
        "history_snapshot_hash": report.source_hash, "plan_hash": report.plan_hash,
        "d25_industry_grouping": {
            "scope": "按当前行业分组回测", "point_in_time": False,
            "publication_hash": industry.publication_hash, "content_hash": industry.content_hash,
            "observed_at": industry.observed_at.isoformat() if industry.observed_at else None,
            "members": industry.members, "missing": industry.missing, "issue": industry.issue,
        } if industry else None,
        "dates": [day.isoformat() for day in report.dates], "costs_bps": [20, 50, 100],
        "memory_capacity_bytes": report.capacity_bytes, "scan_estimate_bytes": report.scan_bytes,
        "gaps": list(report.gaps), "qualification": ProjectHistoryQualification(
            report.qualification, labels_observed=regimes is None or not regimes.signal_only_no_labels,
        ),
        "training": ProjectBaselineTraining(training),
        "observed_models": [{
            "profile": model.profile, "strategy": model.strategy.value, "target": model.target.identity,
            "reused": model.reused, "model_identity": model.model_identity,
            "daily_close_validation": ProjectBaselineValidation(model),
        } for model in training.models] if training else None,
        "factors": ProjectFactorStudy(report.factors) if report.factors else None,
        "results": [_execution(item) for item in report.results],
        "v1_local_score_scope": "daily_price_volume_proxy",
        "terminal_holdout_opened": False, "terminal_eligible": False, "production_authority": False,
        "return_validation_passed": False, "performance_validated": False,
    }
