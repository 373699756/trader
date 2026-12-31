"""Settle already ranked daily and sequence studies against one shared outcome read."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import date

from trader.recommendation.domain.outcomes.prediction_target import PredictionTarget
from trader.recommendation.domain.scoring.profile_identity import ScoringProfileId
from trader.training.domain.evaluation.return_metrics import (
    MeasureReturnRankings,
    ReturnMetrics,
    ReturnOutcomes,
    ReturnReport,
    ValidateReturnOutcomes,
)
from trader.training.domain.evaluation.return_study import ReturnRanking
from trader.training.domain.evaluation.study_selection import SelectStudySeats
from trader.training.domain.probability_calibration import ProbabilityCalibration
from trader.training.infra.research.return_run import ReturnDayResult, ReturnStudy
from trader.training.infra.research.sequence_run import SequenceStudy
from trader.training.infra.research.study_algorithms import Check
from trader.training.infra.research.study_calibration import StudyCalibration


@dataclass(frozen=True, slots=True)
class _Trial:
    model: str
    factors: tuple[str, ...]
    scope: str
    hit_rows: int
    return_rows: int
    calibration: StudyCalibration | ProbabilityCalibration
    days: tuple[ReturnDayResult, ...]
    grouping_issue: str | None


def _trials(study: ReturnStudy | SequenceStudy) -> Iterator[_Trial]:
    if isinstance(study, ReturnStudy):
        for trial in study.trials:
            yield _Trial(
                trial.model, trial.factors, trial.scope, trial.hit_rows, trial.return_rows, trial.calibration,
                trial.days, trial.grouping_issue,
            )
        return
    for extra in (False, True) if study.extra_factors else (False,):
        factors = study.settings.factors + (study.extra_factors if extra else ())
        for model in ("static", "lstm"):
            days = []
            for day in study.days:
                ranks = day.rankings
                if model == "static":
                    candidate = ranks.local_static if extra else ranks.static
                else:
                    candidate = ranks.local_lstm if extra else ranks.lstm
                if candidate is None or candidate.trade_date != day.trade_date:
                    raise ValueError("sequence_return_unpaired")
                days.append(ReturnDayResult(candidate, ranks.matched_original, ranks.matched_local, None))
            yield _Trial(
                model, factors, "market", study.hit_rows, study.return_rows, study.calibration, tuple(days), None,
            )


def _verify_ranking(ranking: ReturnRanking, day: date, pool: set[str]) -> None:
    if (
        ranking.trade_date != day or set(ranking.seats.ordered) != pool
        or ranking.seats != SelectStudySeats(tuple((item.code, item.board) for item in ranking.signals))
    ):
        raise ValueError("return_ranking_mismatch")


def _verify_trials(
    study: ReturnStudy | SequenceStudy, trials: tuple[_Trial, ...], check: Check,
) -> tuple[tuple[str, ...], ...]:
    dates = study.split.evaluation
    coverage = study.coverage if isinstance(study, ReturnStudy) else study.days
    if tuple(item.trade_date for item in coverage) != dates:
        raise ValueError("return_coverage_dates_mismatch")
    if (
        not dates or tuple(sorted(set(dates))) != dates or not trials
        or any(len(trial.days) != len(dates) for trial in trials)
        or len({(trial.model, trial.factors, trial.scope) for trial in trials}) != len(trials)
    ):
        raise ValueError("return_trial_mismatch")
    for index, day in enumerate(dates):
        check()
        # Grouped and pooled D25 trials must have identical coverage, even when market coverage is wider.
        grouped: set[str] | None = None
        market = None if isinstance(study, ReturnStudy) else {row.code for row in study.days[index].predictions}
        for trial in trials:
            item = trial.days[index]
            if trial.scope == "market":
                if market is None:
                    market = set(item.candidate.seats.ordered)
                pool = market
            else:
                if grouped is None:
                    grouped = set(item.candidate.seats.ordered)
                pool = grouped
            _verify_ranking(item.candidate, day, pool)
            for reference in (item.matched_original, item.matched_local, item.matched_local_proxy):
                if reference is not None:
                    _verify_ranking(reference, day, pool)
        if market is None or grouped is not None and not grouped <= market:
            raise ValueError("return_trial_pool_mismatch")
        if not market <= set(coverage[index].roster):
            raise ValueError("return_trial_pool_mismatch")
    return tuple(item.roster for item in coverage)


def _report(
    profile: ScoringProfileId, target: PredictionTarget, trial: _Trial, settled: ReturnOutcomes, check: Check,
) -> ReturnReport:
    def matched(rankings: tuple[ReturnRanking | None, ...]) -> ReturnMetrics | None:
        # A missing day suppresses the whole paired control. Never shrink the candidate dates.
        complete = tuple(ranking for ranking in rankings if ranking is not None)
        return MeasureReturnRankings(complete, settled, check) if len(complete) == len(rankings) else None

    calibration = trial.calibration
    constant = calibration.constant if isinstance(calibration, StudyCalibration) else calibration.constant_scores
    return ReturnReport(
        profile, target.strategy, trial.model, trial.factors, trial.scope, trial.hit_rows, trial.return_rows,
        calibration.rows, calibration.method, calibration.raw_slope, calibration.slope, constant, trial.grouping_issue,
        MeasureReturnRankings(tuple(day.candidate for day in trial.days), settled, check),
        sum(day.matched_original is not None for day in trial.days),
        matched(tuple(day.matched_original for day in trial.days)),
        matched(tuple(day.matched_local for day in trial.days)),
        matched(tuple(day.matched_local_proxy for day in trial.days)),
    )


def BuildReturnReport(
    study: ReturnStudy | SequenceStudy, *, outcomes: Callable[[PredictionTarget], ReturnOutcomes], check: Check,
) -> tuple[ReturnReport, ...]:
    """Read evaluation labels once, only after every model and matched ranking has finished."""
    check()
    profile: ScoringProfileId
    if isinstance(study, ReturnStudy):
        profile, target = study.candidate.profile, study.candidate.target
    else:
        profile, target = "v5", study.target
    trials = tuple(_trials(study))
    rosters = _verify_trials(study, trials, check)
    check()
    settled = outcomes(target)
    if tuple(day for day, _ in settled) != study.split.evaluation:
        raise ValueError("return_outcome_dates_mismatch")
    ValidateReturnOutcomes(target, settled)
    for roster, (_, rows) in zip(rosters, settled, strict=True):
        if len(rows) != len(roster) or {row.code for row in rows} != set(roster):
            raise ValueError("return_outcome_population_mismatch")
    return tuple(_report(profile, target, trial, settled, check) for trial in trials)
