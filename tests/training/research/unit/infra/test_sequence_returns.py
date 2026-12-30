"""Synthetic V5 windows, paired regression and blind evaluation."""

from __future__ import annotations

from dataclasses import replace
from datetime import date, timedelta
from pathlib import Path
from weakref import ReferenceType, ref

import numpy as np
import pytest

from trader.download.domain.history_reference import HistoryStEvidence
from trader.download.domain.history_revision import HistoryTrainingPoint
from trader.recommendation.domain.market.models import Board
from trader.recommendation.domain.market.return_probabilities import ReturnProbabilities
from trader.recommendation.domain.outcomes.prediction_target import PredictionTarget
from trader.recommendation.domain.publication.models import RecommendationAction, Strategy
from trader.training.domain.evaluation.history_qualification import HistoryCoverage, HistoryDayQualification
from trader.training.domain.evaluation.return_study import ReturnReference, ReturnSnapshot, SignalCutoff
from trader.training.domain.evaluation.sequence_plan import SequenceReturnSettings
from trader.training.domain.evaluation.study_inputs import StudyDay, StudySecurity
from trader.training.domain.evaluation.study_schedule import StudyCandidate, StudySplit
from trader.training.infra.research import sequence_returns
from trader.training.infra.research.sequence_returns import BuildSequenceBatches, RunSequenceReturns
from trader.training.infra.research.study_algorithms import StudyAlgorithmUnavailableError
from trader.training.infra.research_settings import LoadResearchSettings

_CALENDAR = tuple(date(2024, 1, 1) + timedelta(days=index) for index in range(120))
_SPLIT = StudySplit(_CALENDAR[81:83], _CALENDAR[88:89], _CALENDAR[94:95], _CALENDAR[100:101])


def _point(day: date, index: int, stock: int) -> HistoryTrainingPoint:
    close = 100.0 + (index % 13) * stock + index / 10
    return HistoryTrainingPoint(
        day,
        close,
        1000.0 + index * stock,
        close - 1,
        close + 2,
        close - 2,
        raw_volume=100.0 + index,
        raw_close_price=close * 2,
        raw_preclose=close * 2 - 1,
        raw_high=close * 2 + 2,
        raw_low=close * 2 - 3,
    )


def SequenceSnapshot(day: date, calendar: tuple[date, ...], strategy: Strategy) -> ReturnSnapshot:
    """Two distinct daily histories, known training labels and same-cutoff original probabilities."""
    index = calendar.index(day)
    rows = tuple(
        StudySecurity(
            f"60000{stock}",
            Board.MAIN,
            tuple(_point(calendar[i], i, stock) for i in range(max(0, index - 81), index + 1)),
            None,
            True,
            6.0 if stock == 1 else -2.0,
            -1.0 if stock == 1 else 1.0,
        )
        for stock in (1, 2)
    )
    coverage = HistoryCoverage(2, 2, 2, st_unknown=2)
    cutoff = SignalCutoff(day)
    mature = index + (1 if strategy is Strategy.TOMORROW else 5)
    return ReturnSnapshot(
        StudyDay(day, rows, HistoryDayQualification(day, coverage)),
        cutoff,
        tuple(HistoryStEvidence(row.code, day, "unknown") for row in rows),
        SignalCutoff(calendar[mature]) if mature < len(calendar) else None,
        actions=tuple((row.code, RecommendationAction.EXECUTABLE) for row in rows),
        references=tuple(
            ReturnReference(
                row.code,
                "v5",
                strategy,
                cutoff,
                ReturnProbabilities(0.2, 0.8, 0.0),
                0.0,
                None,
            )
            for row in rows
        ),
    )


@pytest.fixture
def settings() -> SequenceReturnSettings:
    configured = LoadResearchSettings(Path("config")).sequence_study
    return replace(configured, epochs=1, hidden_size=2, fit_sessions=2, batch_size=2)


def test_sequence_windows_are_same_stock_and_end_before_signal(settings: SequenceReturnSettings) -> None:
    rows = SequenceSnapshot(_CALENDAR[81], _CALENDAR, Strategy.TOMORROW).day.rows
    prior = _CALENDAR[:81]
    batch, = BuildSequenceBatches(rows, prior, settings, lambda: None)
    assert batch.sequences.shape == (2, 60, 20)
    np.testing.assert_array_equal(batch.static, batch.sequences[:, -1])
    assert not batch.sequences.flags.writeable and not batch.static.flags.writeable
    for index, row in enumerate(rows):
        for position in (0, 59):
            previous, last = row.history[20 + position:22 + position]
            assert previous and last and previous.qfq_close_price and last.qfq_close_price
            expected = (last.qfq_close_price / previous.qfq_close_price - 1) * 100
            assert batch.sequences[index, position, 0] == pytest.approx(expected)
    changed = tuple(
        replace(row, history=row.history[:-1] + (_point(_CALENDAR[81], 50, 8), _point(_CALENDAR[82], 51, 9)))
        for row in reversed(rows)
    )
    smaller = replace(settings, batch_size=1)
    parts = tuple(BuildSequenceBatches(changed, prior, smaller, lambda: None))
    assert tuple(part.codes[0] for part in parts) == batch.codes[::-1]
    np.testing.assert_array_equal(np.concatenate([part.sequences for part in parts]), batch.sequences[::-1])
    with pytest.raises(ValueError, match="sequence_last_step_mismatch"):
        replace(batch, static=batch.static[::-1])


def test_missing_rows_and_future_anchors_are_excluded(settings: SequenceReturnSettings) -> None:
    first, second = SequenceSnapshot(_CALENDAR[81], _CALENDAR, Strategy.TOMORROW).day.rows
    start = first.history[0]
    assert start is not None
    with pytest.raises(ValueError, match="sequence_window_invalid"):
        tuple(BuildSequenceBatches((first,), _CALENDAR[1:81], settings, lambda: None))
    for changed in (None, replace(start, qfq_reconstruction_anchor=_CALENDAR[81]), replace(start, qfq_close_price=None)):
        bad = replace(first, history=(changed,) + first.history[1:])
        batch, = BuildSequenceBatches((bad, second), _CALENDAR[:81], settings, lambda: None)
        assert batch.codes == (second.code,)


def test_three_sessions_reuse_verified_steps_after_one_missing_label(settings: SequenceReturnSettings) -> None:
    settings = replace(settings, fit_sessions=3)
    target = PredictionTarget(Strategy.TOMORROW, 500)
    days = _CALENDAR[81:84]
    candidate = StudyCandidate(
        "v5",
        target,
        "sequence_return",
        settings.fit_sessions,
        settings.factors,
    )

    def snapshot(day: date) -> ReturnSnapshot:
        observed = SequenceSnapshot(day, _CALENDAR, target.strategy)
        if day != days[1]:
            return observed
        first, second = observed.day.rows
        rows = first, replace(second, tomorrow_return_pct=None)
        return replace(observed, day=replace(observed.day, rows=rows))

    samples = sequence_returns._samples(
        candidate,
        _CALENDAR,
        days,
        _SPLIT.early[0],
        snapshot,
        settings,
        lambda: None,
        universe_size=2,
    )
    np.testing.assert_array_equal(samples.returns, [6.0, -2.0, 6.0, 6.0, -2.0])
    assert len(np.unique(samples.offsets)) == 124
    np.testing.assert_array_equal(samples.offsets[1, 2:], samples.offsets[4, :-2])
    latest, = BuildSequenceBatches(snapshot(days[-1]).day.rows, _CALENDAR[2:83], settings, lambda: None)
    np.testing.assert_array_equal(samples.steps.gather(samples.offsets[-2:]), latest.sequences)


def test_compact_offsets_match_independent_windows_and_keep_last_steps_across_batches(
    settings: SequenceReturnSettings,
) -> None:
    target = PredictionTarget(Strategy.TOMORROW, 500)
    candidate = StudyCandidate("v5", target, "sequence_return", settings.fit_sessions, settings.factors)

    def snapshot(day: date) -> ReturnSnapshot:
        return SequenceSnapshot(day, _CALENDAR, target.strategy)

    samples = sequence_returns._samples(
        candidate, _CALENDAR, _SPLIT.fitting, _SPLIT.early[0], snapshot, settings, lambda: None, 2,
    )
    assert samples.offsets.dtype == np.uint32 and samples.offsets.nbytes == 4 * 60 * 4
    assert samples.steps._values.dtype == samples.returns.dtype == samples.hits.dtype == np.float64
    actual = samples.steps._values.nbytes + samples.offsets.nbytes + samples.returns.nbytes + samples.hits.nbytes
    assert actual == sequence_returns.SequenceSampleBytes(2, len(_SPLIT.fitting), settings)
    independent = []
    for day in _SPLIT.fitting:
        index = _CALENDAR.index(day)
        prior = _CALENDAR[index - settings.prior_sessions:index]
        batch, = BuildSequenceBatches(snapshot(day).day.rows, prior, settings, lambda: None)
        independent.append(batch.sequences)
    expected = np.concatenate(independent)
    for size in (1, 2, 3, 4):
        batches = tuple(samples.batches(size, lambda: None))
        np.testing.assert_array_equal(np.concatenate([x for x, _ in batches]), expected)
        np.testing.assert_array_equal(np.concatenate([y for _, y in batches]), [6, -2, 6, -2])
        binary = tuple(samples.batches(size, lambda: None, binary=True))
        np.testing.assert_array_equal(np.concatenate([x for x, _ in binary]), expected[:, -1:])
        np.testing.assert_array_equal(np.concatenate([y for _, y in binary]), [1, 0, 1, 0])
        mean, scale = sequence_returns._transforms(samples, size, lambda: None, binary=True)
        last = expected[:, -1]
        np.testing.assert_allclose(mean, last.mean(axis=0), atol=1e-12)
        std = last.std(axis=0)
        np.testing.assert_allclose(scale, np.where(std > 1e-12, std, 1.0), atol=1e-12)


def test_offsets_overflow_rejected_before_allocation(settings: SequenceReturnSettings) -> None:
    limit = min(2**32, int(np.iinfo(np.intp).max))
    sessions = limit - settings.steps + 1
    assert sequence_returns.SequenceSampleBytes(1, sessions, settings) > limit
    with pytest.raises(StudyAlgorithmUnavailableError, match="sequence_step_index_overflow"):
        sequence_returns.SequenceSampleBytes(1, sessions + 1, settings)
    with pytest.raises(StudyAlgorithmUnavailableError, match="sequence_step_index_overflow"):
        sequence_returns._Steps(settings, 1, sessions + 1)


@pytest.mark.parametrize("strategy", (Strategy.TOMORROW, Strategy.D25))
def test_calibration_maturity_must_precede_evaluation(settings: SequenceReturnSettings, strategy: Strategy) -> None:
    target = PredictionTarget(strategy, 500 if strategy is Strategy.TOMORROW else 100)
    evaluation = _CALENDAR[95 if strategy is Strategy.TOMORROW else 99]

    def unexpected(day: date) -> ReturnSnapshot:
        raise AssertionError(f"unexpected snapshot at {day}")

    with pytest.raises(ValueError, match="sequence_split_invalid"):
        RunSequenceReturns(
            target,
            _CALENDAR,
            replace(_SPLIT, evaluation=(evaluation,)),
            unexpected,
            settings,
            lambda: None,
            universe_size=2,
        )


@pytest.mark.parametrize("strategy", (Strategy.TOMORROW, Strategy.D25))
def test_regressors_share_the_same_rows_without_reading_blind_labels_or_probabilities(
    settings: SequenceReturnSettings, strategy: Strategy, monkeypatch: pytest.MonkeyPatch,
) -> None:
    torch = pytest.importorskip("torch")
    target = PredictionTarget(strategy, 500 if strategy is Strategy.TOMORROW else 100)
    requested: list[date] = []
    original = torch.random.get_rng_state()
    threads = torch.get_num_threads()
    stores: list[ReferenceType[sequence_returns._Steps]] = []
    finish = sequence_returns._Steps.finish

    def track(steps: sequence_returns._Steps) -> None:
        finish(steps)
        stores.append(ref(steps))

    monkeypatch.setattr(sequence_returns._Steps, "finish", track)

    def snapshot(day: date) -> ReturnSnapshot:
        if day == _SPLIT.calibration[0] or day == _SPLIT.evaluation[0]:
            assert stores and all(store() is None for store in stores)
            stores.clear()
        requested.append(day)
        observed = SequenceSnapshot(day, _CALENDAR, strategy)
        if day not in _SPLIT.evaluation:
            return observed
        first, second = observed.day.rows
        broken = replace(second, history=(None,) + second.history[1:])
        return replace(observed, day=replace(observed.day, rows=(first, broken)), labels_received_at=None)

    def blind(day: date) -> ReturnSnapshot:
        observed = snapshot(day)
        if day not in _SPLIT.evaluation:
            return observed
        rows = tuple(replace(row, tomorrow_return_pct=None, d25_return_pct=None) for row in observed.day.rows)
        return replace(observed, day=replace(observed.day, rows=rows), references=())

    forecast = RunSequenceReturns(
        target,
        _CALENDAR,
        _SPLIT,
        snapshot,
        settings,
        lambda: None,
        universe_size=2,
    )
    prediction, = forecast.predictions
    assert tuple(requested) == _SPLIT.dates
    assert prediction.code == "600001"
    assert prediction.missing_codes == ("600002",)
    assert prediction.reference and prediction.reference.probabilities == ReturnProbabilities(0.2, 0.8, 0.0)
    assert prediction.static_return_pct != prediction.lstm_return_pct
    hidden = RunSequenceReturns(
        target,
        _CALENDAR,
        _SPLIT,
        blind,
        settings,
        lambda: None,
        universe_size=2,
    )
    assert hidden == replace(forecast, predictions=(replace(prediction, reference=None),))
    assert torch.equal(torch.random.get_rng_state(), original)
    assert torch.get_num_threads() == threads


def test_only_fitting_channels_determine_normalization_for_both_arms(settings: SequenceReturnSettings) -> None:
    pytest.importorskip("torch")
    target = PredictionTarget(Strategy.TOMORROW, 500)

    def snapshot(day: date) -> ReturnSnapshot:
        return SequenceSnapshot(day, _CALENDAR, target.strategy)

    def perturbed(day: date) -> ReturnSnapshot:
        observed = snapshot(day)
        if day in _SPLIT.fitting:
            return observed
        first, second = observed.day.rows
        prior = second.history[-2]
        assert prior is not None
        changed = replace(prior, qfq_close_price=300.0, qfq_high=310.0, raw_volume=1_000_000.0)
        history = second.history[:-2] + (changed, second.history[-1])
        return replace(observed, day=replace(observed.day, rows=(first, replace(second, history=history))))

    # The single checkpoint removes model selection as a possible effect of changing the early period.
    first, second = RunSequenceReturns(
        target,
        _CALENDAR,
        _SPLIT,
        snapshot,
        settings,
        lambda: None,
        universe_size=2,
    ).predictions
    unchanged, changed = RunSequenceReturns(
        target,
        _CALENDAR,
        _SPLIT,
        perturbed,
        settings,
        lambda: None,
        universe_size=2,
        extra_factors=("close_location",),
    ).predictions
    assert unchanged.static_return_pct == first.static_return_pct
    assert unchanged.lstm_return_pct == first.lstm_return_pct
    assert changed.static_return_pct != second.static_return_pct
    assert changed.lstm_return_pct != second.lstm_return_pct
    assert first.local_static_return_pct is None and first.local_lstm_return_pct is None
    assert unchanged.local_static_return_pct is not None and unchanged.local_lstm_return_pct is not None


def test_calibration_changes_only_hit_probability_and_suspensions_are_never_zero_returns(
    settings: SequenceReturnSettings,
) -> None:
    pytest.importorskip("torch")
    target = PredictionTarget(Strategy.TOMORROW, 500)
    split = replace(_SPLIT, calibration=_CALENDAR[94:96])

    def sample(day: date) -> ReturnSnapshot:
        observed = SequenceSnapshot(day, _CALENDAR, target.strategy)
        first, second = observed.day.rows
        if day == split.fitting[0] or day == split.calibration[0]:
            second = replace(second, confirmed_suspended=True, tomorrow_return_pct=None)
        return replace(observed, day=replace(observed.day, rows=(first, second)), references=())

    def changed(day: date) -> ReturnSnapshot:
        observed = sample(day)
        if day != split.calibration[-1]:
            return observed
        first, second = observed.day.rows
        rows = first, replace(second, tomorrow_return_pct=5.0)
        return replace(observed, day=replace(observed.day, rows=rows))

    original = RunSequenceReturns(
        target,
        _CALENDAR,
        split,
        sample,
        settings,
        lambda: None,
        universe_size=2,
        extra_factors=("close_location",),
    )
    updated = RunSequenceReturns(
        target,
        _CALENDAR,
        split,
        changed,
        settings,
        lambda: None,
        universe_size=2,
        extra_factors=("close_location",),
    )
    assert (original.hit_rows, original.return_rows) == (4, 3)
    assert (original.calibration.rows, original.calibration.positive_rows) == (4, 2)
    assert (updated.calibration.rows, updated.calibration.positive_rows) == (4, 3)
    assert any(x.probability != y.probability for x, y in zip(original.predictions, updated.predictions, strict=True))
    for before, after in zip(original.predictions, updated.predictions, strict=True):
        assert before == replace(after, probability=before.probability)


def test_fitting_miss_without_a_price_does_not_change_hit_calibration_or_probabilities(
    settings: SequenceReturnSettings,
) -> None:
    pytest.importorskip("torch")
    target = PredictionTarget(Strategy.TOMORROW, 500)

    def priced(day: date) -> ReturnSnapshot:
        return SequenceSnapshot(day, _CALENDAR, target.strategy)

    def suspended(day: date) -> ReturnSnapshot:
        observed = priced(day)
        if day != _SPLIT.fitting[0]:
            return observed
        first, second = observed.day.rows
        # A measured loss and a confirmed suspension are both misses for the same input.
        miss = replace(second, confirmed_suspended=True, tomorrow_return_pct=None)
        return replace(observed, day=replace(observed.day, rows=(first, miss)))

    measured, unpriced = (
        RunSequenceReturns(
            target, _CALENDAR, _SPLIT, snapshot, settings, lambda: None,
            universe_size=2, extra_factors=("close_location",),
        )
        for snapshot in (priced, suspended)
    )
    assert measured.hit_rows == unpriced.hit_rows == 4
    assert (measured.return_rows, unpriced.return_rows) == (4, 3)
    assert measured.calibration == unpriced.calibration
    assert [(row.code, row.probability) for row in measured.predictions] == [
        (row.code, row.probability) for row in unpriced.predictions
    ]


@pytest.mark.parametrize(
    ("case", "error"),
    (
        ("fit", "study_single_class"),
        ("calibration", "study_calibration_single_class"),
        ("late", "return_labels_not_mature"),
        ("missing", "sequence_required_date_without_hits"),
    ),
)
def test_probabilities_require_mature_distinct_binary_labels_before_reading_evaluation(
    settings: SequenceReturnSettings, case: str, error: str,
) -> None:
    pytest.importorskip("torch")
    target = PredictionTarget(Strategy.D25, 100)

    def sample(day: date) -> ReturnSnapshot:
        assert day not in _SPLIT.evaluation
        observed = SequenceSnapshot(day, _CALENDAR, target.strategy)
        if day not in (_SPLIT.fitting if case == "fit" else _SPLIT.calibration):
            return observed
        if case == "late":
            return replace(observed, labels_received_at=SignalCutoff(_SPLIT.evaluation[0]))
        rows = tuple(replace(row, d25_return_pct=None if case == "missing" else 0.0) for row in observed.day.rows)
        return replace(observed, day=replace(observed.day, rows=rows))

    with pytest.raises(StudyAlgorithmUnavailableError, match=error):
        RunSequenceReturns(
            target,
            _CALENDAR,
            _SPLIT,
            sample,
            settings,
            lambda: None,
            universe_size=2,
        )


@pytest.mark.parametrize(
    ("case", "error"),
    (
        ("late", "return_labels_not_mature"),
        ("missing", "sequence_required_date_without_returns"),
        ("conflict", "sequence_required_date_without_returns"),
        ("revision", "sequence_step_budget_exceeded"),
    ),
)
def test_invalid_training_evidence_rejected_before_evaluation(
    settings: SequenceReturnSettings, case: str, error: str
) -> None:
    def snapshot(day: date) -> ReturnSnapshot:
        assert day in _SPLIT.fitting
        observed = SequenceSnapshot(day, _CALENDAR, Strategy.TOMORROW)
        if case == "late":
            return replace(observed, labels_received_at=SignalCutoff(_SPLIT.early[0]))
        if case == "missing":
            rows = tuple(replace(row, tomorrow_return_pct=None) for row in observed.day.rows)
        elif case == "conflict":
            rows = tuple(
                replace(row, tomorrow_raw_return_pct=-5.0 if row.code == "600001" else 5.0)
                for row in observed.day.rows
            )
        elif day == _SPLIT.fitting[1]:
            rows = tuple(
                replace(row, history=(_point(_CALENDAR[1], 1, 10),) + row.history[1:])
                for row in observed.day.rows
            )
        else:
            return observed
        return replace(observed, day=replace(observed.day, rows=rows))

    with pytest.raises(StudyAlgorithmUnavailableError, match=error):
        RunSequenceReturns(
            PredictionTarget(Strategy.TOMORROW, 500),
            _CALENDAR,
            _SPLIT,
            snapshot,
            settings,
            lambda: None,
            universe_size=2,
        )
