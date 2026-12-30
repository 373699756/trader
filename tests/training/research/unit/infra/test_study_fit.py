"""Exercise the bounded study runner with synthetic market bars and an injected scorer."""

from collections.abc import Callable, Iterator
from dataclasses import replace
from datetime import date, timedelta
from typing import cast
from unittest.mock import Mock

import numpy as np
import pytest
from numpy.typing import NDArray

from trader.download.domain.history_revision import HistoryTrainingPoint
from trader.recommendation.domain.market.models import Board
from trader.recommendation.domain.outcomes.prediction_target import PredictionTarget
from trader.recommendation.domain.publication.models import Strategy
from trader.recommendation.domain.scoring.profile_identity import ScoringProfileId
from trader.training.application.research_commands import KronosEvidence
from trader.training.application.terminal_holdout_execution import ResearchCancelledError
from trader.training.domain.evaluation.history_qualification import HistoryCoverage, HistoryDayQualification
from trader.training.domain.evaluation.study_coefficients import StudyCoefficients
from trader.training.domain.evaluation.study_inputs import StudyDay, StudySecurity
from trader.training.domain.evaluation.study_run import StudyRun
from trader.training.domain.evaluation.study_schedule import (
    INTERACTION_FACTORS,
    TCN_BATCH_ROWS,
    StudyCandidate,
    StudySequenceOffsets,
    StudySplit,
    StudyWorkspaceBytes,
)
from trader.training.infra.memory_admission import TrainingMemoryBudget
from trader.training.infra.research import study_algorithms, study_fit
from trader.training.infra.research.study_algorithms import FrozenKronosMini, IndustryFitCollector, StudyMatrix
from trader.training.infra.research.study_features import BuildStudyPopulation
from trader.training.infra.research.study_fit import StudyFitRunner
from trader.training.infra.research.study_history import StudyHistory
from trader.training.infra.research.study_kronos import LocalKronosMini

_CALENDAR = tuple(date(2024, 1, 1) + timedelta(days=i) for i in range(206))
_SPLIT = StudySplit(_CALENDAR[65:67], _CALENDAR[72:74], _CALENDAR[79:199], _CALENDAR[204:])
_CANDIDATE = StudyCandidate("v2", PredictionTarget(Strategy.TOMORROW, 500), "lightgbm", 750, (), "isotonic")
_LIMIT = 1024 * 1024


def _source(
    *, missing_session: date | None = None, pending_codes: tuple[str, ...] = (), pending_day: date = _SPLIT.calibration[0],
) -> Mock:
    def days(dates: tuple[date, ...], *, lookback: int) -> Iterator[StudyDay]:
        assert lookback in (1, 21, 61, 120)
        for current in dates:
            qualification = HistoryDayQualification(current, HistoryCoverage(listed=3, complete=3, eligible=3))
            bar = HistoryTrainingPoint(
                current, 100, 1_000_000, raw_volume=1000, raw_open=99, raw_high=102,
                raw_low=98, raw_close_price=100, raw_preclose=100,
            )
            if current == missing_session:
                bar = replace(bar, raw_volume=None)
            hit = None if current == _SPLIT.evaluation[0] else 5.0
            # The middle stock has no raw volume. Subsequent rows must keep their original positions.
            rows: tuple[StudySecurity, ...] = (
                StudySecurity("600001", Board.MAIN, (bar,), "first", True, hit, None),
                StudySecurity("600002", Board.MAIN, (replace(bar, raw_volume=None),), "first", True, 8, None),
                StudySecurity("600003", Board.MAIN, (replace(bar, raw_open=101),), "other", True, -2, None),
            )
            if current == pending_day and pending_codes:
                rows = tuple(
                    replace(row, tomorrow_return_pct=None) if row.code in pending_codes else row for row in rows
                )
            yield StudyDay(current, rows, qualification)

    source = Mock(spec=StudyHistory)
    source.calendar = _CALENDAR
    source.universe_size = 3
    source.days.side_effect = days
    return source


def _blind_scores(
    profile: ScoringProfileId, strategy: Strategy, algorithm: str, fitting: StudyMatrix, early: StudyMatrix,
    prediction: StudyMatrix, *, check: Callable[[], None], kronos: FrozenKronosMini | None,
    collect_coefficients: Callable[[StudyCoefficients], None],
    collect_industry: IndustryFitCollector,
) -> NDArray[np.float64]:
    check()
    assert profile == "v2" and strategy is Strategy.TOMORROW and algorithm == "lightgbm"
    assert fitting.labels.tolist() == early.labels.tolist() == [1, 0, 1, 0]
    assert fitting.returns_pct.tolist() == [5, -2, 5, -2]
    assert fitting.dates.tolist() == [65, 65, 66, 66] and early.dates.tolist() == [72, 72, 73, 73]
    assert prediction.features.shape == (244, 6)
    assert prediction.dates[-4:].tolist() == [204, 204, 205, 205]
    assert prediction.industries[-4:].tolist() == [0, 1, 0, 1]
    assert np.all(prediction.labels == -1) and np.all(np.isnan(prediction.returns_pct))
    # Only ranks enter this test. The independent isotonic mapping is estimated from synthetic rows.
    scores = np.tile(np.array([1.0, -1.0]), 122)
    scores[-4:] = [0.0, -1.0, np.nan, 0.5]
    return scores


def test_rolling_fit_matches_fresh_folds_and_rebuilds_industry_order_and_blind_rows() -> None:
    source = _source()
    raw_days = source.days.side_effect
    reads = []

    def days(dates: tuple[date, ...], *, lookback: int) -> Iterator[StudyDay]:
        reads.append(dates)
        for day in raw_days(dates, lookback=lookback):
            first, middle, last = day.rows
            if day.trade_date == _CALENDAR[1]:
                first = replace(first, industry=None)
            if day.trade_date in {_CALENDAR[2], _CALENDAR[3]}:
                first = replace(first, industry="other")
                last = replace(last, industry="new")
            yield replace(day, rows=(first, middle, last))

    source.days.side_effect = days
    matrices = []
    splits = tuple(replace(_SPLIT, fitting=_CALENDAR[start:start + 60]) for start in (0, 1, 2, 2))

    def fit(
        profile: ScoringProfileId, strategy: Strategy, algorithm: str, fitting: StudyMatrix, early: StudyMatrix,
        prediction: StudyMatrix, **_options: object,
    ) -> NDArray[np.float64]:
        matrices.append(tuple(
            column.tobytes() for part in (fitting, early, prediction)
            for column in (part.features, part.labels, part.returns_pct, part.dates, part.industries, part.regimes)
        ))
        assert np.all(prediction.labels == -1) and np.all(np.isnan(prediction.returns_pct))
        return np.tile(np.array([1.0, -1.0]), 122)

    runner = StudyFitRunner(source, TrainingMemoryBudget(_LIMIT), monotonic=lambda: 1.0, cpu_time=lambda: 0.0, fit=fit)
    rolling = runner.run(_CANDIDATE, splits, _LIMIT, Mock())
    assert rolling.unavailable is None
    assert [len(dates) - 124 for dates in reads] == [60, 1, 1, 0]
    independent = tuple(runner.run(_CANDIDATE, (split,), _LIMIT, Mock()) for split in splits)
    assert matrices[:4] == matrices[4:]
    assert rolling.receipts == tuple(run.receipts[0] for run in independent)
    assert rolling.forecasts == tuple(day for run in independent for day in run.forecasts)


def test_blind_scoring_uses_only_calibration_outcomes_and_preserves_code_positions() -> None:
    source = _source(pending_day=_SPLIT.evaluation[0], pending_codes=("600001", "600002", "600003"))
    runner = StudyFitRunner(source, TrainingMemoryBudget(_LIMIT), monotonic=lambda: 1.0, cpu_time=lambda: 0.1, fit=_blind_scores)
    result = runner.run(_CANDIDATE, (_SPLIT,), _LIMIT, Mock())
    source.days.assert_called_once_with(_SPLIT.dates, lookback=1)
    assert result.unavailable is None
    receipt, = result.receipts
    assert (receipt.training_rows, receipt.early_rows, receipt.rows) == (4, 4, 240)
    assert receipt.timings is not None and receipt.timings.cpu_seconds == receipt.timings.scoring_seconds == 0
    first, second = result.forecasts
    assert first.missing_factors == second.missing_factors == ("600002",)
    assert first.eligible == ("600001", "600002", "600003")
    assert all(outcome.hit is None and outcome.return_pct is None for outcome in first.outcomes)
    assert [(signal.code, signal.probability) for signal in first.signals] == [("600001", 0.5), ("600003", 0.0)]
    assert [(signal.code, signal.probability) for signal in second.signals] == [("600003", 0.75)]
    assert second.outcomes[0].hit is True


@pytest.mark.parametrize("algorithm", ("logistic_daily_zscore", "logistic_daily_percentile"))
def test_daily_transform_uses_all_features_but_fits_only_settled_rows(
    algorithm: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    fit = Mock(return_value=(0.0, np.ones(6)))
    monkeypatch.setattr(study_algorithms, "FitBinaryLogistic", fit)
    monkeypatch.setattr(study_algorithms, "LOGISTIC_BATCH_ROWS", 2)
    candidate = replace(_CANDIDATE, profile="v1", algorithm=algorithm, local_rule="probability")

    def run(*pending_codes: str) -> StudyRun:
        source = _source(pending_day=_SPLIT.fitting[0], pending_codes=pending_codes)
        runner = StudyFitRunner(source, TrainingMemoryBudget(_LIMIT), monotonic=lambda: 1.0, cpu_time=lambda: 0.1)
        return runner.run(candidate, (_SPLIT,), _LIMIT, Mock())

    assert run().receipts[0].training_rows == 4
    complete = fit.call_args.args[0]
    result = run("600003")
    assert result.unavailable is None
    receipt, = result.receipts
    assert (receipt.training_rows, receipt.early_rows, receipt.rows) == (3, 4, 240)
    assert receipt.training_prevalence == pytest.approx(2 / 3)
    design, labels = fit.call_args.args[:2]
    np.testing.assert_array_equal(labels, [1, 1, 0])
    # Both days have identical inputs. Only the first day's second scorable stock lacks a label.
    np.testing.assert_array_equal(design, np.delete(complete, 1, axis=0))
    assert np.any(design[1] != design[2])
    for day in result.forecasts:
        np.testing.assert_allclose([signal.raw for signal in day.signals], design[1:].sum(axis=1))


@pytest.mark.parametrize("algorithm", ("logistic_daily_zscore", "logistic_daily_percentile"))
def test_missing_future_price_does_not_change_other_calibration_scores(
    algorithm: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    calibrate = Mock(wraps=study_fit.CalibrateStudyScores)
    monkeypatch.setattr(study_fit, "CalibrateStudyScores", calibrate)
    candidate = replace(_CANDIDATE, profile="v1", algorithm=algorithm, local_rule="probability")

    def run(*pending_codes: str) -> StudyRun:
        runner = StudyFitRunner(
            _source(pending_codes=pending_codes), TrainingMemoryBudget(_LIMIT), monotonic=lambda: 1.0, cpu_time=lambda: 0.1,
        )
        return runner.run(candidate, (_SPLIT,), _LIMIT, Mock())

    assert run().receipts[0].rows == 240
    complete = calibrate.call_args.args[1]
    assert complete[0] != complete[1]
    assert run("600003").receipts[0].rows == 239
    np.testing.assert_array_equal(calibrate.call_args.args[1], np.delete(complete, 1))
    assert run("600001", "600003").unavailable == "study_calibration_dates_incomplete"
    assert calibrate.call_count == 2


@pytest.mark.parametrize(("day", "reason"), (
    (_SPLIT.fitting[0], "study_required_date_without_model_rows"),
    (_SPLIT.early[0], "study_required_date_without_model_rows"),
    (_SPLIT.calibration[0], "study_calibration_dates_incomplete"),
))
def test_unlabelled_required_day_rejects_before_fitting(day: date, reason: str) -> None:
    source = _source(pending_day=day, pending_codes=("600001", "600003"))
    scorer = Mock(return_value=np.ones(244))
    runner = StudyFitRunner(source, TrainingMemoryBudget(_LIMIT), monotonic=lambda: 1.0, cpu_time=lambda: 0.1, fit=scorer)
    candidate = replace(_CANDIDATE, profile="v1", algorithm="logistic_daily_zscore")
    result = runner.run(candidate, (_SPLIT,), _LIMIT, Mock())
    assert result.unavailable == reason
    scorer.assert_not_called()


def test_missing_training_or_calibration_sessions_cannot_be_silently_dropped() -> None:
    scorer = Mock()
    source = _source(missing_session=_SPLIT.fitting[0])
    unavailable = StudyFitRunner(source, TrainingMemoryBudget(_LIMIT), monotonic=lambda: 1.0, cpu_time=lambda: 0.1, fit=scorer).run(
        _CANDIDATE, (_SPLIT,), _LIMIT, Mock(),
    )
    assert unavailable.unavailable == "study_required_date_without_model_rows"
    scorer.assert_not_called()
    scores = np.ones(244)
    scores[:2] = np.nan
    runner = StudyFitRunner(_source(), TrainingMemoryBudget(_LIMIT), monotonic=lambda: 1.0, cpu_time=lambda: 0.1, fit=Mock(return_value=scores))
    result = runner.run(_CANDIDATE, (_SPLIT,), _LIMIT, Mock())
    assert result.unavailable == "study_calibration_dates_incomplete"
    assert not result.forecasts and not result.receipts


def test_one_day_history_cannot_supply_the_interaction_factor_window() -> None:
    scorer = Mock()
    runner = StudyFitRunner(_source(), TrainingMemoryBudget(_LIMIT), monotonic=lambda: 1.0, cpu_time=lambda: 0.1, fit=scorer)
    candidate = replace(_CANDIDATE, profile="v1", algorithm="logistic_interactions", factors=INTERACTION_FACTORS)
    result = runner.run(candidate, (_SPLIT,), _LIMIT, Mock())
    assert result.unavailable == "study_required_date_without_model_rows"
    scorer.assert_not_called()


@pytest.mark.parametrize("scores", (np.ones(243), np.ones((244, 1)), np.full(244, np.inf), np.ones(244, dtype=np.float32)))
def test_invalid_scorer_output_cannot_shift_evaluation_rows(scores: NDArray[np.float64] | NDArray[np.float32]) -> None:
    runner = StudyFitRunner(_source(), TrainingMemoryBudget(_LIMIT), monotonic=lambda: 1.0, cpu_time=lambda: 0.1, fit=Mock(return_value=scores))
    result = runner.run(_CANDIDATE, (_SPLIT,), _LIMIT, Mock())
    assert result.unavailable == "study_scores_invalid" and not result.forecasts


def test_missing_partition_is_rejected_before_reading_market_rows() -> None:
    source, scorer = _source(), Mock()
    runner = StudyFitRunner(source, TrainingMemoryBudget(_LIMIT), monotonic=lambda: 1.0, cpu_time=lambda: 0.1, fit=scorer)
    for split in (
        replace(_SPLIT, fitting=()), replace(_SPLIT, early=()),
        replace(_SPLIT, calibration=()), replace(_SPLIT, evaluation=()),
    ):
        with pytest.raises(ValueError, match="study_splits_missing"):
            runner.run(_CANDIDATE, (split,), _LIMIT, Mock())
    source.days.assert_not_called()
    scorer.assert_not_called()


def test_untrusted_kronos_never_opens_history_or_invokes_injected_scorer() -> None:
    source, scorer = _source(), Mock()
    candidate = replace(_CANDIDATE, profile="v5", algorithm="kronos_mini", window=61)
    evidence = KronosEvidence("a" * 64, _CALENDAR[64], "b" * 64, 0.1, 1024, 512)
    frozen = FrozenKronosMini(Mock(), "a" * 64, evidence, 64)
    for encoder, reason in (
        (None, "kronos_artifact_missing"),
        (replace(frozen, last_pretraining_day=None), "kronos_cutoff_unverified"),
        (replace(frozen, last_pretraining_day=65), "kronos_cutoff_unverified"),
        (replace(frozen, evidence=cast(KronosEvidence, None)), "kronos_resources_unverified"),
        (replace(frozen, encoder_sha256="b" * 64), "kronos_artifact_untrusted"),
    ):
        local = Mock(spec=LocalKronosMini) if encoder is not None else None
        if local is not None:
            local.load.return_value = encoder
        runner = StudyFitRunner(source, TrainingMemoryBudget(_LIMIT), monotonic=lambda: 1.0, cpu_time=lambda: 0.1, fit=scorer, kronos=local)
        assert runner.run(candidate, (_SPLIT,), _LIMIT, Mock()).unavailable == reason
    source.days.assert_not_called()
    scorer.assert_not_called()


def test_cancelled_or_memory_constrained_fit_releases_the_entire_reservation() -> None:
    budget = TrainingMemoryBudget(_LIMIT)
    scorer = Mock(side_effect=[ResearchCancelledError("research_cancelled"), MemoryError()])
    runner = StudyFitRunner(_source(), budget, monotonic=lambda: 1.0, cpu_time=lambda: 0.1, fit=scorer)
    with pytest.raises(ResearchCancelledError):
        runner.run(_CANDIDATE, (_SPLIT,), _LIMIT, Mock())
    with budget.reserve(_LIMIT, Mock(side_effect=[None])):
        assert scorer.call_count == 1
    result = runner.run(_CANDIDATE, (_SPLIT,), _LIMIT, Mock())
    assert result.unavailable == "study_memory_unavailable" and not result.forecasts
    with budget.reserve(_LIMIT, Mock(side_effect=[None])):
        assert scorer.call_count == 2


def test_v5_workspace_reserves_the_largest_actual_span_and_caps_disjoint_windows() -> None:
    calendar = tuple(_CALENDAR[0] + timedelta(days=i) for i in range(500))
    candidate = replace(_CANDIDATE, profile="v5", algorithm="tcn", window=250, calibration="production")
    split = StudySplit(calendar[:250], calendar[255:275], calendar[280:300], calendar[305:335])
    sparse = replace(split, evaluation=(*split.evaluation[:-1], calendar[450]))
    assert StudySequenceOffsets(calendar, split.dates)[-1] == 334
    assert StudySequenceOffsets(calendar, sparse.dates)[-1] == 333 + 60
    contiguous = StudyWorkspaceBytes(4400, 30, candidate, splits=(split,), calendar=calendar)
    mixed = StudyWorkspaceBytes(4400, 30, candidate, splits=(sparse, split), calendar=calendar)
    assert mixed - contiguous == 4400 * 59 * 6 * 4
    assert mixed < StudyWorkspaceBytes(4400, 30, candidate)
    with pytest.raises(ValueError, match="study_capacity_input_invalid"):
        StudyWorkspaceBytes(4400, 29, candidate, splits=(split,), calendar=calendar)
    with pytest.raises(ValueError, match="study_sequence_dates_invalid"):
        StudySequenceOffsets(calendar, split.dates[::-1])


def test_sequence_windows_check_bits_and_preserve_industry_order_across_skipped_stocks() -> None:
    pytest.importorskip("torch")
    from trader.training.infra.research import study_networks

    days = tuple(_CALENDAR[i] for i in (0, 1, 8, 100))
    writer = study_fit._SequenceWriter(_CALENDAR, days, 2)
    raw = np.random.default_rng(17).standard_normal((2, 160, 6))
    dense = []
    for row, (stock, offset) in enumerate(((0, 0), (1, 0), (0, 1), (1, 8), (0, 8), (0, 100))):
        values = raw[stock, offset:offset + 60].reshape(-1)
        writer.append(_CALENDAR[offset], str(stock), row, tuple(values))
        dense.append(values)
    prefix = np.arange(6 * 5, dtype=np.float32).reshape(6, 5)
    indices = np.array([1, 3, 4, 5], dtype=np.intp)
    rows = study_networks._SequenceRows(
        prefix, np.zeros(6, dtype=np.int8), np.zeros(6, dtype=np.int32), indices, writer.windows,
    )
    reconstructed = rows.context(0, "tcn", None, Mock())
    expected = np.column_stack((prefix, np.asarray(dense, dtype=np.float32)))[indices]
    np.testing.assert_array_equal(reconstructed.view(np.uint32), expected.view(np.uint32))
    assert writer.windows.steps.shape == (2 * (60 + 1 + 7 + 60), 6)
    with pytest.raises(study_algorithms.StudyAlgorithmUnavailableError, match="study_sequence_batch_too_large"):
        writer.windows.batch(prefix, np.zeros(TCN_BATCH_ROWS + 1, dtype=np.intp))

    writer = study_fit._SequenceWriter(_CALENDAR, days[:2], 1)
    writer.append(days[0], "0", 0, (0.0,) * 360)
    with pytest.raises(study_algorithms.StudyAlgorithmUnavailableError, match="study_sequence_evidence_changed"):
        writer.append(days[1], "0", 1, (-0.0,) + (0.0,) * 359)


def test_tomorrow_v5_native_batches_and_transforms_match_full_price_volume_sequences(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pytest.importorskip("torch")
    from trader.training.infra.research import study_networks
    from trader.training.infra.sample_index import TrainingSampleMatrix
    from trader.training.infra.tcn.transforms import FitTcnFeatureTransforms

    source = _source()
    original = source.days.side_effect
    history = tuple(
        HistoryTrainingPoint(day, 100 + i, 10000 + i, 99 + i, 101 + i, 98 + i, 2000 + i)
        for i, day in enumerate(_CALENDAR)
    )

    def days(dates: tuple[date, ...], *, lookback: int) -> Iterator[StudyDay]:
        for day in original(dates, lookback=lookback):
            i = _CALENDAR.index(day.trade_date)
            middle = replace(day.rows[0], code=day.rows[1].code)
            yield replace(day, rows=tuple(
                replace(row, history=(*history[i - 61:i], row.history[-1])) for row in (day.rows[0], middle, day.rows[2])
            ))

    source.days.side_effect = days
    candidate = replace(_CANDIDATE, profile="v5", algorithm="tcn", window=2)
    dense: list[tuple[float, ...]] = []
    for day in days(_SPLIT.dates, lookback=120):
        i = _CALENDAR.index(day.trade_date)
        rows = BuildStudyPopulation(day, candidate, _CALENDAR[i - 61:i], Mock()).rows
        dense.extend(row.features for row in rows if row.features is not None)
    expected = np.asarray(dense, dtype=np.float32)
    np.testing.assert_array_equal(expected[0, 12:], expected[3, 6:-6])
    native = Mock()
    native.return_value.logits.side_effect = lambda batch: np.repeat(batch[:, :1].astype(np.float64), 3, axis=1)
    monkeypatch.setattr(study_networks, "FitMulticlassTcn", native)
    runner = StudyFitRunner(source, TrainingMemoryBudget(_LIMIT), monotonic=lambda: 1.0, cpu_time=lambda: 0.1)
    result = runner.run(candidate, (_SPLIT,), _LIMIT, Mock())
    assert result.unavailable is None and result.receipts[0].rows == 360
    source.days.assert_called_once_with(_SPLIT.dates, lookback=61)
    training, parameters, threads, check = native.call_args.args
    assert parameters.epochs == 18 and threads == 1 and training.features.shape == (6, 366)
    np.testing.assert_array_equal(training.features[:256].view(np.uint32), expected[:6].view(np.uint32))
    batches = [call.args[0] for call in native.return_value.logits.call_args_list]
    assert [len(batch) for batch in batches] == [256, 110]
    np.testing.assert_array_equal(np.vstack(batches).view(np.uint32), expected[12:].view(np.uint32))
    baseline = TrainingSampleMatrix(expected[:6], training.labels)
    np.testing.assert_array_equal(
        FitTcnFeatureTransforms(training, 6, TCN_BATCH_ROWS, check),
        FitTcnFeatureTransforms(baseline, 6, TCN_BATCH_ROWS, check),
    )
