"""Exercise the bounded study runner with synthetic market bars and an injected scorer."""

from collections.abc import Callable, Iterator
from dataclasses import replace
from datetime import date, timedelta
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
from trader.training.domain.evaluation.study_schedule import INTERACTION_FACTORS, StudyCandidate, StudySplit
from trader.training.infra.memory_admission import TrainingMemoryBudget
from trader.training.infra.research.study_algorithms import FrozenKronosMini, StudyMatrix
from trader.training.infra.research.study_fit import StudyFitRunner
from trader.training.infra.research.study_history import StudyHistory
from trader.training.infra.research.study_kronos import LocalKronosMini

_CALENDAR = tuple(date(2024, 1, 1) + timedelta(days=i) for i in range(206))
_SPLIT = StudySplit(_CALENDAR[65:67], _CALENDAR[72:74], _CALENDAR[79:199], _CALENDAR[204:])
_CANDIDATE = StudyCandidate("v2", PredictionTarget(Strategy.TOMORROW, 500), "lightgbm", 750, (), "isotonic")
_LIMIT = 1024 * 1024


def _source(*, missing_session: date | None = None) -> Mock:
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
            rows = (
                StudySecurity("600001", Board.MAIN, (bar,), "first", True, hit, None),
                StudySecurity("600002", Board.MAIN, (replace(bar, raw_volume=None),), "first", True, 8, None),
                StudySecurity("600003", Board.MAIN, (bar,), "other", True, -2, None),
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
    runner = StudyFitRunner(_source(), TrainingMemoryBudget(_LIMIT), monotonic=lambda: 1.0, cpu_time=lambda: 0.1, fit=_blind_scores)
    result = runner.run(_CANDIDATE, (_SPLIT,), _LIMIT, Mock())
    assert result.unavailable is None
    receipt, = result.receipts
    assert (receipt.training_rows, receipt.early_rows, receipt.rows) == (4, 4, 240)
    assert receipt.timings is not None and receipt.timings.cpu_seconds == receipt.timings.scoring_seconds == 0
    first, second = result.forecasts
    assert first.missing_factors == second.missing_factors == ("600002",)
    assert first.eligible == ("600001", "600002", "600003")
    assert first.outcomes[0].hit is None and first.outcomes[0].return_pct is None
    assert [(signal.code, signal.probability) for signal in first.signals] == [("600001", 0.5), ("600003", 0.0)]
    assert [(signal.code, signal.probability) for signal in second.signals] == [("600003", 0.75)]
    assert second.outcomes[0].hit is True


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
        (replace(frozen, evidence=None), "kronos_resources_unverified"),
        (replace(frozen, artifact_digest="b" * 64), "kronos_artifact_untrusted"),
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
