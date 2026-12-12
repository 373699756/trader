"""Run one preregistered factor screen on a single stream of development dates."""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import date

from trader.recommendation.domain.outcomes.prediction_target import PredictionTargets
from trader.recommendation.domain.publication.models import Strategy
from trader.recommendation.domain.scoring.profile_identity import SCORING_PROFILE_IDS, ScoringProfileId
from trader.training.domain.evaluation.history_qualification import (
    AggregateHistoryQualification,
    HistoryDayQualification,
)
from trader.training.domain.evaluation.study_factor_screen import (
    EMBARGO_SESSIONS,
    FITTING_SESSIONS,
    FactorCorrelation,
    RollingFactorScreen,
    TargetFactorScreen,
)
from trader.training.domain.evaluation.study_factors import (
    STUDY_FACTOR_NAMES,
    STUDY_FACTORS,
    AuditProductionFactors,
    ProductionFactorAudit,
)
from trader.training.domain.evaluation.study_inputs import StudyDay

_FIRST_BATCH = ("return_5d", "close_location", "volume_to_5d_average", "upper_shadow_ratio")


@dataclass(frozen=True, slots=True)
class FactorStudyReport:
    complete: bool
    audit: tuple[ProductionFactorAudit, ...]
    batches: tuple[tuple[str, ...], ...]
    dates: tuple[date, ...]
    validation_dates: tuple[date, ...]
    correlations: tuple[FactorCorrelation, ...]
    screens: tuple[tuple[tuple[ScoringProfileId, ...], TargetFactorScreen], ...]
    qualification_issues: tuple[str, ...]


def ExecuteFactorStudy(
    days: Iterable[StudyDay],
    targets: PredictionTargets,
    *,
    names: tuple[str, ...],
    check: Callable[[], None],
) -> FactorStudyReport:
    """Only development sessions from the upstream calendar split are admissible."""
    selected = names or _FIRST_BATCH
    if len(set(selected)) != len(selected) or not set(selected).issubset(STUDY_FACTOR_NAMES):
        raise ValueError("study_factor_names_invalid")
    audit = AuditProductionFactors()
    factors = tuple(STUDY_FACTORS[STUDY_FACTOR_NAMES.index(name)] for name in selected)
    # A screen has no fitted profile model. Identical event targets share statistics,
    # while thresholds and profile associations remain explicit in the report.
    requested = tuple(
        (profile, targets.for_profile(profile, strategy))
        for profile in SCORING_PROFILE_IDS for strategy in (Strategy.TOMORROW, Strategy.D25)
    )
    screen = RollingFactorScreen(factors, tuple(dict.fromkeys(target for _, target in requested)))
    observations: list[HistoryDayQualification] = []
    check()
    for day in days:
        check()
        if len(observations) >= 366 or observations and day.trade_date <= observations[-1].trade_date:
            raise ValueError("study_factor_dates_invalid")
        screen.observe(day.rows, check)
        observations.append(day.qualification)
    check()
    correlations, results = screen.result()
    dates = tuple(observation.trade_date for observation in observations)
    validation = dates[FITTING_SESSIONS + EMBARGO_SESSIONS:]
    complete = bool(validation) and all(
        row.decision != "insufficient_evidence" for result in results for row in result.factors
    )
    return FactorStudyReport(
        complete,
        audit,
        tuple(selected[offset:offset + 4] for offset in range(0, len(selected), 4)),
        dates,
        validation,
        correlations,
        tuple((tuple(profile for profile, target in requested if target == item.target), item) for item in results),
        AggregateHistoryQualification(tuple(observations)).failure_reasons,
    )


__all__ = [
    "ExecuteFactorStudy",
    "FactorStudyReport",
]
