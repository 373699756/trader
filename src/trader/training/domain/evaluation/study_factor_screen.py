"""Rolling development-only factor screening with a five-session label embargo."""

from __future__ import annotations

import math
from collections import deque
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field, replace
from statistics import fmean

from trader.recommendation.domain.market.factors import AverageRankPercentiles
from trader.recommendation.domain.outcomes.prediction_target import PredictionTarget
from trader.training.domain.evaluation.baseline import MeanRankIc, PopulationSpearman
from trader.training.domain.evaluation.factor_diagnostics import InformationCoefficientRatio, PopulationPearson
from trader.training.domain.evaluation.study_factors import ComputeStudyFactors, StudyFactor
from trader.training.domain.evaluation.study_inputs import StudyHeatPasses, StudySecurity
from trader.training.domain.evaluation.study_selection import SelectStudySeats

FITTING_SESSIONS = 20
EMBARGO_SESSIONS = 5
REDUNDANCY_THRESHOLD = 0.95
_HISTORY = FITTING_SESSIONS + EMBARGO_SESSIONS
_Values = tuple[float | None, ...]
_Scores = tuple[float, ...]
_Rows = tuple[StudySecurity, ...]


@dataclass(frozen=True, slots=True)
class FactorBucket:
    observations: int
    mature: int
    hits: int
    priced: int
    mean_return_pct: float | None


@dataclass(frozen=True, slots=True)
class FactorComparison:
    paired_days: int
    pending_days: int
    reference_seats: int
    alternative_seats: int
    reference_hits: int
    alternative_hits: int
    priced_days: int
    mean_return_delta_pct: float | None

    @property
    def hits_delta_per_day(self) -> float | None:
        if self.paired_days:
            return (self.alternative_hits - self.reference_hits) / self.paired_days
        return None


@dataclass(frozen=True, slots=True)
class FactorResult:
    name: str
    family: str
    sessions: int
    observations: int
    available: int
    constant_days: int
    standardized: int
    outliers: int
    hit_rank_ic: float | None
    return_rank_ic: float | None
    hit_ic_days: int
    hit_ic_ratio: float | None
    directional_agreement: float | None
    buckets: tuple[FactorBucket, ...]
    addition: FactorComparison
    removal: FactorComparison
    decision: str
    preferred: str | None = None


@dataclass(frozen=True, slots=True)
class FactorCorrelation:
    left: str
    right: str
    days: int
    correlation: float | None


@dataclass(frozen=True, slots=True)
class TargetFactorScreen:
    target: PredictionTarget
    factors: tuple[FactorResult, ...]
    family_removals: tuple[tuple[str, FactorComparison], ...]
    combined: FactorComparison


@dataclass(frozen=True, slots=True)
class _Outcomes:
    hits: tuple[bool | None, ...]
    returns: _Values


@dataclass(frozen=True, slots=True)
class _Seats:
    count: int
    hits: int | None
    mean_return: float | None


@dataclass(frozen=True, slots=True)
class _Day:
    population: _Rows
    positions: tuple[int, ...]
    rows: _Rows
    baseline: _Scores
    context: _Values

    def columns(self, names: tuple[str, ...]) -> tuple[_Values, ...]:
        # Industry and market context include strong pre-heat candidates. Fitting,
        # normalization, comparison and all rankings use the identical post-B cohort.
        values = ComputeStudyFactors(self.population, names, positions=self.positions)
        return tuple(tuple(row[column] for row in values) for column in range(len(names)))

    def select(self, scores: _Scores, outcomes: _Outcomes) -> _Seats:
        order = sorted(range(len(self.rows)), key=lambda i: (-round(scores[i], 12), self.rows[i].code))
        ranked = SelectStudySeats(tuple((self.rows[i].code, self.rows[i].board) for i in order))
        selected = set(ranked.selected)
        indices = tuple(i for i in order if self.rows[i].code in selected)
        hits = tuple(outcomes.hits[i] for i in indices)
        returns = tuple(outcomes.returns[i] for i in indices)
        return _Seats(
            len(indices),
            hits.count(True) if hits and None not in hits else None,
            fmean(value for value in returns if value is not None) if returns and None not in returns else None,
        )


def _frame(rows: _Rows) -> _Day:
    population = tuple(row for row in rows if row.eligible)
    positions = tuple(i for i, row in enumerate(population) if StudyHeatPasses(row, "B"))
    selected = tuple(population[i] for i in positions)
    changes = tuple(change for row in selected if (change := row.change_pct) is not None)
    baseline = tuple(2 * rank - 1 for rank in AverageRankPercentiles(changes))
    context = tuple(
        (point.raw_close_price / point.raw_open - 1) * 100
        if (point := row.history[-1]) and point.raw_open and point.raw_close_price else None
        for row in selected
    )
    return _Day(population, positions, selected, baseline, context)


@dataclass(slots=True)
class _Comparison:
    paired: int = 0
    pending: int = 0
    base_count: int = 0
    other_count: int = 0
    base_hits: int = 0
    other_hits: int = 0
    priced: int = 0
    returns: float = 0.0

    def observe(self, base: _Seats, other: _Seats) -> None:
        if base.hits is None or other.hits is None:
            self.pending += 1
            return
        self.paired += 1
        self.base_count += base.count
        self.other_count += other.count
        self.base_hits += base.hits
        self.other_hits += other.hits
        if base.mean_return is not None and other.mean_return is not None:
            self.priced += 1
            self.returns += other.mean_return - base.mean_return

    def result(self) -> FactorComparison:
        return FactorComparison(
            self.paired,
            self.pending,
            self.base_count,
            self.other_count,
            self.base_hits,
            self.other_hits,
            self.priced,
            self.returns / self.priced if self.priced else None,
        )


@dataclass(slots=True)
class _Bucket:
    observations: int = 0
    mature: int = 0
    hits: int = 0
    priced: int = 0
    returns: float = 0.0

    def observe(self, hit: bool | None, realized: float | None) -> None:
        self.observations += 1
        if hit is not None:
            self.mature += 1
            self.hits += int(hit)
            if realized is not None:
                self.priced += 1
                self.returns += realized

    def result(self) -> FactorBucket:
        return FactorBucket(
            self.observations,
            self.mature,
            self.hits,
            self.priced,
            self.returns / self.priced if self.priced else None,
        )


@dataclass(frozen=True, slots=True)
class _Moments:
    count: int
    mean: float
    deviation_sum: float
    hit_ic: float | None


@dataclass(frozen=True, slots=True)
class _Scale:
    mean: float
    deviation: float
    direction: int

    def apply(self, values: _Values) -> _Values:
        return tuple((value - self.mean) / self.deviation if value is not None else None for value in values)


def _fit(history: deque[_Moments]) -> _Scale | None:
    if len(history) != _HISTORY:
        return None
    training = tuple(history)[:FITTING_SESSIONS]
    count = sum(item.count for item in training)
    if count < 2:
        return None
    mean = math.fsum(item.mean * item.count for item in training) / count
    variance = math.fsum(
        item.deviation_sum + item.count * (item.mean - mean) ** 2 for item in training
    ) / count
    if variance <= 0:
        return None
    ic = MeanRankIc(tuple(item.hit_ic for item in training))
    return _Scale(mean, math.sqrt(variance), -1 if ic is not None and ic < 0 else 1)


def _interaction(values: _Values, context: _Values) -> _Values:
    # A market-wide value is constant across securities. Compare its interaction
    # with the visible body return rather than reporting an artificial raw IC.
    return tuple(
        value * body if value is not None and body is not None else None
        for value, body in zip(values, context, strict=True)
    )


def _rank_ic(values: _Values, labels: _Values) -> float | None:
    return PopulationSpearman(tuple(
        (value, label) for value, label in zip(values, labels, strict=True) if value is not None and label is not None
    ))


@dataclass(slots=True)
class _Screen:
    factor: StudyFactor
    history: deque[_Moments] = field(default_factory=lambda: deque(maxlen=_HISTORY))
    buckets: tuple[_Bucket, ...] = field(default_factory=lambda: tuple(_Bucket() for _ in range(5)))
    hit_ic: list[float] = field(default_factory=list)
    return_ic: list[float] = field(default_factory=list)
    addition: _Comparison = field(default_factory=_Comparison)
    removal: _Comparison = field(default_factory=_Comparison)
    observations: int = 0
    available: int = 0
    constant_days: int = 0
    standardized: int = 0
    outliers: int = 0
    agreement: int = 0
    scale: _Scale | None = None

    def observe(self, values: _Values, context: _Values, labels: _Outcomes) -> _Scores | None:
        self.scale = _fit(self.history)
        valid = tuple(value for value in values if value is not None)
        self.observations += len(values)
        self.available += len(valid)
        self.constant_days += bool(valid) and min(valid) == max(valid)
        # Coverage describes the full post-heat population. A pending outcome
        # cannot supply a training row, even for a normalization statistic.
        training = tuple(
            value for value, hit in zip(values, labels.hits, strict=True) if value is not None and hit is not None
        )
        mean = fmean(training) if training else 0.0
        feature = _interaction(values, context) if self.factor.family == "market" else values
        hit_ic = _rank_ic(feature, labels.hits)
        self.history.append(_Moments(len(training), mean, math.fsum((x - mean) ** 2 for x in training), hit_ic))
        if self.scale is None:
            return None
        standardized = self.scale.apply(values)
        self.standardized += len(valid)
        self.outliers += sum(value is not None and abs(value) > 5 for value in standardized)
        if self.factor.family == "market":
            feature = _interaction(standardized, context)
            hit_ic = _rank_ic(feature, labels.hits)
        if hit_ic is not None:
            self.hit_ic.append(hit_ic)
            self.agreement += hit_ic * self.scale.direction > 0
        return_ic = _rank_ic(feature, labels.returns)
        if return_ic is not None:
            self.return_ic.append(return_ic)
        indices = tuple(index for index, value in enumerate(feature) if value is not None)
        ranks = AverageRankPercentiles(tuple(value for value in feature if value is not None))
        for index, rank in zip(indices, ranks, strict=True):
            self.buckets[min(4, int(5 * rank))].observe(labels.hits[index], labels.returns[index])
        return self.contribution(values, context)

    def contribution(self, values: _Values, context: _Values) -> _Scores | None:
        if self.scale is None:
            return None
        standardized = self.scale.apply(values)
        effective = _interaction(standardized, context) if self.factor.family == "market" else standardized
        if not any(value is not None for value in effective):
            return None
        sign = self.scale.direction
        # Missing values have no vote and never displace a candidate from the common cohort.
        return tuple(sign * math.tanh(value) if value is not None else 0.0 for value in effective)

    def result(self) -> FactorResult:
        addition, removal = self.addition.result(), self.removal.result()
        extra, lost = addition.hits_delta_per_day, removal.hits_delta_per_day
        if extra is None or lost is None or len(self.hit_ic) < 2:
            decision = "insufficient_evidence"
        elif extra > 0 and lost <= 0:
            decision = "retain_for_research"
        elif lost < 0:
            decision = "interaction_only"
        else:
            decision = "no_measured_hit_gain"
        return FactorResult(
            self.factor.name,
            self.factor.family,
            self.factor.sessions,
            self.observations,
            self.available,
            self.constant_days,
            self.standardized,
            self.outliers,
            MeanRankIc(tuple(self.hit_ic)),
            MeanRankIc(tuple(self.return_ic)),
            len(self.hit_ic),
            InformationCoefficientRatio(tuple(self.hit_ic)),
            self.agreement / len(self.hit_ic) if self.hit_ic else None,
            tuple(item.result() for item in self.buckets),
            addition,
            removal,
            decision,
        )


def _combine(left: _Scores, right: _Scores, coefficient: int = 1) -> _Scores:
    return tuple(a + coefficient * b for a, b in zip(left, right, strict=True))


def _choose(results: tuple[FactorResult, ...], correlations: tuple[FactorCorrelation, ...]) -> tuple[FactorResult, ...]:
    redundant = {
        frozenset((pair.left, pair.right)) for pair in correlations
        if pair.correlation is not None and abs(pair.correlation) > REDUNDANCY_THRESHOLD
    }
    retained: list[str] = []
    decisions = {item.name: item for item in results}
    for item in sorted(results, key=lambda r: (-(r.directional_agreement or 0), r.sessions, r.name)):
        if item.decision not in ("retain_for_research", "interaction_only"):
            continue
        preferred = next((other for other in retained if frozenset((item.name, other)) in redundant), None)
        if preferred is None:
            retained.append(item.name)
        else:
            decisions[item.name] = replace(item, decision="redundant", preferred=preferred)
    return tuple(decisions[item.name] for item in results)


@dataclass(slots=True)
class _Target:
    target: PredictionTarget
    screens: tuple[_Screen, ...]
    groups: tuple[tuple[str, _Comparison], ...]
    combined: _Comparison = field(default_factory=_Comparison)
    full: _Scores = ()
    labels: _Outcomes = _Outcomes((), ())

    def begin(self, day: _Day) -> None:
        self.full = day.baseline
        hits = tuple(row.hit(self.target) for row in day.rows)
        self.labels = _Outcomes(hits, tuple(
            row.realized(self.target.strategy) if hit is not None else None
            for row, hit in zip(day.rows, hits, strict=True)
        ))

    def finish(self, day: _Day, check: Callable[[], None]) -> None:
        base = day.select(day.baseline, self.labels)
        full = day.select(self.full, self.labels)
        any_measured = False
        for family, comparison in self.groups:
            group_scores = self.full
            measured = False
            members = tuple(screen for screen in self.screens if screen.factor.family == family)
            for offset in range(0, len(members), 4):
                check()
                batch = members[offset:offset + 4]
                values = day.columns(tuple(screen.factor.name for screen in batch))
                for screen, column in zip(batch, values, strict=True):
                    contribution = screen.contribution(column, day.context)
                    if contribution is None:
                        continue
                    measured = True
                    group_scores = _combine(group_scores, contribution, -1)
                    screen.addition.observe(base, day.select(_combine(day.baseline, contribution), self.labels))
                    screen.removal.observe(full, day.select(_combine(self.full, contribution, -1), self.labels))
            if measured:
                any_measured = True
                comparison.observe(full, day.select(group_scores, self.labels))
        if any_measured:
            self.combined.observe(base, full)

    def result(self, correlations: tuple[FactorCorrelation, ...]) -> TargetFactorScreen:
        return TargetFactorScreen(
            self.target,
            _choose(tuple(screen.result() for screen in self.screens), correlations),
            tuple((name, comparison.result()) for name, comparison in self.groups),
            self.combined.result(),
        )


@dataclass(slots=True)
class _Correlation:
    left: str
    right: str
    market: bool
    daily: list[float] = field(default_factory=list)
    time_pairs: list[tuple[float, float]] = field(default_factory=list)

    def observe(self, first: _Values, second: _Values) -> None:
        pairs = tuple((a, b) for a, b in zip(first, second, strict=True) if a is not None and b is not None)
        if self.market:
            if pairs:
                self.time_pairs.append(pairs[0])
        elif (correlation := PopulationPearson(pairs)) is not None:
            self.daily.append(correlation)

    def result(self) -> FactorCorrelation:
        if self.market:
            return FactorCorrelation(self.left, self.right, len(self.time_pairs), PopulationPearson(tuple(self.time_pairs)))
        return FactorCorrelation(self.left, self.right, len(self.daily), fmean(self.daily) if self.daily else None)


def _pair_batches(
    factors: tuple[StudyFactor, ...], groups: tuple[str, ...],
) -> Iterator[tuple[tuple[str, ...], tuple[_Correlation, ...]]]:
    for family in groups:
        names = tuple(item.name for item in factors if item.family == family)
        # Recompute a two-column block against each subsequent block. No daily
        # matrix wider than four columns is required even across multiple batches.
        for offset in range(0, len(names), 2):
            left = names[offset:offset + 2]
            for start in range(offset, len(names), 2):
                right = names[start:start + 2]
                if start == offset:
                    if len(left) == 2:
                        yield left, (_Correlation(*left, market=family == "market"),)
                else:
                    yield left + right, tuple(_Correlation(a, b, family == "market") for a in left for b in right)


class RollingFactorScreen:
    """Keep training moments, daily aggregate statistics and at most one day's securities."""

    def __init__(self, factors: tuple[StudyFactor, ...], targets: tuple[PredictionTarget, ...]) -> None:
        groups = tuple(dict.fromkeys(item.family for item in factors))
        self._factors = factors
        self._targets = tuple(
            _Target(target, tuple(_Screen(item) for item in factors), tuple((name, _Comparison()) for name in groups))
            for target in targets
        )
        self._pairs = tuple(_pair_batches(factors, groups))
        self._days = 0

    def observe(self, rows: _Rows, check: Callable[[], None]) -> None:
        day = _frame(rows)
        for experiment in self._targets:
            experiment.begin(day)
        for offset in range(0, len(self._factors), 4):
            check()
            names = tuple(item.name for item in self._factors[offset:offset + 4])
            for index, column in enumerate(day.columns(names), offset):
                for experiment in self._targets:
                    contribution = experiment.screens[index].observe(column, day.context, experiment.labels)
                    if contribution is not None:
                        experiment.full = _combine(experiment.full, contribution)
        if self._days >= _HISTORY:
            for names, pairs in self._pairs:
                check()
                values = day.columns(names)
                for pair in pairs:
                    pair.observe(values[names.index(pair.left)], values[names.index(pair.right)])
            for experiment in self._targets:
                experiment.finish(day, check)
        for experiment in self._targets:
            experiment.full = ()
            experiment.labels = _Outcomes((), ())
        self._days += 1

    def result(self) -> tuple[tuple[FactorCorrelation, ...], tuple[TargetFactorScreen, ...]]:
        correlations = tuple(pair.result() for _, pairs in self._pairs for pair in pairs)
        return correlations, tuple(experiment.result(correlations) for experiment in self._targets)


__all__ = [
    "EMBARGO_SESSIONS",
    "FITTING_SESSIONS",
    "REDUNDANCY_THRESHOLD",
    "FactorBucket",
    "FactorComparison",
    "FactorCorrelation",
    "FactorResult",
    "RollingFactorScreen",
    "TargetFactorScreen",
]
