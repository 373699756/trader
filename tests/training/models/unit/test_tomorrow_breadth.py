"""Point-in-time market breadth and the indexed Tomorrow V5 layout."""

from dataclasses import replace
from datetime import date

import numpy as np
import pytest

from scripts.training.models.tomorrow_breadth import AddBreadthColumn, BreadthInteraction
from trader.download.domain.history_revision import HistoryTrainingPoint
from trader.recommendation.domain.market.models import Board
from trader.training.domain.evaluation.history_qualification import HistoryCoverage, HistoryDayQualification
from trader.training.domain.evaluation.study_inputs import StudyDay, StudyHeatPasses, StudySecurity
from trader.training.infra.research.study_algorithms import (
    StudyAlgorithmUnavailableError,
    StudyMatrix,
    StudySequenceWindows,
)

_DAY = date(2025, 3, 27)


def _stock(
    code: str, opening: float | None, close: float | None, previous: float | None, *, eligible: bool = True,
) -> StudySecurity:
    point = HistoryTrainingPoint(
        _DAY, 50, 1_000_000, qfq_open=50, raw_open=opening, raw_close_price=close, raw_preclose=previous,
    )
    return StudySecurity(code, Board.MAIN, (point,), "A", eligible, None, None)


def _day(*stocks: StudySecurity) -> StudyDay:
    size = len(stocks)
    return StudyDay(_DAY, stocks, HistoryDayQualification(_DAY, HistoryCoverage(size, size, size)))


def test_pre_heat_fraction_uses_known_changes_and_raw_returns_in_requested_order() -> None:
    hot = _stock("600003", 102, 110, 100)
    assert not StudyHeatPasses(hot, "B")
    day = _day(
        _stock("600001", 100, 98, 97), _stock("600002", 100, 104, 105), hot,
        _stock("600004", 100, 100, 100), _stock("600005", 100, 103, None),
        _stock("600006", 100, 103, 100, eligible=False),
    )
    # Two of four known changes are positive. A flat day belongs in the denominator.
    codes = ("600002", "600001")
    assert BreadthInteraction(day, codes) == pytest.approx((2.0, -1.0))
    altered = replace(day, rows=tuple(replace(row, tomorrow_return_pct=20.0) for row in day.rows))
    assert BreadthInteraction(altered, codes) == BreadthInteraction(day, codes)
    assert BreadthInteraction(day, ()) == ()
    for invalid in (("600006",), ("600001", "600001"), ("600009",)):
        with pytest.raises(StudyAlgorithmUnavailableError, match="breadth_population_mismatch"):
            BreadthInteraction(day, invalid)


def test_market_zero_is_valid_but_unknown_changes_or_missing_raw_prices_are_not() -> None:
    falling = _stock("600001", 100, 101, 102)
    assert BreadthInteraction(_day(falling), ("600001",)) == (0.0,)
    with pytest.raises(StudyAlgorithmUnavailableError, match="breadth_market_unavailable"):
        BreadthInteraction(_day(_stock("600001", 100, 101, None)), ("600001",))
    for opening, close in ((None, 100), (0, 100), (100, None), (100, 0)):
        with pytest.raises(StudyAlgorithmUnavailableError, match="breadth_raw_bar_unavailable"):
            BreadthInteraction(_day(falling, _stock("600002", opening, close, 100)), ("600002",))


def _matrix() -> StudyMatrix:
    windows = StudySequenceWindows(
        np.arange(62 * 6, dtype=np.float32).reshape(62, 6), np.array([2, 0], dtype=np.int64),
    )
    return StudyMatrix(
        np.arange(12, dtype=np.float32).reshape(2, 6), np.full(2, -1, dtype=np.int8),
        np.full(2, np.nan, dtype=np.float32), np.arange(2, dtype=np.int32),
        np.zeros(2, dtype=np.int32), np.zeros(2, dtype=np.int8), sequences=windows,
    )


def test_single_auxiliary_column_preserves_original_inputs_and_sequence_offsets() -> None:
    original = _matrix()
    values = np.array([1.5, -2.0], dtype=np.float32)
    result = AddBreadthColumn(original, values)
    assert result.factor_names == ("breadth_open_return_pct",)
    assert result.sequences is original.sequences and result.sequences is not None
    assert result.labels is original.labels and result.returns_pct is original.returns_pct
    assert result.dates is original.dates and result.industries is original.industries and result.regimes is original.regimes
    assert result.features.dtype == np.float32 and not result.features.flags.writeable
    batch = result.sequences.batch(result.features, slice(None))
    assert batch.shape == (2, 367)
    np.testing.assert_array_equal(batch[:, :6], original.features)
    np.testing.assert_array_equal(batch[:, 6], values)
    np.testing.assert_array_equal(batch[:, 7:], result.sequences.batch(original.features, slice(None))[:, 6:])
    for invalid in (result, replace(original, sequences=None), replace(original, features=original.features[:, :5])):
        with pytest.raises(StudyAlgorithmUnavailableError, match="breadth_layout_invalid"):
            AddBreadthColumn(invalid, values)


def test_rejects_incomplete_misaligned_or_nonfinite_interaction() -> None:
    for values in (
        np.zeros(1, dtype=np.float32), np.zeros((2, 1), dtype=np.float32),
        np.array([0, np.nan], dtype=np.float32), np.array([0, np.inf], dtype=np.float32),
    ):
        with pytest.raises(StudyAlgorithmUnavailableError, match="breadth_column_invalid"):
            AddBreadthColumn(_matrix(), values)
