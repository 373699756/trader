"""Pure learned-rank date plans, reuse qualification and sample admission."""

from dataclasses import dataclass, field
from datetime import date
from typing import Literal, cast

from trader.download.domain.current_industry import CurrentIndustrySnapshot
from trader.recommendation.domain.publication.models import Strategy
from trader.training.domain.training_date_coverage import TrainingDatePartition, TrainingDateRequirement
from trader.training.domain.training_input_identity import BuildTrainingInputHash
from trader.training.domain.v1.learned_rank import (
    BuildLearnedRankDateSplit,
    LearnedRankDateSplit,
    V1TrainingSettings,
)


@dataclass(frozen=True)
class LearnedRankSampleCounts:
    source_rows: int
    samples: int
    missing_prices: int
    missing_industry: int
    short_window: int
    missing_d25: int
    suspended_sessions: int = 0
    estimated_sessions: int = 0


@dataclass(frozen=True)
class LearnedRankPartitionCoverage:
    strategy: Strategy
    partition: Literal["fitting", "calibration", "validation"]
    expected_dates: int
    effective_dates: int
    rows: int
    missing_dates: tuple[date, ...] = ()


@dataclass(frozen=True)
class LearnedRankTrainingSource:
    snapshot_hash: str
    source_identity_hash: str
    calendar_hash: str
    source_cutoff: date
    calendar: tuple[date, ...]
    identity_hash: str
    industry_snapshot: CurrentIndustrySnapshot = field(kw_only=True)
    strategies: tuple[Strategy, ...] = field(default=(Strategy.D25,), kw_only=True)

    @property
    def training_input_hash(self) -> str:
        return BuildTrainingInputHash(self.snapshot_hash, self.industry_snapshot.content_hash)


@dataclass(frozen=True)
class LearnedRankTrainingPlan:
    source: LearnedRankTrainingSource
    settings: V1TrainingSettings
    splits: tuple[LearnedRankDateSplit, ...]


def BuildLearnedRankTrainingPlan(
    source: LearnedRankTrainingSource, settings: V1TrainingSettings,
) -> LearnedRankTrainingPlan:
    return LearnedRankTrainingPlan(
        source, settings,
        _diagnostic_splits(source.calendar, source.source_cutoff, settings, source.strategies),
    )


def BuildLearnedRankReadDates(
    calendar: tuple[date, ...], source_cutoff: date, settings: V1TrainingSettings, *,
    strategies: tuple[Strategy, ...] = (Strategy.D25,),
) -> frozenset[date]:
    splits = _diagnostic_splits(calendar, source_cutoff, settings, strategies)
    first = min(calendar.index(day) for split in splits for day in split.sample_dates) - settings.history_sessions
    return frozenset(day for day in calendar[first:] if day <= source_cutoff)


def _diagnostic_splits(
    calendar: tuple[date, ...], source_cutoff: date, settings: V1TrainingSettings,
    strategies: tuple[Strategy, ...],
) -> tuple[LearnedRankDateSplit, ...]:
    if strategies != (Strategy.D25,):
        raise ValueError("learned_rank_training_strategies_invalid")
    diagnostic_calendar = tuple(day for day in calendar if day <= source_cutoff)
    return (BuildLearnedRankDateSplit(diagnostic_calendar, settings, maturity_sessions=5),)


def LearnedRankTrainingDateRequirements(plan: LearnedRankTrainingPlan) -> tuple[TrainingDateRequirement, ...]:
    return tuple(
        TrainingDateRequirement(strategy, cast(TrainingDatePartition, partition), plan.source.source_cutoff, split.label_cutoff, dates)
        for strategy, split in zip(plan.source.strategies, plan.splits, strict=True)
        for partition, dates in (
            ("fitting", split.fitting),
            ("calibration", split.calibration), ("validation", split.validation),
        )
    )


def LearnedRankCoverageFailures(
    coverage: tuple[LearnedRankPartitionCoverage, ...], plan: LearnedRankTrainingPlan,
) -> tuple[str, ...]:
    expected = tuple(
        (strategy, partition, len(dates))
        for strategy, split in zip(plan.source.strategies, plan.splits, strict=True)
        for partition, dates in (
            ("fitting", split.fitting),
            ("calibration", split.calibration), ("validation", split.validation),
        )
    )
    observed = tuple((item.strategy, item.partition) for item in coverage)
    expected_pairs = tuple((strategy, partition) for strategy, partition, _ in expected)
    if (
        any(not isinstance(item.strategy, Strategy) for item in coverage)
        or len(observed) != len(expected_pairs) or frozenset(observed) != frozenset(expected_pairs)
    ):
        return ("learned_rank_sample_coverage_contract_invalid",)
    failures = []
    for item in coverage:
        dates = next(
            count for strategy, partition, count in expected
            if strategy is item.strategy and partition == item.partition
        )
        if item.rows <= 0:
            failures.append(f"learned_rank_sample_partition_empty:{item.strategy.value}:{item.partition}")
        elif item.effective_dates != dates or item.expected_dates != dates:
            failures.append(f"learned_rank_sample_dates_insufficient:{item.strategy.value}:{item.partition}")
        elif item.partition == "fitting" and item.rows < plan.settings.minimum_training_rows:
            failures.append(f"learned_rank_training_rows_insufficient:{item.strategy.value}:{item.partition}")
    return tuple(failures)


def EstimateLearnedRankFittingBytes(coverage: tuple[LearnedRankPartitionCoverage, ...]) -> int:
    return sum(item.rows for item in coverage) * 512 + 256 * 1024**2


__all__ = [
    "LearnedRankSampleCounts",
    "LearnedRankPartitionCoverage",
    "LearnedRankTrainingSource",
    "LearnedRankTrainingPlan",
    "BuildLearnedRankTrainingPlan",
    "BuildLearnedRankReadDates",
    "LearnedRankCoverageFailures",
    "LearnedRankTrainingDateRequirements",
    "EstimateLearnedRankFittingBytes",
]
