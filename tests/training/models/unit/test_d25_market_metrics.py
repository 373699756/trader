"""Only comparable full-seat observations may contribute to paired D25 means."""

from dataclasses import replace
from datetime import date
from typing import cast

import pytest

from scripts.training.models.d25_market_metrics import MarketPairMetrics
from trader.training.domain.evaluation.study_selection import SelectionDay, StudyCount


def _day(index: int, hits: int, mean: float, benchmark: float | None) -> SelectionDay:
    empty = StudyCount(0, 0, 0)
    return SelectionDay(
        trade_date=date(2025, 11, index),
        regime=index % 3 - 1,
        selected=StudyCount(6, hits, 0),
        first_hit=None,
        top_three_hits=None,
        severe_losses=0,
        priced=6,
        mean_return_pct=mean,
        benchmark_pct=benchmark,
        net_excess_pct=() if benchmark is None else tuple(mean - benchmark - cost for cost in (0.2, 0.5, 1.0)),
        missing_features=empty,
        company_vetoes=empty,
        model_unavailable=empty,
        board_limited=empty,
        lower_rank=empty,
        entrants=None,
        replaced=None,
        common_hits=None,
        common_control_hits=None,
        rank_ic=None,
        ndcg=None,
        recall20=None,
        recall50=None,
        turnover=None,
        seat_probability=None,
    )


def test_paired_costs_keep_priced_days_separate_from_complete_benchmarks() -> None:
    control = (_day(1, 1, 0, 0.2), _day(2, 4, 2, None), _day(3, 1, 5, None))
    trial = (_day(1, 3, 1, 0.2), _day(2, 3, 3, None), replace(control[2], priced=5))
    report = MarketPairMetrics(control, trial)
    total = cast(dict[str, object], report["overall"])
    assert (total["settled_days"], total["priced_days"], total["benchmark_days"], total["excess_days"]) == (3, 2, 1, 1)
    assert (total["control_hits"], total["candidate_hits"]) == (6, 7)
    assert (total["candidate_wins"], total["ties"], total["candidate_losses"]) == (1, 1, 1)
    costs = cast(list[dict[str, float]], total["costs"])
    assert [cost["cost_bps"] for cost in costs] == [20, 50, 100]
    assert [cost["control_mean_net_pct"] for cost in costs] == pytest.approx([0.8, 0.5, 0])
    assert [cost["candidate_mean_net_pct"] for cost in costs] == pytest.approx([1.8, 1.5, 1])
    assert costs[0]["control_mean_excess_pct"] == pytest.approx(-0.4)
    assert costs[0]["candidate_mean_excess_pct"] == pytest.approx(0.6)
    regimes = cast(dict[str, dict[str, object]], report["regimes"])
    assert regimes["-1"]["priced_days"] == 0
    assert regimes["0"]["candidate_wins"] == 1
    assert regimes["1"]["excess_days"] == 0
    unavailable = cast(list[dict[str, object]], regimes["1"]["costs"])
    assert all(cost["candidate_mean_excess_pct"] is None for cost in unavailable)


def test_one_sided_pending_or_vacant_days_do_not_count_as_zero_returns() -> None:
    first, second = _day(1, 2, 1, None), _day(2, 1, 0, None)
    pending = replace(first, selected=StudyCount(6, 2, 1), priced=5)
    vacant = replace(second, selected=StudyCount(5, 1, 0), priced=5)
    total = cast(dict[str, object], MarketPairMetrics((pending, second), (first, vacant))["overall"])
    assert total["days"] == 2
    assert total["settled_days"] == total["priced_days"] == total["ties"] == 0
    unavailable = cast(list[dict[str, object]], total["costs"])
    assert all(cost["control_mean_net_pct"] is None for cost in unavailable)


def test_market_pair_requires_the_same_dates_regimes_and_benchmark() -> None:
    day = _day(1, 2, 1, None)
    for changed in (replace(day, regime=1), _day(2, 2, 1, None), _day(1, 2, 1, 0.0)):
        with pytest.raises(ValueError, match="d25_market_pair_mismatch"):
            MarketPairMetrics((day,), (changed,))
