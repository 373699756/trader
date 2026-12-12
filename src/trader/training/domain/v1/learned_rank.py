"""Immutable V1 Logistic contracts and date-isolated engineering evaluation."""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date

from trader.recommendation.domain.market.history_alignment import HISTORY_ALIGNMENT_CONTRACT
from trader.recommendation.domain.market.v1.features import (
    LEARNED_RANK_FEATURE_IDS,
    LEARNED_RANK_HISTORY_SESSIONS,
)
from trader.training.domain.training_input_identity import TRAINING_INDUSTRY_POLICY


@dataclass(frozen=True)
class V1TrainingSettings:
    fit_dates: int
    calibration_gap_dates: int
    calibration_dates: int
    validation_dates: int
    embargo_dates: int
    minimum_training_rows: int
    l2_penalty: float

    @property
    def history_sessions(self) -> int:
        return LEARNED_RANK_HISTORY_SESSIONS

    @property
    def momentum_horizons(self) -> tuple[int, ...]:
        return (20, 40, 60, 120, 250)

    def __post_init__(self) -> None:
        positive = (
            self.fit_dates,
            self.calibration_gap_dates,
            self.calibration_dates,
            self.validation_dates,
            self.minimum_training_rows,
        )
        if (
            any(type(value) is not int or value < 1 for value in positive)
            or type(self.embargo_dates) is not int
            or self.embargo_dates < 5
            or self.calibration_gap_dates < self.embargo_dates
            or not math.isfinite(self.l2_penalty)
            or self.l2_penalty <= 0.0
        ):
            raise ValueError("learned-rank training settings are invalid")


@dataclass(frozen=True)
class LearnedRankDateSplit:
    fitting: tuple[date, ...]
    calibration: tuple[date, ...]
    validation: tuple[date, ...]
    label_cutoff: date
    feature_cutoff: date
    maturity_sessions: int
    embargo_sessions: int

    def __post_init__(self) -> None:
        partitions = (self.fitting, self.calibration, self.validation)
        dates = tuple(day for partition in partitions for day in partition)
        if (
            any(not partition for partition in partitions)
            or dates != tuple(sorted(set(dates)))
            or self.maturity_sessions != 5
            or self.embargo_sessions < max(5, self.maturity_sessions)
            or self.label_cutoff != self.validation[-1]
            or self.feature_cutoff >= self.label_cutoff
        ):
            raise ValueError("learned-rank split must contain three ordered isolated date partitions")

    @property
    def sample_dates(self) -> tuple[date, ...]:
        return (*self.fitting, *self.calibration, *self.validation)


def BuildLearnedRankDateSplit(
    calendar: Sequence[date], settings: V1TrainingSettings, *, maturity_sessions: int
) -> LearnedRankDateSplit:
    """Fit recent mature labels without granting an untouched research identity."""

    dates = tuple(calendar)
    if maturity_sessions != 5 or dates != tuple(sorted(set(dates))):
        raise ValueError("learned-rank training calendar is invalid")
    embargo = max(settings.embargo_dates, maturity_sessions)
    end = len(dates) - maturity_sessions
    if end <= 0:
        raise ValueError("learned_rank_calendar_insufficient")
    partitions: list[tuple[date, ...]] = []
    for size in (
        settings.validation_dates,
        settings.calibration_dates,
        settings.fit_dates,
    ):
        start = end - size
        if start < settings.history_sessions:
            raise ValueError("learned_rank_calendar_insufficient")
        partitions.append(dates[start:end])
        end = start - (settings.calibration_gap_dates if len(partitions) == 2 else embargo)
    validation, calibration, fitting = partitions
    return LearnedRankDateSplit(
        fitting,
        calibration,
        validation,
        validation[-1],
        dates[dates.index(validation[-1]) - 1],
        maturity_sessions,
        embargo,
    )


LEARNED_RANK_INDUSTRY_CLASSIFICATION = "中国上市公司协会上市公司行业分类标准"
LEARNED_RANK_INDUSTRY_PREFIX = "capco:"


def IsLearnedRankIndustryIdentity(industry: str) -> bool:
    return (
        industry.startswith(LEARNED_RANK_INDUSTRY_PREFIX)
        and bool(industry[len(LEARNED_RANK_INDUSTRY_PREFIX):].strip())
    )


LEARNED_RANK_CONTRACT = (
    "learned_rank_completed_daily",
    LEARNED_RANK_FEATURE_IDS,
    HISTORY_ALIGNMENT_CONTRACT,
    "previous_251_market_sessions_qfq_close_nonnegative_amount",
    "d25_mean_t2_t3_t4_t5_hit_l2_logistic",
    ("industry_classification", LEARNED_RANK_INDUSTRY_CLASSIFICATION),
    ("industry_id_prefix", LEARNED_RANK_INDUSTRY_PREFIX),
    ("industry_grouping_policy", TRAINING_INDUSTRY_POLICY),
)
