"""Bounded CPU study fitting without production publication or persistent samples."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import closing
from dataclasses import dataclass, replace
from datetime import date
from typing import Protocol

import numpy as np
from numpy.typing import NDArray

from trader.recommendation.domain.market.models import Board
from trader.recommendation.domain.market.v5.features import SEQUENCE_CHANNELS, SEQUENCE_STEPS
from trader.recommendation.domain.publication.models import Strategy
from trader.recommendation.domain.scoring.profile_identity import ScoringProfileId
from trader.training.application.research_commands import KronosEvidence
from trader.training.application.terminal_holdout_execution import ResearchCancelledError
from trader.training.domain.evaluation.history_qualification import HistoryDayQualification
from trader.training.domain.evaluation.study_coefficients import StudyCoefficients
from trader.training.domain.evaluation.study_inputs import StudyDay, StudyHeatPasses
from trader.training.domain.evaluation.study_local import (
    ConstrainedLocalWeights,
    LocalStudyRanks,
    LocalWeights,
    MeasureLocalSpread,
)
from trader.training.domain.evaluation.study_run import (
    CalibrationReceipt,
    StudyIndustryFit,
    StudyInputCoverage,
    StudyRun,
    StudyTimings,
)
from trader.training.domain.evaluation.study_schedule import (
    StudyCandidate,
    StudySequenceOffsets,
    StudySplit,
    StudyWorkspaceBytes,
)
from trader.training.domain.evaluation.study_selection import (
    CompanyExclusions,
    MeasureCompanyExclusions,
    StudyForecast,
    StudyRealization,
    StudySignal,
)
from trader.training.infra.memory_admission import TrainingMemoryBudget
from trader.training.infra.research.study_algorithms import (
    DAILY_LOGISTIC_ALGORITHMS,
    MARKET_RECENCY_ALGORITHMS,
    SEQUENCE_WIDTH,
    FrozenKronosMini,
    IndustryFitCollector,
    StudyAlgorithms,
    StudyAlgorithmUnavailableError,
    StudyMatrix,
    StudySequenceWindows,
    UsesStudyIndustryModels,
)
from trader.training.infra.research.study_calibration import CalibrateStudyScores
from trader.training.infra.research.study_features import (
    BuildStudyPopulation,
    BuildV5RankingRows,
    CompareD25HistoryWindows,
    StudyFitLookback,
    StudyPopulation,
    StudyRankCache,
    StudySequenceCache,
)
from trader.training.infra.research.study_history import StudyHistory
from trader.training.infra.research.study_kronos import LocalKronosMini
from trader.training.infra.research.study_scoring import FitStudyScores


class StudyFitterPort(Protocol):
    def __call__(
        self, profile: ScoringProfileId, strategy: Strategy, algorithm: str, fitting: StudyMatrix, early: StudyMatrix,
        prediction: StudyMatrix, *, check: Callable[[], None], kronos: FrozenKronosMini | None,
        collect_coefficients: Callable[[StudyCoefficients], None],
        collect_industry: IndustryFitCollector,
    ) -> np.ndarray: ...


@dataclass(frozen=True, slots=True)
class _PredictionDay:
    trade_date: date
    regime: int
    outcomes: tuple[StudyRealization, ...]
    population: tuple[tuple[str, Board, str | None], ...]
    positions: tuple[tuple[int, float | None] | None, ...]
    company_vetoes: tuple[str, ...]
    weak_structure: tuple[str, ...]
    company_exclusions: CompanyExclusions | None
    valuation_restored: tuple[str, ...]
    ranking_rows: tuple[tuple[str, Board, str | None, int], ...] | None = None


@dataclass(frozen=True, slots=True)
class StudyFoldInputs:
    """Matrices and evaluation positions for one fold shared by paired research fits."""

    fitting: StudyMatrix
    early: StudyMatrix
    prediction: StudyMatrix
    calibration_labels: NDArray[np.int8]
    evaluation: tuple[_PredictionDay, ...]
    industry_names: tuple[str, ...]
    weights: LocalWeights | None
    history_seconds: float
    feature_seconds: float
    cpu_start: float

    def freeze(self) -> None:
        """Keep a shared fold intact across fits, including overlapping V5 history windows."""
        for part in (self.fitting, self.early, self.prediction):
            for column in (part.features, part.labels, part.dates, part.industries, part.returns_pct, part.regimes):
                column.flags.writeable = False
            if part.sequences is not None:
                part.sequences.steps.flags.writeable = False
                part.sequences.offsets.flags.writeable = False
        self.calibration_labels.flags.writeable = False


class _SequenceWriter:
    """Check exact overlaps before sharing completed steps, including skipped stocks and embargo gaps."""

    def __init__(self, calendar: tuple[date, ...], dates: tuple[date, ...], universe: int, extra_rows: int = 0) -> None:
        offsets = StudySequenceOffsets(calendar, dates)
        self._starts = dict(zip(dates, offsets, strict=True))
        self._span = offsets[-1] + SEQUENCE_STEPS
        self._tails: dict[str, tuple[int, int]] = {}
        self.windows = StudySequenceWindows(
            np.empty((universe * self._span, len(SEQUENCE_CHANNELS)), dtype=np.float32),
            np.zeros(universe * len(dates) + extra_rows, dtype=np.int64),
        )

    def append(self, day: date, code: str, position: int, values: tuple[float, ...]) -> None:
        base, previous_end = self._tails.get(code, (len(self._tails) * self._span, 0))
        start = base + self._starts[day]
        stop = start + SEQUENCE_STEPS
        if stop > len(self.windows.steps) or stop <= previous_end:
            raise ValueError("study_source_identity_changed")
        overlap = max(0, previous_end - start)
        incoming = np.asarray(values, dtype=np.float32).reshape(SEQUENCE_STEPS, len(SEQUENCE_CHANNELS))
        destination = self.windows.steps[start:stop]
        if overlap and not np.array_equal(
            destination[:overlap].view(np.uint32), incoming[:overlap].view(np.uint32),
        ):
            raise StudyAlgorithmUnavailableError("study_sequence_evidence_changed")
        destination[overlap:] = incoming[overlap:]
        self.windows.offsets[position] = start
        self._tails[code] = base, stop


def _matrix(size: int, candidate: StudyCandidate, sequences: StudySequenceWindows | None) -> StudyMatrix:
    width = candidate.width - (SEQUENCE_WIDTH if sequences is not None else 0)
    # Relative ranks need the original ordering even between two adjacent float32 values.
    returns = np.full(size, np.nan, dtype=np.float64 if candidate.profile == "v3" else np.float32)
    return StudyMatrix(
        np.empty((size, width), dtype=np.float32), np.full(size, -1, dtype=np.int8),
        returns, np.zeros(size, dtype=np.int32),
        np.full(size, -1, dtype=np.int32), np.zeros(size, dtype=np.int8), candidate.factors, sequences,
    )


def _slice(data: StudyMatrix, start: int, stop: int) -> StudyMatrix:
    # Basic slicing preserves a view into one admission-controlled allocation.
    windows = data.sequences
    return StudyMatrix(
        data.features[start:stop], data.labels[start:stop], data.returns_pct[start:stop],
        data.dates[start:stop], data.industries[start:stop], data.regimes[start:stop], data.factor_names,
        StudySequenceWindows(windows.steps, windows.offsets[start:stop]) if windows is not None else None,
    )


def _shared_fitting_days(previous: tuple[date, ...], fitting: tuple[date, ...]) -> int:
    if fitting[0] not in previous:
        return 0
    suffix = previous[previous.index(fitting[0]):]
    return len(suffix) if suffix == fitting[:len(suffix)] else 0


@dataclass(slots=True)
class _RollingFit:
    """Reuse only a suffix of labeled fitting rows for the next fold of the same arm."""

    data: StudyMatrix
    dates: tuple[date, ...] = ()
    rows: int = 0
    industry_names: tuple[str, ...] = ()

    def advance(
        self, fitting: tuple[date, ...], first_index: int, industries: dict[str, int], check: Callable[[], None],
    ) -> tuple[int, int]:
        data = self.data
        shared = _shared_fitting_days(self.dates, fitting)
        start = int(np.searchsorted(data.dates[:self.rows], first_index)) if shared else self.rows
        count = self.rows - start
        if count:
            # Move forward in bounded batches. Never retain early stop, calibration or prediction rows.
            indices = np.full(len(self.industry_names) + 1, -1, dtype=np.int32)
            for offset in range(0, count, 4096):
                check()
                stop = min(count, offset + 4096)
                source = slice(start + offset, start + stop)
                dest = slice(offset, stop)
                keys = data.industries[source]
                # A dropped date may have introduced an industry. Restore first-occurrence order.
                if len(industries) < len(self.industry_names):
                    unique, positions = np.unique(keys, return_index=True)
                    for key in unique[np.argsort(positions)]:
                        if key >= 0 and indices[key] < 0:
                            industries[self.industry_names[key]] = len(industries)
                            indices[key] = len(industries) - 1
                data.industries[dest] = indices[keys]
                for values in (data.features, data.labels, data.returns_pct, data.dates, data.regimes):
                    values[dest] = values[source]
        data.labels[count:] = -1
        data.returns_pct[count:] = np.nan
        data.industries[count:] = -1
        return shared, count


@dataclass(frozen=True, slots=True)
class _MarketRows:
    """Unmasked features and outcomes for a later, strictly pre-evaluation partition."""

    trade_date: date
    regime: int
    features: NDArray[np.float32]
    labels: NDArray[np.int8]
    returns_pct: NDArray[np.float32]
    industries: tuple[str | None, ...]

    def append(
        self, matrix: StudyMatrix, start: int, index: int, codes: dict[str, int], *, calibrating: bool,
    ) -> int:
        # Calibration retains features with pending labels. Fitting and early rows must be settled.
        selected = slice(None) if calibrating else self.labels >= 0
        labels = self.labels[selected]
        stop = start + len(labels)
        rows = slice(start, stop)
        matrix.features[rows] = self.features[selected]
        matrix.labels[rows] = labels
        matrix.returns_pct[rows] = self.returns_pct[selected]
        matrix.dates[rows] = index
        matrix.regimes[rows] = self.regime
        # Encoding order is determined by this fold, including removal of dropped industries.
        matrix.industries[rows] = [
            codes.setdefault(name, len(codes)) if name else -1
            for name, label in zip(self.industries, self.labels, strict=True)
            if calibrating or label >= 0
        ]
        return stop


class _MarketScan:
    """Read the union once. Keep only dates needed again outside the rolling fitting suffix."""

    def __init__(
        self, splits: tuple[StudySplit, ...], candidate: StudyCandidate, source: StudyHistory,
        observe: Callable[[HistoryDayQualification], None], check: Callable[[], None],
    ) -> None:
        self._source = source
        self._candidate = candidate
        self._observe = observe
        self._check = check
        self._last: dict[date, int] = {}
        self._cache: dict[date, _MarketRows] = {}
        previous: tuple[date, ...] = ()
        for fold, split in enumerate(splits):
            shared = _shared_fitting_days(previous, split.fitting)
            self._last.update((day, fold) for day in split.dates[shared:])
            previous = split.fitting
        self.dates = tuple(sorted(self._last))
        peak = max(
            sum(day <= split.evaluation[-1] and last > fold for day, last in self._last.items())
            for fold, split in enumerate(splits)
        )
        # One spare day for handover, including float32 returns, int8 labels and industry references.
        self.required_bytes = (peak + 1) * (1024 + source.universe_size * (candidate.width * 4 + 16))
        self.history = source.days(self.dates, lookback=StudyFitLookback(candidate))
        self._stream = zip(self.dates, self.history, strict=True)
        self._fold = -1

    def remember(self, day: date, population: StudyPopulation) -> None:
        if self._last[day] <= self._fold:
            return
        rows = tuple(item for item in population.rows if item.features is not None)
        target = self._candidate.target
        self._cache[day] = _MarketRows(
            day, population.regime,
            np.asarray([row.features for row in rows], dtype=np.float32).reshape(len(rows), self._candidate.width),
            np.asarray([
                int(hit) if (hit := row.security.hit(target)) is not None else -1 for row in rows
            ], dtype=np.int8),
            np.asarray([row.security.realized(target.strategy) for row in rows], dtype=np.float32),
            tuple(row.security.industry for row in rows),
        )

    def days(self, dates: tuple[date, ...]) -> Iterator[tuple[date, StudyDay | _MarketRows]]:
        self._fold += 1
        for expected in dates:
            if expected in self._cache:
                cached = self._cache[expected]
                if self._last[expected] == self._fold:
                    del self._cache[expected]
                yield expected, cached
                continue
            for current, day in self._stream:
                self._check()
                if current != day.trade_date or current > expected or len(day.rows) > self._source.universe_size:
                    raise ValueError("study_source_identity_changed")
                self._observe(day.qualification)
                yield current, day
                del day
                if current == expected:
                    break
            else:
                raise ValueError("study_source_identity_changed")

    def finish(self) -> None:
        if next(self._stream, None) is not None or self._cache:
            raise ValueError("study_source_identity_changed")


def _forecast(
    day: _PredictionDay, raw: np.ndarray, probabilities: np.ndarray, candidate: StudyCandidate,
) -> StudyForecast:
    signals = []
    missing = []
    for (code, board, industry), position in zip(day.population, day.positions, strict=True):
        if position is None:
            missing.append(code)
            continue
        index, local = position
        if candidate.profile == "v1" and candidate.local_rule != "probability" and local is None:
            missing.append(code)
            continue
        if not np.isfinite(probabilities[index]):
            continue
        signals.append(StudySignal(code, board, industry, float(raw[index]), float(probabilities[index]), local))
    ranking_signals = None
    if day.ranking_rows is not None:
        ranking_signals = tuple(
            StudySignal(code, board, industry, float(raw[index]), float(probabilities[index]), None)
            for code, board, industry, index in day.ranking_rows if np.isfinite(probabilities[index])
        )
    return StudyForecast(
        day.trade_date, day.regime, tuple(signals), day.outcomes, tuple(row.code for row in day.outcomes),
        day.population, tuple(missing), day.company_vetoes, day.weak_structure, day.company_exclusions,
        day.valuation_restored, ranking_signals,
    )


class StudyFitRunner:
    def __init__(
        self, source: StudyHistory, budget: TrainingMemoryBudget, *,
        monotonic: Callable[[], float], cpu_time: Callable[[], float],
        fit: StudyFitterPort = FitStudyScores, kronos: LocalKronosMini | None = None,
        evaluate_before_filters: bool = False,
        observe_population: Callable[[StudyDay, StudyPopulation], None] | None = None,
    ) -> None:
        self._source = source
        self._budget = budget
        self._fit = fit
        self._evaluate_before_filters = evaluate_before_filters
        self._observe_population = observe_population
        self._kronos = kronos
        self._monotonic, self._cpu_time = monotonic, cpu_time

    @property
    def kronos_evidence(self) -> KronosEvidence | None:
        return self._kronos.evidence if self._kronos is not None else None

    @staticmethod
    def algorithms(profile: ScoringProfileId, strategy: Strategy) -> tuple[str, ...]:
        return StudyAlgorithms(profile, strategy)

    def audit(self, day: StudyDay, candidate: StudyCandidate, check: Callable[[], None]) -> StudyInputCoverage:
        calendar = self._source.calendar
        index = calendar.index(day.trade_date)
        rows = BuildStudyPopulation(day, candidate, calendar[max(0, index - 61):index], check).rows
        comparison = CompareD25HistoryWindows(rows, candidate, calendar[max(0, index - candidate.lookback):index + 1], check)
        return StudyInputCoverage(
            len(rows), sum(item.features is not None for item in rows),
            sum(not item.security.industry for item in rows),
            sum(item.local_score is not None for item in rows) if candidate.profile == "v1" else None,
            sum(item.security.hit(candidate.target) is None for item in rows),
            resumed=sum(item.security.resumed for item in rows),
            resumed_after_inferred=sum(item.security.resumed_after_inferred for item in rows),
            valuation_restored=sum(item.valuation_restored for item in rows),
            short_listing=sum(item.short_listing for item in rows),
            completed_history=comparison,
        )

    def run(
        self, candidate: StudyCandidate, splits: tuple[StudySplit, ...], required: int, check: Callable[[], None],
    ) -> StudyRun:
        check()
        if not splits or any(not (split.fitting and split.early and split.calibration and split.evaluation) for split in splits):
            raise ValueError("study_splits_missing")
        if candidate.algorithm in {"lambdarank_graded", "tree_auxiliary", "tcn_auxiliary"} and (
            candidate.target.threshold_bps != (500 if candidate.target.strategy is Strategy.TOMORROW else 100)
        ):
            return StudyRun((), (), "study_auxiliary_target_incompatible")
        forecasts: list[StudyForecast] = []
        receipts: list[CalibrationReceipt] = []
        try:
            with self._budget.reserve(required, check):
                kronos = None
                if candidate.algorithm == "kronos_mini":
                    if candidate.profile != "v5" or self._kronos is None:
                        return StudyRun((), (), "kronos_artifact_missing")
                    first_fit = min(split.fitting[0] for split in splits)
                    kronos = self._kronos.load(self._source.calendar, first_fit, check)
                    kronos.verify(self._source.calendar.index(first_fit))
                rolling = None
                if len(splits) > 1 and candidate.profile != "v5" and candidate.local_rule != "rolling":
                    size = max(len(split.dates) for split in splits) * self._source.universe_size
                    rolling = _RollingFit(_matrix(size, candidate, None))
                for split in splits:
                    check()
                    if rolling is not None:
                        receipt, days = self._fold(candidate, split, check, kronos, rolling)
                    else:
                        receipt, days = self._fold(candidate, split, check, kronos)
                    receipts.append(receipt)
                    forecasts.extend(days)
        except ResearchCancelledError:
            raise
        except StudyAlgorithmUnavailableError as exc:
            return StudyRun((), (), str(exc))
        except MemoryError:
            return StudyRun((), (), "study_memory_unavailable")
        return StudyRun(tuple(forecasts), tuple(receipts))

    def run_market_folds(
        self, jobs: tuple[tuple[StudySplit, tuple[StudyCandidate, ...]], ...], check: Callable[[], None],
        observe: Callable[[HistoryDayQualification], None],
        consume: Callable[[StudySplit, StudyCandidate, StudyRun, StudyRun | None], None],
    ) -> None:
        """Share each D25 V2 market fold across weight choices. Retain at most the control and one trial."""
        if not jobs or any(not family for _, family in jobs):
            raise ValueError("study_market_plan_missing")
        base = jobs[0][1][0]
        splits = tuple(split for split, _ in jobs)
        positions = {day: index for index, day in enumerate(self._source.calendar)}
        if (
            base.profile != "v2" or base.target.strategy is not Strategy.D25 or base.algorithm != "lightgbm_market"
            or base.change != "control"
            or any(
                family[0] != base or len({arm.algorithm for arm in family}) != len(family)
                or any(arm.algorithm not in MARKET_RECENCY_ALGORITHMS or
                       arm != replace(base, algorithm=arm.algorithm, change="algorithm") for arm in family[1:])
                for _, family in jobs
            )
            or any(
                len(split.fitting) != base.window or not 1 <= len(split.early) <= 20
                or len(split.calibration) != base.calibration_days or not split.evaluation
                or split.dates != tuple(sorted(set(split.dates)))
                or any(day not in positions for day in split.dates)
                or positions[split.evaluation[0]] - positions[split.calibration[-1]] <= 5
                for split in splits
            )
            or any(a.evaluation[-1] >= b.evaluation[0] for a, b in zip(splits, splits[1:]))
        ):
            raise ValueError("study_market_plan_mismatch")
        universe = self._source.universe_size
        size = max(len(split.evaluation) for split in splits)
        required = StudyWorkspaceBytes(universe, size, base) + universe * size * 720
        scan = _MarketScan(splits, base, self._source, observe, check)
        with closing(scan.history), self._budget.reserve(required + scan.required_bytes, check):
            rolling = _RollingFit(_matrix(max(len(split.dates) for split in splits) * universe, base, None))
            for split, family in jobs:
                check()
                self._source.check_publication()
                inputs = self._prepare_fold(base, split, check, rolling, scan)
                # Category numbers introduced only after the fitting dates cannot be scored.
                known = np.unique(inputs.fitting.industries)
                inputs.prediction.industries[~np.isin(inputs.prediction.industries, known)] = -1
                inputs.freeze()
                control = None
                for candidate in family:
                    check()
                    receipt, forecasts = self._score_fold(candidate, split, check, None, inputs, control is None)
                    run = StudyRun(forecasts, (receipt,))
                    consume(split, candidate, run, control)
                    if control is None:
                        control = run
                    del run, forecasts
                del inputs, control
            scan.finish()
            self._source.check_publication()

    def run_v5_windows(
        self, jobs: tuple[tuple[StudyCandidate, StudySplit], ...], check: Callable[[], None],
        consume: Callable[[StudyCandidate, StudySplit, StudyRun, StudyRun | None], None],
    ) -> None:
        """Fit one D25 V5 family on suffixes of the same matrix, retaining only the control."""
        if not 2 <= len(jobs) <= 4:
            raise ValueError("study_v5_window_plan_missing")
        base = jobs[0][0]
        widest, full = max(jobs, key=lambda job: job[0].window)
        calendar = self._source.calendar
        positions = {day: index for index, day in enumerate(calendar)}
        if (
            base.profile != "v5" or base.target.strategy is not Strategy.D25
            or base != StudyCandidate("v5", base.target, "tcn", base.window, ())
            or len({(c.algorithm, c.window) for c, _ in jobs}) != len(jobs)
            or len(full.fitting) != widest.window or len(full.early) != 20
            or len(full.calibration) != base.calibration_days or not full.evaluation
            or full.dates != tuple(sorted(set(full.dates))) or not set(full.dates) <= positions.keys()
            or any(positions[b[0]] - positions[a[-1]] <= 5 for a, b in (
                (full.fitting, full.early), (full.early, full.calibration), (full.calibration, full.evaluation),
            ))
            or any(
                candidate not in (
                    replace(base, window=candidate.window, change="window"),
                    replace(base, algorithm="tcn_no_sequence", change="algorithm"),
                ) for candidate, _ in jobs[1:]
            )
            or any(split != replace(full, fitting=full.fitting[-candidate.window:]) for candidate, split in jobs)
        ):
            raise ValueError("study_v5_window_plan_mismatch")
        universe, size = self._source.universe_size, len(full.evaluation)
        required = StudyWorkspaceBytes(universe, size, widest, splits=(full,), calendar=calendar)
        # Reserve the second forecast, pre-filter matrix rows, positions and both arms' ranking signals.
        with self._budget.reserve(required + universe * size * (720 + 1024), check):
            self._source.check_publication()
            inputs = self._prepare_fold(widest, full, check, None, v5_ranking=True)
            inputs.freeze()
            control = None
            for candidate, split in jobs:
                check()
                self._source.check_publication()
                start = int(np.searchsorted(inputs.fitting.dates, positions[split.fitting[0]]))
                fitting = _slice(inputs.fitting, start, len(inputs.fitting.labels))
                try:
                    receipt, forecasts = self._score_fold(
                        candidate, split, check, None, replace(inputs, fitting=fitting), candidate == base,
                    )
                    run = StudyRun(forecasts, (receipt,))
                    del forecasts
                except StudyAlgorithmUnavailableError as exc:
                    run = StudyRun((), (), str(exc))
                consume(candidate, split, run, control)
                if candidate == base:
                    control = run
                del run
            self._source.check_publication()

    def _fold(
        self, candidate: StudyCandidate, split: StudySplit, check: Callable[[], None], kronos: FrozenKronosMini | None,
        rolling: _RollingFit | None = None,
    ) -> tuple[CalibrationReceipt, tuple[StudyForecast, ...]]:
        inputs = self._prepare_fold(candidate, split, check, rolling)
        return self._score_fold(candidate, split, check, kronos, inputs, True)

    def _prepare_fold(
        self, candidate: StudyCandidate, split: StudySplit, check: Callable[[], None], rolling: _RollingFit | None,
        market: _MarketScan | None = None,
        *, v5_ranking: bool = False,
    ) -> StudyFoldInputs:
        source = self._source
        cpu_start = self._cpu_time()
        history_seconds = feature_seconds = 0.0
        dates = split.dates
        extra = len(split.evaluation) * source.universe_size if v5_ranking else 0
        writer = _SequenceWriter(source.calendar, dates, source.universe_size, extra) if candidate.profile == "v5" else None
        data = rolling.data if rolling else _matrix(
            len(dates) * source.universe_size + extra, candidate, writer.windows if writer else None,
        )
        daily = candidate.algorithm in DAILY_LOGISTIC_ALGORITHMS
        spreads: list[LocalWeights] = []
        weights = None
        calendar_indices = {day: index for index, day in enumerate(source.calendar)}
        industries: dict[str, int] = {}
        cursor = fit_end = early_end = calibration_end = 0
        if rolling is not None:
            shared, cursor = rolling.advance(split.fitting, calendar_indices[split.fitting[0]], industries, check)
            dates = dates[shared:]
            if shared == len(split.fitting):
                fit_end = cursor
        evaluation = []
        sequences = StudySequenceCache() if writer is not None else None
        ranks = StudyRankCache() if candidate.profile == "v1" and candidate.target.strategy is Strategy.D25 else None
        started = self._monotonic()
        selected_dates = frozenset(dates)
        days = market.days(dates) if market is not None else zip(
            dates, source.days(dates, lookback=StudyFitLookback(candidate)), strict=True,
        )
        for expected, day in days:
            decoded = self._monotonic()
            history_seconds += decoded - started
            check()
            if expected != day.trade_date:
                raise ValueError("study_source_identity_changed")
            index = calendar_indices[expected]
            blind = expected >= split.evaluation[0]
            start = cursor
            calibrating = split.calibration[0] <= expected < split.evaluation[0]
            keep_unlabelled = calibrating or (daily and expected <= split.fitting[-1])
            if isinstance(day, _MarketRows):
                if blind:
                    raise ValueError("study_market_evaluation_overlap")
                cursor = day.append(data, cursor, index, industries, calibrating=calibrating)
            else:
                if len(day.rows) > source.universe_size:
                    raise ValueError("study_source_identity_changed")
                population = BuildStudyPopulation(
                    day, candidate, source.calendar[max(0, index - 61):index], check, local_weights=weights,
                    include_local=blind, sequence_cache=sequences, rank_cache=ranks,
                    before_filters=blind and self._evaluate_before_filters,
                )
                if self._observe_population is not None:
                    self._observe_population(day, population)
                if market is not None:
                    market.remember(expected, population)
                    # A later fold may use an embargoed date. It never enters this fold's matrix.
                    if expected not in selected_dates:
                        started = self._monotonic()
                        feature_seconds += started - decoded
                        del day, population
                        continue
                if candidate.local_rule == "rolling" and expected in split.fitting[-60:]:
                    eligible = tuple(item.security for item in population.rows if item.features is not None)
                    spread = MeasureLocalSpread(LocalStudyRanks(eligible), tuple(
                        (row.code, label) for row in eligible if (label := row.hit(candidate.target)) is not None
                    ))
                    del eligible
                    if spread is not None:
                        spreads.append(spread)
                    if expected == split.fitting[-1]:
                        weights = ConstrainedLocalWeights(tuple(spreads))
                        if weights is None:
                            raise StudyAlgorithmUnavailableError("study_local_weights_unavailable")
                positions: list[tuple[int, float | None] | None] = []
                for item in population.rows:
                    row = item.security
                    if item.features is None:
                        if blind:
                            positions.append(None)
                        continue
                    if blind:
                        positions.append((cursor - calibration_end, item.local_score))
                    elif (hit := row.hit(candidate.target)) is not None:
                        data.labels[cursor] = int(hit)
                        realized = row.realized(candidate.target.strategy)
                        if realized is not None:
                            data.returns_pct[cursor] = realized
                    elif not keep_unlabelled:
                        continue
                    if writer is None:
                        data.features[cursor] = item.features
                    else:
                        data.features[cursor] = item.features[:-SEQUENCE_WIDTH]
                        writer.append(expected, row.code, cursor, item.features[-SEQUENCE_WIDTH:])
                    data.dates[cursor] = index
                    data.regimes[cursor] = population.regime
                    if row.industry:
                        data.industries[cursor] = industries.setdefault(row.industry, len(industries))
                    cursor += 1
                if blind:
                    outcomes = tuple(StudyRealization(
                        row.code, row.hit(candidate.target),
                        row.realized(candidate.target.strategy) if row.hit(candidate.target) is not None else None,
                        resumed=row.resumed, resumed_after_inferred=row.resumed_after_inferred,
                    ) for row in day.rows if row.eligible)
                    ranking_rows = None
                    if v5_ranking and writer is not None and len(population.rows) != len(outcomes):
                        full = BuildV5RankingRows(day, candidate, source.calendar[index - 61:index], population, check)
                        # Both cross-sections use the same stock history. Only the five auxiliary columns differ.
                        offsets = {
                            item.security.code: writer.windows.offsets[calibration_end + position[0]]
                            for item, position in zip(population.rows, positions, strict=True) if position is not None
                        }
                        ranking = []
                        for item in full:
                            row = item.security
                            if item.features is None or not row.industry:
                                raise ValueError("study_v5_ranking_row_invalid")
                            data.features[cursor] = item.features[:-SEQUENCE_WIDTH]
                            if row.code in offsets:
                                writer.windows.offsets[cursor] = offsets[row.code]
                            else:
                                writer.append(expected, row.code, cursor, item.features[-SEQUENCE_WIDTH:])
                            data.dates[cursor] = index
                            data.regimes[cursor] = population.regime
                            data.industries[cursor] = industries.setdefault(row.industry, len(industries))
                            ranking.append((row.code, row.board, row.industry, cursor - calibration_end))
                            cursor += 1
                        ranking_rows = tuple(ranking)
                        del full, offsets, ranking
                    evaluation.append(_PredictionDay(
                        expected, population.regime, outcomes,
                        tuple((item.security.code, item.security.board, item.security.industry) for item in population.rows),
                        tuple(positions), population.company_vetoes,
                        tuple(item.security.code for item in population.rows if not StudyHeatPasses(item.security, "F"))
                        if candidate.group == "E" else (),
                        MeasureCompanyExclusions(day, candidate.target),
                        tuple(item.security.code for item in population.rows if item.valuation_restored),
                        ranking_rows,
                    ))
                del population
            if start == cursor and not blind:
                raise StudyAlgorithmUnavailableError("study_required_date_without_model_rows")
            if keep_unlabelled and not np.any(data.labels[start:cursor] >= 0):
                if calibrating:
                    raise StudyAlgorithmUnavailableError("study_calibration_dates_incomplete")
                raise StudyAlgorithmUnavailableError("study_required_date_without_model_rows")
            if expected == split.fitting[-1]:
                fit_end = cursor
            if expected == split.early[-1]:
                early_end = cursor
            if expected == split.calibration[-1]:
                calibration_end = cursor
            started = self._monotonic()
            feature_seconds += started - decoded
            del day
        del writer, sequences, ranks
        if cursor == calibration_end:
            raise StudyAlgorithmUnavailableError("study_no_evaluation_coverage")
        if rolling is not None:
            rolling.dates = split.fitting
            rolling.rows = fit_end
            rolling.industry_names = tuple(industries)
        fitting, early = _slice(data, 0, fit_end), _slice(data, fit_end, early_end)
        calibration_labels = data.labels[early_end:calibration_end].copy()
        # Neither the calibration labels nor evaluation outcomes are passed to the scorer.
        data.labels[early_end:cursor] = -1
        data.returns_pct[early_end:cursor] = np.nan
        prediction = _slice(data, early_end, cursor)
        return StudyFoldInputs(
            fitting, early, prediction, calibration_labels, tuple(evaluation), tuple(industries), weights,
            history_seconds, feature_seconds, cpu_start,
        )

    def _score_fold(
        self, candidate: StudyCandidate, split: StudySplit, check: Callable[[], None], kronos: FrozenKronosMini | None,
        inputs: StudyFoldInputs, include_preparation: bool,
    ) -> tuple[CalibrationReceipt, tuple[StudyForecast, ...]]:
        cpu_start = inputs.cpu_start if include_preparation else self._cpu_time()
        fitting, early, prediction = inputs.fitting, inputs.early, inputs.prediction
        calibration_labels = inputs.calibration_labels
        coefficients: list[StudyCoefficients] = []
        industry_names = inputs.industry_names
        industry_fits: list[StudyIndustryFit] = []
        fitted_dates: set[int] = set()

        def collect_industry(key: int, positions: NDArray[np.intp], reason: str | None) -> None:
            observed = np.unique(fitting.dates[positions])
            if reason is None:
                fitted_dates.update(observed.tolist())
            industry_fits.append(StudyIndustryFit(
                industry_names[key], len(positions), int(fitting.labels[positions].sum()), len(observed), reason,
            ))

        scoring = self._monotonic()
        scores = self._fit(
            candidate.profile, candidate.target.strategy, candidate.algorithm, fitting, early, prediction, check=check,
            kronos=kronos, collect_coefficients=coefficients.append, collect_industry=collect_industry,
        )
        scored = self._monotonic()
        if scores.shape != (len(prediction.features),) or scores.dtype != np.float64 or np.isinf(scores).any():
            raise StudyAlgorithmUnavailableError("study_scores_invalid")
        if candidate.algorithm in MARKET_RECENCY_ALGORITHMS and not np.array_equal(
            np.isfinite(scores), prediction.industries >= 0,
        ):
            raise StudyAlgorithmUnavailableError("study_market_coverage_changed")
        if UsesStudyIndustryModels(candidate.profile, candidate.target.strategy, candidate.algorithm):
            training_rows = sum(item.rows for item in industry_fits if item.fitted)
            training_positive = sum(item.positive_rows for item in industry_fits if item.fitted)
            if not training_rows:
                raise StudyAlgorithmUnavailableError("study_industry_models_unavailable")
            calendar_indices = {day: index for index, day in enumerate(self._source.calendar)}
            if fitted_dates != {calendar_indices[day] for day in split.fitting}:
                raise StudyAlgorithmUnavailableError("study_fitting_dates_incomplete")
        else:
            daily = candidate.algorithm in DAILY_LOGISTIC_ALGORITHMS
            training_labels = fitting.labels[fitting.labels >= 0] if daily else fitting.labels
            training_rows = len(training_labels)
            training_positive = int(training_labels.sum())
        boundary = len(calibration_labels)
        raw_calibration = scores[:boundary]
        present = np.isfinite(raw_calibration) & (calibration_labels >= 0)
        if len(np.unique(prediction.dates[:boundary][present])) != len(split.calibration):
            raise StudyAlgorithmUnavailableError("study_calibration_dates_incomplete")
        raw = scores[boundary:]
        calibrated = CalibrateStudyScores(
            candidate.calibration, raw_calibration[present], calibration_labels[present], raw, check,
        )
        timings = StudyTimings(
            inputs.history_seconds if include_preparation else 0.0, inputs.feature_seconds if include_preparation else 0.0,
            scored - scoring, self._monotonic() - scored, self._cpu_time() - cpu_start,
        )
        return CalibrationReceipt(
            calibrated.method, calibrated.raw_slope, calibrated.slope, calibrated.constant, calibrated.rows,
            training_rows, len(early.labels), training_positive / training_rows, tuple(coefficients), inputs.weights, timings,
            industry_fits=tuple(sorted(industry_fits, key=lambda item: item.industry)), training_dates=len(split.fitting),
        ), tuple(_forecast(day, raw, calibrated.probabilities, candidate) for day in inputs.evaluation)
