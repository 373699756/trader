"""Isolated V5 return comparison on completed daily observations only."""

from __future__ import annotations

from array import array
from bisect import bisect_left
from collections import OrderedDict
from collections.abc import Callable, Iterator
from copy import deepcopy
from dataclasses import dataclass, replace
from datetime import date
from math import isfinite

import numpy as np
from numpy.typing import NDArray
from threadpoolctl import threadpool_limits

from trader.download.domain.history_revision import HistoryTrainingPoint
from trader.recommendation.domain.market.models import Board
from trader.recommendation.domain.outcomes.prediction_target import PredictionTarget
from trader.recommendation.domain.publication.models import RecommendationAction, Strategy
from trader.training.domain.evaluation.return_study import ReturnReference, ReturnSnapshot
from trader.training.domain.evaluation.sequence_plan import SequenceReturnSettings
from trader.training.domain.evaluation.study_factor_values import DAILY_FORMULAS, DailyFormula
from trader.training.domain.evaluation.study_inputs import StudySecurity
from trader.training.domain.evaluation.study_schedule import StudyCandidate, StudySplit
from trader.training.infra.research.return_inputs import ValidateReturnMaturity
from trader.training.infra.research.study_algorithms import Check, StudyAlgorithmUnavailableError
from trader.training.infra.research.study_features import StudyAdmission

_Values = NDArray[np.float64]


@dataclass(frozen=True, slots=True)
class SequenceReturnPrediction:
    """Paired, unrounded percentage points. The reference owns all three probabilities."""

    trade_date: date
    code: str
    board: Board
    action: RecommendationAction
    reference: ReturnReference | None
    static_return_pct: float
    lstm_return_pct: float
    missing_codes: tuple[str, ...]
    local_static_return_pct: float | None
    local_lstm_return_pct: float | None


@dataclass(frozen=True, slots=True)
class SequenceBatch:
    """Aligned observations in input order. Missing windows are absent from both arms."""

    codes: tuple[str, ...]
    sequences: _Values
    static: _Values

    def __post_init__(self) -> None:
        if (
            self.sequences.ndim != 3 or not self.sequences.size or len(self.sequences) != len(self.codes)
            or not np.array_equal(self.sequences[:, -1], self.static)
            or not np.isfinite(self.sequences).all()
        ):
            raise ValueError("sequence_last_step_mismatch")
        self.sequences.setflags(write=False)
        self.static.setflags(write=False)


def _factors(
    row: StudySecurity, history: tuple[HistoryTrainingPoint, ...], formulas: tuple[DailyFormula, ...]
) -> tuple[float, ...] | None:
    # Pass only the historical window to the shared formulas, including no labels or valuation fills.
    step = StudySecurity(
        row.code,
        row.board,
        history,
        industry=None,
        eligible=True,
        tomorrow_return_pct=None,
        d25_return_pct=None,
    )
    values = tuple(formula.value(step) for formula in formulas)
    if None in values:
        return None
    return tuple(value for value in values if value is not None)


@dataclass(frozen=True, slots=True)
class _Window:
    history: tuple[HistoryTrainingPoint, ...]
    offsets: tuple[int, ...]

    def overlap(self, history: tuple[HistoryTrainingPoint, ...]) -> tuple[int, ...]:
        # Admission and label gaps skip samples, but the completed sessions still advance.
        gap = bisect_left(self.history, history[0].trade_date, key=lambda point: point.trade_date)
        if 0 < gap < len(self.offsets) and self.history[gap:] == history[:-gap]:
            return self.offsets[gap:]
        return ()


class _Steps:
    """Store one factor vector per new step and gather full windows only in bounded batches."""

    def __init__(self, settings: SequenceReturnSettings, universe_size: int, sessions: int) -> None:
        catalog = {item.name: item for item in DAILY_FORMULAS}
        self.formulas = tuple(catalog[name] for name in settings.factors)
        self.lookback = settings.prior_sessions - settings.steps + 1
        self._steps = settings.steps
        self._capacity = universe_size * (sessions + settings.steps - 1)
        self._max_windows = universe_size
        self._values = array("d")
        self._previous: OrderedDict[str, _Window] = OrderedDict()

    def append(self, row: StudySecurity, dates: tuple[date, ...]) -> tuple[int, ...] | None:
        history = tuple(
            point for point in row.history
            if point is not None and dates[0] <= point.trade_date <= dates[-1]
        )
        if tuple(point.trade_date for point in history) != dates or any(
            point.qfq_reconstruction_anchor is not None and point.qfq_reconstruction_anchor > dates[-1]
            for point in history
        ):
            return None
        previous = self._previous.get(row.code)
        # Never use another security's overlap or keep an old value after a historical correction.
        reused = previous.overlap(history) if previous else ()
        new_steps = []
        for start in range(len(reused), self._steps):
            step = _factors(row, history[start:start + self.lookback], self.formulas)
            if step is None:
                return None
            new_steps.append(step)
        first = len(self._values) // len(self.formulas)
        if first + len(new_steps) > self._capacity:
            raise StudyAlgorithmUnavailableError("sequence_step_budget_exceeded")
        for step in new_steps:
            self._values.extend(step)
        offsets = reused + tuple(range(first, first + len(new_steps)))
        if previous is None and len(self._previous) == self._max_windows:
            self._previous.popitem(last=False)
        self._previous[row.code] = _Window(history, offsets)
        self._previous.move_to_end(row.code)
        return offsets

    def finish(self) -> None:
        self._previous.clear()

    def gather(self, offsets: NDArray[np.int64]) -> _Values:
        vectors = np.frombuffer(self._values, dtype=np.float64).reshape(-1, len(self.formulas))
        return vectors[offsets]


def BuildSequenceBatches(
    rows: tuple[StudySecurity, ...],
    prior_dates: tuple[date, ...],
    settings: SequenceReturnSettings,
    check: Check,
) -> Iterator[SequenceBatch]:
    """Use the required dates ending at T−1 and independently recompute the static input."""
    if (
        len(prior_dates) != settings.prior_sessions or tuple(sorted(set(prior_dates))) != prior_dates
        or len({row.code for row in rows}) != len(rows)
    ):
        raise ValueError("sequence_window_invalid")
    for start in range(0, len(rows), settings.batch_size):
        steps = _Steps(settings, settings.batch_size, sessions=1)
        codes = []
        offsets = []
        static = []
        for row in rows[start:start + settings.batch_size]:
            check()
            indices = steps.append(row, prior_dates)
            if indices is None:
                continue
            history = tuple(
                point for point in row.history
                if point is not None and prior_dates[-steps.lookback] <= point.trade_date <= prior_dates[-1]
            )
            static.append(_factors(row, history, steps.formulas))
            codes.append(row.code)
            offsets.append(indices)
        if codes:
            sequences = steps.gather(np.asarray(offsets, dtype=np.int64))
            yield SequenceBatch(tuple(codes), sequences, np.asarray(static, dtype=np.float64))


@dataclass(frozen=True, slots=True)
class _Samples:
    steps: _Steps
    offsets: NDArray[np.int64]
    returns: _Values

    def batches(self, batch_size: int, check: Check) -> Iterator[tuple[_Values, _Values]]:
        for start in range(0, len(self.returns), batch_size):
            check()
            part = slice(start, start + batch_size)
            yield self.steps.gather(self.offsets[part]), self.returns[part]


def _rows(
    observation: ReturnSnapshot, day: date, candidate: StudyCandidate, universe_size: int
) -> tuple[StudySecurity, ...]:
    if observation.day.trade_date != day or observation.quotes is not None or len(observation.day.rows) > universe_size:
        raise ValueError("sequence_daily_snapshot_invalid")
    if any(ref.profile != "v5" or ref.strategy is not candidate.target.strategy for ref in observation.references):
        raise ValueError("return_reference_mismatch")
    rows = observation.day.rows
    admitted, _ = StudyAdmission(rows, candidate)
    return tuple(rows[index] for index in admitted)


def _samples(
    candidate: StudyCandidate,
    calendar: tuple[date, ...],
    dates: tuple[date, ...],
    boundary: date,
    snapshot: Callable[[date], ReturnSnapshot],
    settings: SequenceReturnSettings,
    check: Check,
    universe_size: int,
) -> _Samples:
    steps = _Steps(settings, universe_size, sessions=len(dates))
    offsets = array("q")
    returns = array("d")
    strategy = candidate.target.strategy
    horizon = 1 if strategy is Strategy.TOMORROW else 5
    for day in dates:
        check()
        index = calendar.index(day)
        observed = snapshot(day)
        ValidateReturnMaturity(observed, calendar[index + horizon], boundary)
        start = len(returns)
        prior = calendar[index - settings.prior_sessions:index]
        for row in _rows(observed, day, candidate, universe_size):
            check()
            realized = row.realized(strategy)
            if realized is None or row.hit(candidate.target) is None:
                continue
            indices = steps.append(row, prior)
            if indices is not None:
                offsets.extend(indices)
                returns.append(realized)
        if len(returns) == start:
            raise StudyAlgorithmUnavailableError("sequence_required_date_without_returns")
    steps.finish()
    positions = np.frombuffer(offsets, dtype=np.int64).reshape(-1, settings.steps)
    return _Samples(steps, positions, np.frombuffer(returns))


def _transforms(fitting: _Samples, batch_size: int, check: Check) -> tuple[_Values, _Values]:
    """Pool all fitting steps per channel, including the variance between batch means."""
    mean = np.zeros(len(fitting.steps.formulas), dtype=np.float64)
    squares = np.zeros_like(mean)
    count = 0
    for features, _ in fitting.batches(batch_size, check):
        values = features.reshape(-1, len(mean))
        center = values.mean(axis=0)
        delta = center - mean
        weight = len(values) / (count + len(values))
        squares += np.sum((values - center) ** 2, axis=0) + delta**2 * count * weight
        mean += delta * weight
        count += len(values)
    scale = np.sqrt(squares / count)
    return mean, np.where(scale > 1e-12, scale, 1.0)


def _fit(
    fitting: _Samples,
    early: _Samples,
    transforms: tuple[_Values, _Values],
    settings: SequenceReturnSettings,
    check: Check,
    *,
    recurrent: bool,
) -> Callable[[_Values], _Values]:
    """Fit one CPU regressor, keeping its lowest MSE checkpoint on the independent early period."""
    import torch
    from torch import nn

    width = len(settings.factors)
    mean, scale = transforms[0][:width], transforms[1][:width]

    class _FinalState(nn.Module):
        def __init__(self) -> None:
            super().__init__()
            self.lstm = nn.LSTM(len(mean), settings.hidden_size, batch_first=True)

        def forward(self, inputs: torch.Tensor) -> torch.Tensor:
            output, _ = self.lstm(inputs)
            last: torch.Tensor = output[:, -1]
            return last

    def normalized(values: _Values) -> torch.Tensor:
        features = values[:, :, :width] if recurrent else values[:, -1, :width]
        return torch.from_numpy(((features - mean) / scale).astype(np.float32))

    torch.random.default_generator.manual_seed(settings.seed)
    hidden = _FinalState() if recurrent else nn.Sequential(nn.Linear(len(mean), settings.hidden_size), nn.Tanh())
    model = nn.Sequential(hidden, nn.Linear(settings.hidden_size, 1))
    optimizer = torch.optim.Adam(model.parameters(), lr=settings.learning_rate)
    best = model
    minimum = float("inf")
    for _ in range(settings.epochs):
        model.train()
        for features, labels in fitting.batches(settings.batch_size, check):
            optimizer.zero_grad()
            forecast = model(normalized(features)).flatten()
            loss = nn.functional.mse_loss(forecast, torch.from_numpy(labels.astype(np.float32)))
            if not torch.isfinite(loss):
                raise StudyAlgorithmUnavailableError("sequence_loss_invalid")
            loss.backward()
            optimizer.step()
        model.eval()
        error = 0.0
        with torch.inference_mode():
            for features, labels in early.batches(settings.batch_size, check):
                forecast = model(normalized(features)).flatten().numpy()
                error += float(np.sum((forecast - labels) ** 2))
        if not isfinite(error):
            raise StudyAlgorithmUnavailableError("sequence_loss_invalid")
        if error < minimum:
            best = deepcopy(model)
            minimum = error

    def predict(values: _Values) -> _Values:
        with torch.inference_mode():
            result = np.asarray(best(normalized(values)).flatten().numpy(), dtype=np.float64)
        if not np.isfinite(result).all():
            raise StudyAlgorithmUnavailableError("sequence_prediction_invalid")
        return result

    return predict


@dataclass(frozen=True, slots=True)
class _Regressors:
    static: Callable[[_Values], _Values]
    lstm: Callable[[_Values], _Values]


def RunSequenceReturns(
    target: PredictionTarget,
    calendar: tuple[date, ...],
    split: StudySplit,
    snapshot: Callable[[date], ReturnSnapshot],
    settings: SequenceReturnSettings,
    check: Check,
    *,
    universe_size: int,
    extra_factors: tuple[str, ...] = (),
) -> tuple[SequenceReturnPrediction, ...]:
    """Compare a last-step network and an LSTM. The caller reserves calibration and holdout days."""
    combined = replace(settings, factors=settings.factors + extra_factors)
    horizon = 1 if target.strategy is Strategy.TOMORROW else 5
    if (
        type(universe_size) is not int or universe_size < 1 or len(split.fitting) != settings.fit_sessions
        or not split.early or not split.calibration or not split.evaluation
        or tuple(sorted(set(calendar))) != calendar or not set(split.dates).issubset(calendar)
        or tuple(sorted(set(split.dates))) != split.dates
        or calendar.index(split.fitting[0]) < combined.prior_sessions
        or calendar.index(split.fitting[-1]) + horizon >= calendar.index(split.early[0])
        or calendar.index(split.early[-1]) + horizon >= calendar.index(split.calibration[0])
        or calendar.index(split.calibration[-1]) + horizon >= calendar.index(split.evaluation[0])
    ):
        raise ValueError("sequence_split_invalid")
    candidate = StudyCandidate(
        "v5",
        target,
        "sequence_return",
        settings.fit_sessions,
        combined.factors,
    )
    fitting = _samples(
        candidate,
        calendar,
        split.fitting,
        split.early[0],
        snapshot,
        combined,
        check,
        universe_size,
    )
    early = _samples(
        candidate,
        calendar,
        split.early,
        split.calibration[0],
        snapshot,
        combined,
        check,
        universe_size,
    )
    transforms = _transforms(fitting, settings.batch_size, check)
    predictions: list[SequenceReturnPrediction] = []
    try:
        from torch.random import fork_rng
    except ImportError as exc:
        raise StudyAlgorithmUnavailableError("sequence_torch_unavailable") from exc

    def fit_pair(training: _Samples, validation: _Samples, columns: SequenceReturnSettings) -> _Regressors:
        static = _fit(
            training,
            validation,
            transforms,
            columns,
            check,
            recurrent=False,
        )
        lstm = _fit(
            training,
            validation,
            transforms,
            columns,
            check,
            recurrent=True,
        )
        return _Regressors(static, lstm)

    with fork_rng(devices=[]), threadpool_limits(limits=1, user_api="openmp"):
        base = fit_pair(fitting, early, settings)
        local = fit_pair(fitting, early, combined) if extra_factors else None
        del fitting, early
        for day in split.evaluation:
            check()
            observed = snapshot(day)
            rows = _rows(observed, day, candidate, universe_size)
            boards = {row.code: row.board for row in rows}
            actions = dict(observed.actions)
            references = {ref.code: ref for ref in observed.references}
            index = calendar.index(day)
            prior = calendar[index - combined.prior_sessions:index]
            daily: list[SequenceReturnPrediction] = []
            for batch in BuildSequenceBatches(rows, prior, combined, check):
                baseline = base.static(batch.sequences)
                recurrent = base.lstm(batch.sequences)
                local_static = local.static(batch.sequences) if local else None
                local_lstm = local.lstm(batch.sequences) if local else None
                for position, code in enumerate(batch.codes):
                    daily.append(SequenceReturnPrediction(
                        day,
                        code,
                        boards[code],
                        actions.get(code, RecommendationAction.UNAVAILABLE),
                        references.get(code),
                        float(baseline[position]),
                        float(recurrent[position]),
                        (),
                        float(local_static[position]) if local_static is not None else None,
                        float(local_lstm[position]) if local_lstm is not None else None,
                    ))
            if not daily:
                raise StudyAlgorithmUnavailableError("sequence_no_evaluation_coverage")
            present = {result.code for result in daily}
            missing = tuple(row.code for row in rows if row.code not in present)
            predictions.extend(replace(result, missing_codes=missing) for result in daily)
    return tuple(predictions)
