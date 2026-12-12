"""Comparable population, calibration and head-of-list diagnostics for one experiment."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import date
from math import isfinite

from trader.training.domain.evaluation.study_run import CalibrationReceipt, StudyRun
from trader.training.domain.evaluation.study_schedule import StudyCandidate, StudySplit
from trader.training.domain.evaluation.study_selection import (
    EvaluateStudyDay,
    ProbabilityDiagnostics,
    RankStudySignals,
    SelectionDay,
    StudyProbabilityMetrics,
)


@dataclass(frozen=True, slots=True)
class SegmentMetrics:
    dimension: str
    segment: str
    expected: int
    covered: int
    calibration: ProbabilityDiagnostics


@dataclass(frozen=True, slots=True)
class CandidateMetrics:
    days: tuple[SelectionDay, ...]
    receipts: tuple[CalibrationReceipt, ...]
    segments: tuple[SegmentMetrics, ...]
    issues: tuple[str, ...]
    probability_ties: int
    raw_score_ties: int
    paired_probability_rows: int = 0
    paired_brier_delta: float | None = None


def MeasureCandidate(
    candidate: StudyCandidate, run: StudyRun, control_candidate: StudyCandidate, control: StudyRun | None,
    splits: tuple[StudySplit, ...], calendar: tuple[date, ...], costs: tuple[float, ...],
) -> CandidateMetrics:
    dates = tuple(day for split in splits for day in split.evaluation)
    if (
        not dates or any(not split.evaluation for split in splits)
        or dates != tuple(sorted(set(dates))) or calendar != tuple(sorted(set(calendar)))
        or not set(dates) <= set(calendar)
        or tuple(item.trade_date for item in run.forecasts) != dates or len(run.receipts) != len(splits)
        or any(item.training_rows <= 0 or not 0 <= item.training_prevalence <= 1 for item in run.receipts)
        or control is not None and (
            tuple(item.trade_date for item in control.forecasts) != dates or control_candidate.target != candidate.target
        )
    ):
        raise ValueError("study_window_evidence_mismatch")
    expected: defaultdict[tuple[str, str], int] = defaultdict(int)
    covered: defaultdict[tuple[str, str], int] = defaultdict(int)
    labels: defaultdict[tuple[str, str], list[tuple[float, float, float]]] = defaultdict(list)
    previous: frozenset[str] | None = None
    previous_index = -2
    days = []
    ties = raw_ties = 0
    paired_rows = 0
    squared_error_delta = 0.0
    index_by_day = {day: i for i, day in enumerate(calendar)}
    # Preserve the fold boundary through all marginal breakdowns. A later fold
    # may train on earlier evaluation outcomes and cannot supply their null model.
    priors = tuple(
        receipt.training_prevalence
        for split, receipt in zip(splits, run.receipts, strict=True) for _ in split.evaluation
    )
    for position, (day, prevalence) in enumerate(zip(run.forecasts, priors, strict=True)):
        index = index_by_day[day.trade_date]
        ranking = RankStudySignals(candidate, day.signals)
        days.append(EvaluateStudyDay(
            candidate, day, ranking, previous if index == previous_index + 1 else None, costs,
            control.forecasts[position] if control is not None else None, control_candidate,
        ))
        previous = frozenset(ranking.selected)
        previous_index = index
        valid = set(ranking.ordered)
        scores = {item.code: item.probability for item in day.signals if item.code in valid}
        ties += len(scores) - len(set(scores.values()))
        raw_ties += len(scores) - len({item.raw for item in day.signals if item.code in valid})
        outcomes = {item.code: item.hit for item in day.outcomes}
        if control is not None:
            for reference in control.forecasts[position].signals:
                hit = outcomes[reference.code]
                if (hit is not None and reference.code in scores and isfinite(reference.probability)
                        and 0 <= reference.probability <= 1):
                    paired_rows += 1
                    squared_error_delta += (scores[reference.code] - hit) ** 2 - (reference.probability - hit) ** 2
        for code, board, industry in day.model_population:
            keys = (
                ("population", "all"), ("board", board.value), ("industry", industry or "unknown"),
                ("regime", str(day.regime)), ("year", str(day.trade_date.year)),
            )
            hit = outcomes[code]
            observation = (scores[code], float(hit), prevalence) if code in scores and hit is not None else None
            for key in keys:
                expected[key] += 1
                if code in scores:
                    covered[key] += 1
                    if observation is not None:
                        labels[key].append(observation)
    segments = tuple(SegmentMetrics(
        key[0], key[1], expected[key], covered[key], StudyProbabilityMetrics(tuple(labels[key])),
    ) for key in sorted(expected))
    issues = []
    if not segments or any(item.covered < 0.95 * item.expected for item in segments if item.dimension in {"population", "board"}):
        issues.append("population_or_board_coverage_below_95pct")
    if any(not item.covered for item in segments if item.dimension == "industry"):
        issues.append("industry_uncovered")
    if any(receipt.constant or receipt.raw_slope is not None and receipt.raw_slope <= 0 for receipt in run.receipts):
        issues.append("unstable_calibration")
    if any(day.selected.pending for day in days):
        issues.append("selected_outcomes_pending")
    overall = next((item.calibration for item in segments if item.dimension == "population"), None)
    if overall is None or overall.brier is None or overall.prevalence_brier is None or overall.brier >= overall.prevalence_brier:
        issues.append("brier_improvement_not_proven")
    if overall is not None and overall.unique_probabilities < 2:
        issues.append("constant_probabilities")
    return CandidateMetrics(
        tuple(days), run.receipts, segments, tuple(issues), ties, raw_ties,
        paired_rows, squared_error_delta / paired_rows if paired_rows else None,
    )
