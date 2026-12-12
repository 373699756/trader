from __future__ import annotations

import pytest

from tests.helpers.recommendation.scoring_helpers import BOARD_AMOUNT_EXPOSURE_FIXTURE
from trader.recommendation.domain.market.factors import RoundScore
from trader.recommendation.domain.scoring.residualization import (
    TRAINED_HEAD_EXPOSURE_CONTRACT,
    ExposureContract,
    ResidualizeExposure,
)
from trader.recommendation.domain.scoring.utility_scoring import PercentileRanks


def test_percentile_ranks_are_deterministic() -> None:
    values = (0.2, -0.1, 0.4)
    assert PercentileRanks(values) == (0.5, 0.0, 1.0)


def test_percentile_ranks_use_average_ties_and_keep_a_single_sample_neutral() -> None:
    assert PercentileRanks((0.2, 0.2, 0.2)) == (0.5, 0.5, 0.5)
    assert PercentileRanks((0.2,)) == (0.5,)


def test_model_percentiles_preserve_half_up_boundaries_and_ties() -> None:
    scores = PercentileRanks(tuple(range(161)), scale=100.0)
    assert RoundScore(scores[23]) == 14.38
    tied = PercentileRanks(tuple(11 if i == 12 else i for i in range(81)), scale=100.0)
    assert RoundScore(tied[11]) == RoundScore(tied[12]) == 14.38
    assert PercentileRanks((0.2,), scale=100.0) == (50.0,)


def test_residualization_removes_market_and_board_exposure() -> None:
    result = ResidualizeExposure(
        (1.0, 2.0, 3.0, 4.0), ("main", "main", "star", "star"), (10.0, 10.0, 10.0, 10.0),
        contract=BOARD_AMOUNT_EXPOSURE_FIXTURE,
    )
    assert result == pytest.approx((-0.5, 0.5, -0.5, 0.5))


def test_residualization_rejects_invalid_exposure_vectors() -> None:
    with pytest.raises(ValueError, match="same non-empty length"):
        ResidualizeExposure((1.0,), ("main", "star"), (10.0, 10.0), contract=BOARD_AMOUNT_EXPOSURE_FIXTURE)
    with pytest.raises(ValueError, match="amounts positive"):
        ResidualizeExposure((1.0,), ("main",), (0.0,), contract=BOARD_AMOUNT_EXPOSURE_FIXTURE)


def test_v3_residualization_removes_industry_before_board_amount_exposure() -> None:
    values = (1.0, 3.0, 2.0, 8.0, 4.0, 6.0)
    boards = ("main", "main", "main", "star", "star", "star")
    industries = ("bank", "bank", "software", "bank", "software", "software")
    amounts = (10.0, 20.0, 40.0, 15.0, 30.0, 60.0)

    result = ResidualizeExposure(
        values,
        boards,
        amounts,
        industries=industries,
        contract=TRAINED_HEAD_EXPOSURE_CONTRACT,
    )

    assert len(result) == len(values)
    assert sum(result) == pytest.approx(0.0)
    assert sum(
        value for value, industry in zip(result, industries, strict=True) if industry == "bank"
    ) == pytest.approx(0.0)
    assert sum(
        value for value, industry in zip(result, industries, strict=True) if industry == "software"
    ) == pytest.approx(0.0)


def test_v3_residualization_requires_complete_industry_exposure() -> None:
    with pytest.raises(ValueError, match="industries"):
        ResidualizeExposure(
            (1.0, 2.0),
            ("main", "main"),
            (10.0, 20.0),
            industries=("bank", ""),
            contract=TRAINED_HEAD_EXPOSURE_CONTRACT,
        )

    with pytest.raises(ValueError, match="contract order"):
        ExposureContract(("market", "industry", "log_average_amount_20d"))
