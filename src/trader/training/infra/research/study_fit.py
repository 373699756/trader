"""Bounded CPU study fitting without production publication or persistent samples."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import date
from typing import Protocol

import numpy as np
from numpy.typing import NDArray

from trader.recommendation.domain.market.models import Board
from trader.recommendation.domain.publication.models import Strategy
from trader.training.application.research_commands import KronosEvidence
from trader.training.application.terminal_holdout_execution import ResearchCancelledError
from trader.training.domain.evaluation.study_coefficients import StudyCoefficients
from trader.training.domain.evaluation.study_local import ConstrainedLocalWeights, LocalStudyRanks, LocalWeights, MeasureLocalSpread
from trader.training.domain.evaluation.study_inputs import StudyDay, StudyHeatPasses
from trader.training.domain.evaluation.study_run import (
    CalibrationReceipt, StudyIndustryFit, StudyInputCoverage, StudyRun, StudyTimings,
)
from trader.training.domain.evaluation.study_schedule import StudyCandidate, StudySplit
from trader.training.domain.evaluation.study_selection import (
    CompanyExclusions,
    MeasureCompanyExclusions,
    StudyForecast,
    StudyRealization,
    StudySignal,
)
from trader.training.infra.memory_admission import TrainingMemoryBudget
from trader.training.infra.research.study_algorithms import (
    DAILY_LOGISTIC_ALGORITHMS, FitStudyScores, FrozenKronosMini, IndustryFitCollector,
    StudyAlgorithmUnavailableError, StudyAlgorithms, StudyMatrix, UsesStudyIndustryModels,
)
from trader.training.infra.research.study_calibration import CalibrateStudyScores
from trader.training.infra.research.study_features import BuildStudyPopulation
from trader.training.infra.research.study_history import StudyHistory
from trader.training.infra.research.study_kronos import LocalKronosMini
from trader.recommendation.domain.scoring.profile_identity import ScoringProfileId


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


def _matrix(size: int, candidate: StudyCandidate) -> StudyMatrix:
    return StudyMatrix(
        np.empty((size, candidate.width), dtype=np.float32), np.full(size, -1, dtype=np.int8),
        np.full(size, np.nan, dtype=np.float32), np.zeros(size, dtype=np.int32),
        np.full(size, -1, dtype=np.int32), np.zeros(size, dtype=np.int8), candidate.factors,
    )


def _slice(data: StudyMatrix, start: int, stop: int) -> StudyMatrix:
    # Basic slicing preserves a view into one admission-controlled allocation.
    return StudyMatrix(
        data.features[start:stop], data.labels[start:stop], data.returns_pct[start:stop],
        data.dates[start:stop], data.industries[start:stop], data.regimes[start:stop], data.factor_names,
    )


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
    return StudyForecast(
        day.trade_date, day.regime, tuple(signals), day.outcomes, tuple(row.code for row in day.outcomes),
        day.population, tuple(missing), day.company_vetoes, day.weak_structure, day.company_exclusions,
        day.valuation_restored,
    )


class StudyFitRunner:
    def __init__(
        self, source: StudyHistory, budget: TrainingMemoryBudget, *,
        monotonic: Callable[[], float], cpu_time: Callable[[], float],
        fit: StudyFitterPort = FitStudyScores, kronos: LocalKronosMini | None = None,
    ) -> None:
        self._source = source
        self._budget = budget
        self._fit = fit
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
        return StudyInputCoverage(
            len(rows), sum(item.features is not None for item in rows),
            sum(not item.security.industry for item in rows),
            sum(item.local_score is not None for item in rows) if candidate.profile == "v1" else None,
            sum(item.security.hit(candidate.target) is None for item in rows),
            resumed=sum(item.security.resumed for item in rows),
            resumed_after_inferred=sum(item.security.resumed_after_inferred for item in rows),
            valuation_restored=sum(item.valuation_restored for item in rows),
            short_listing=sum(item.short_listing for item in rows),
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
                for split in splits:
                    check()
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

    def _fold(
        self, candidate: StudyCandidate, split: StudySplit, check: Callable[[], None], kronos: FrozenKronosMini | None,
    ) -> tuple[CalibrationReceipt, tuple[StudyForecast, ...]]:
        source = self._source
        cpu_start = self._cpu_time()
        history_seconds = feature_seconds = 0.0
        dates = split.dates
        data = _matrix(len(dates) * source.universe_size, candidate)
        daily = candidate.algorithm in DAILY_LOGISTIC_ALGORITHMS
        spreads: list[LocalWeights] = []
        weights = None
        calendar_indices = {day: index for index, day in enumerate(source.calendar)}
        industries: dict[str, int] = {}
        cursor = fit_end = early_end = calibration_end = 0
        evaluation = []
        started = self._monotonic()
        for expected, day in zip(dates, source.days(dates, lookback=candidate.lookback), strict=True):
            decoded = self._monotonic()
            history_seconds += decoded - started
            check()
            if expected != day.trade_date or len(day.rows) > source.universe_size:
                raise ValueError("study_source_identity_changed")
            index = calendar_indices[expected]
            population = BuildStudyPopulation(
                day, candidate, source.calendar[max(0, index - 61):index], check, local_weights=weights,
            )
            if candidate.local_rule == "rolling" and expected in split.fitting[-60:]:
                eligible = tuple(item.security for item in population.rows if item.features is not None)
                spread = MeasureLocalSpread(LocalStudyRanks(eligible), tuple(
                    (row.code, label) for row in eligible if (label := row.hit(candidate.target)) is not None
                ))
                if spread is not None:
                    spreads.append(spread)
                if expected == split.fitting[-1]:
                    weights = ConstrainedLocalWeights(tuple(spreads))
                    if weights is None:
                        raise StudyAlgorithmUnavailableError("study_local_weights_unavailable")
            start = cursor
            blind = expected >= split.evaluation[0]
            calibrating = split.calibration[0] <= expected < split.evaluation[0]
            keep_unlabelled = calibrating or (daily and expected <= split.fitting[-1])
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
                data.features[cursor] = item.features
                data.dates[cursor] = index
                data.regimes[cursor] = population.regime
                if row.industry:
                    data.industries[cursor] = industries.setdefault(row.industry, len(industries))
                cursor += 1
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
            if blind:
                outcomes = tuple(StudyRealization(
                    row.code, row.hit(candidate.target),
                    row.realized(candidate.target.strategy) if row.hit(candidate.target) is not None else None,
                    resumed=row.resumed, resumed_after_inferred=row.resumed_after_inferred,
                ) for row in day.rows if row.eligible)
                evaluation.append(_PredictionDay(
                    expected, population.regime, outcomes,
                    tuple((item.security.code, item.security.board, item.security.industry) for item in population.rows),
                    tuple(positions), population.company_vetoes,
                    tuple(item.security.code for item in population.rows if not StudyHeatPasses(item.security, "F"))
                    if candidate.group == "E" else (),
                    MeasureCompanyExclusions(day, candidate.target),
                    tuple(item.security.code for item in population.rows if item.valuation_restored),
                ))
            started = self._monotonic()
            feature_seconds += started - decoded
        if cursor == calibration_end:
            raise StudyAlgorithmUnavailableError("study_no_evaluation_coverage")
        fitting, early = _slice(data, 0, fit_end), _slice(data, fit_end, early_end)
        calibration_labels = data.labels[early_end:calibration_end].copy()
        # Neither the calibration labels nor evaluation outcomes are passed to the scorer.
        data.labels[early_end:cursor] = -1
        data.returns_pct[early_end:cursor] = np.nan
        prediction = _slice(data, early_end, cursor)
        coefficients: list[StudyCoefficients] = []
        industry_names = tuple(industries)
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
        if UsesStudyIndustryModels(candidate.profile, candidate.target.strategy, candidate.algorithm):
            training_rows = sum(item.rows for item in industry_fits if item.fitted)
            training_positive = sum(item.positive_rows for item in industry_fits if item.fitted)
            if not training_rows:
                raise StudyAlgorithmUnavailableError("study_industry_models_unavailable")
            if fitted_dates != {calendar_indices[day] for day in split.fitting}:
                raise StudyAlgorithmUnavailableError("study_fitting_dates_incomplete")
        else:
            training_labels = fitting.labels[fitting.labels >= 0] if daily else fitting.labels
            training_rows = len(training_labels)
            training_positive = int(training_labels.sum())
        boundary = calibration_end - early_end
        raw_calibration = scores[:boundary]
        present = np.isfinite(raw_calibration) & (calibration_labels >= 0)
        if len(np.unique(prediction.dates[:boundary][present])) != len(split.calibration):
            raise StudyAlgorithmUnavailableError("study_calibration_dates_incomplete")
        raw = scores[boundary:]
        calibrated = CalibrateStudyScores(
            candidate.calibration, raw_calibration[present], calibration_labels[present], raw, check,
        )
        timings = StudyTimings(
            history_seconds, feature_seconds, scored - scoring, self._monotonic() - scored, self._cpu_time() - cpu_start,
        )
        return CalibrationReceipt(
            calibrated.method, calibrated.raw_slope, calibrated.slope, calibrated.constant, calibrated.rows,
            training_rows, early_end - fit_end, training_positive / training_rows, tuple(coefficients), weights, timings,
            industry_fits=tuple(sorted(industry_fits, key=lambda item: item.industry)), training_dates=len(split.fitting),
        ), tuple(_forecast(day, raw, calibrated.probabilities, candidate) for day in evaluation)
