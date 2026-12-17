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
from trader.training.domain.evaluation.study_schedule import INTERACTION_FACTORS, StudyCandidate, StudySplit
from trader.training.infra.memory_admission import TrainingMemoryBudget
from trader.training.infra.research import study_algorithms, study_fit
from trader.training.infra.research.study_algorithms import FrozenKronosMini, IndustryFitCollector, StudyMatrix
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
        assert lookback == 120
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


def test_blind_scoring_uses_only_calibration_outcomes_and_preserves_code_positions() -> None:
    source = _source(pending_day=_SPLIT.evaluation[0], pending_codes=("600001", "600002", "600003"))
    runner = StudyFitRunner(source, TrainingMemoryBudget(_LIMIT), monotonic=lambda: 1.0, cpu_time=lambda: 0.1, fit=_blind_scores)
    result = runner.run(_CANDIDATE, (_SPLIT,), _LIMIT, Mock())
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
