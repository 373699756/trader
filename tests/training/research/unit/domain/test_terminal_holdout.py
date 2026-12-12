from __future__ import annotations

from dataclasses import replace
from datetime import date, timedelta

import pytest
from trader.recommendation.domain.scoring.profile_identity import ScoringProfileId

from trader.training.domain.evaluation.terminal_holdout import (
    EvaluateTerminalHoldout,
    TerminalHoldoutEvaluation,
    TerminalHoldoutRow,
    TerminalStrategy,
    ValidateTerminalRanking,
)


def _rows(count: int = 200, *, positive: bool = True) -> tuple[TerminalHoldoutRow, ...]:
    rows: list[TerminalHoldoutRow] = []
    for index in range(count):
        day = date(2025, 1, 1) + timedelta(days=index)
        for stock in range(20):
            actual = (0.008 + stock / 10000) if positive else -0.01
            selected = stock in {(index + offset) % 20 for offset in range(6)}
            rows.append(
                TerminalHoldoutRow(
                    trade_date=day,
                    code=f"60{stock:04d}",
                    board=("main", "chinext", "star")[stock % 3],
                    industry=f"industry-{stock % 10}",
                    market_state=("up", "down", "sideways")[index % 3],
                    volatility_state=("low", "high")[index % 2],
                    liquidity_state=("high", "low")[index % 2],
                    predicted_net_excess_return=actual,
                    ranking_score=(50.0 + stock) / 100.0 * 100.0, local_score=50.0 + stock,
                    target_probability=(50.0 + stock) / 100.0,
                    actual_net_excess_returns=(actual, actual - 0.003, actual - 0.008),
                    baseline_net_excess_returns=(0.0, -0.003, -0.008),
                    selected=selected,
                    baseline_selected=selected,
                    severe_loss=False,
                    baseline_severe_loss=False,
                    mae_atr20=-0.3,
                    baseline_mae_atr20=-0.3,
                    exit_untradable=False,
                    baseline_exit_untradable=False,
                    capacity=1_000_000.0,
                    baseline_capacity=1_000_000.0,
                    point_in_time_parity=True,
                ),
            )
    return tuple(rows)


def test_terminal_holdout_validates_positive_candidate_against_local_baseline() -> None:
    report = EvaluateTerminalHoldout(
        TerminalHoldoutEvaluation(
            strategy="tomorrow",
            profile_id="v2",
            research_identity="score_tomorrow_historical_candidate",
            parent_hash="a" * 64,
            candidate_hash="b" * 64,
            rows=_rows(),
        )
    )

    assert report.status == "historical_validated"
    assert report.metrics.evaluated_trade_dates == 200
    assert report.metrics.mean_net_excess_returns[0] > 0
    assert report.production_authority is False
    assert len(report.content_hash) == 64


@pytest.mark.parametrize("profile", ["v3", "v5"])
def test_model_ranking_metrics_use_target_probability_instead_of_utility(profile: ScoringProfileId) -> None:
    rows = tuple(replace(row, predicted_net_excess_return=-row.predicted_net_excess_return) for row in _rows())
    report = EvaluateTerminalHoldout(TerminalHoldoutEvaluation(
        "tomorrow", "score_tomorrow_historical_candidate", "a" * 64, "b" * 64, rows, profile_id=profile,
    ))
    assert report.metrics.rank_ic == pytest.approx(1.0)
    assert report.metrics.ndcg_at_6 == pytest.approx(1.0)
    assert report.metrics.top_bottom_quintile_spread is not None
    assert report.metrics.top_bottom_quintile_spread > 0


@pytest.mark.parametrize("strategy", ["tomorrow", "d25"])
def test_v1_requires_the_local_score_even_when_probability_disagrees(strategy: TerminalStrategy) -> None:
    row = replace(_rows(1)[0], target_probability=0.99)
    ValidateTerminalRanking(strategy, "v1", row)
    with pytest.raises(ValueError, match="local-score profile ranking mismatch"):
        ValidateTerminalRanking(strategy, "v1", replace(row, ranking_score=99.0))


@pytest.mark.parametrize("profile", ["v2", "v3", "v5"])
def test_d25_model_percentile_can_differ_from_local_score(profile: ScoringProfileId) -> None:
    row = replace(_rows(1)[0], ranking_score=99.0, event_rank_model_hash="a" * 64 if profile == "v3" else None)
    ValidateTerminalRanking("d25", profile, row)
    with pytest.raises(ValueError, match="rounded to two decimals"):
        ValidateTerminalRanking("d25", profile, replace(row, ranking_score=98.999))


@pytest.mark.parametrize("profile", ["v2", "v5"])
def test_terminal_d25_probability_order_is_checked_within_each_day(profile: ScoringProfileId) -> None:
    first, second = _rows(1)[:2]
    rows = tuple(
        replace(row, horizon_net_excess_returns=(0.01,) * 4, baseline_horizon_net_excess_returns=(0.0,) * 4)
        for row in (first, second, replace(first, trade_date=first.trade_date + timedelta(days=1), ranking_score=90.0))
    )
    evaluation = TerminalHoldoutEvaluation("d25", "d25_research", "b" * 64, "c" * 64, rows, profile_id=profile)
    assert EvaluateTerminalHoldout(evaluation).status == "historical_data_insufficient"
    for probability in (0.50, 0.49):
        mismatched = replace(rows[1], target_probability=probability)
        with pytest.raises(ValueError, match="daily probability order"):
            EvaluateTerminalHoldout(replace(evaluation, rows=(rows[0], mismatched, rows[2])))


def test_terminal_v3_refuses_a_return_rank_even_with_a_valid_percentile() -> None:
    row = replace(_rows(1)[0], ranking_score=98.0, event_rank_model_hash="a" * 64)
    with pytest.raises(ValueError, match="registered event LambdaRank"):
        EvaluateTerminalHoldout(TerminalHoldoutEvaluation(
            "d25", "d25_research", "b" * 64, "c" * 64, (row,), profile_id="v3", event_rank_model_hash="d" * 64,
        ))


@pytest.mark.parametrize("profile", ["v2", "v3", "v5"])
def test_tomorrow_ranking_keeps_the_raw_probability(profile: ScoringProfileId) -> None:
    probability = 0.753421
    row = replace(_rows(1)[0], target_probability=probability, ranking_score=100.0 * probability)
    ValidateTerminalRanking("tomorrow", profile, row)
    with pytest.raises(ValueError, match="unrounded target probability"):
        ValidateTerminalRanking("tomorrow", profile, replace(row, ranking_score=75.34))


@pytest.mark.parametrize("score", [float("nan"), float("inf"), -0.01, 100.01])
def test_terminal_ranking_scores_require_finite_range(score: float) -> None:
    with pytest.raises(ValueError, match="ranking score must be within"):
        replace(_rows(1)[0], ranking_score=score)


def test_terminal_holdout_does_not_open_when_parent_is_rejected() -> None:
    report = EvaluateTerminalHoldout(
        TerminalHoldoutEvaluation(
            strategy="tomorrow",
            profile_id=None,
            research_identity="score_tomorrow_historical_candidate",
            parent_hash="a" * 64,
            candidate_hash="b" * 64,
            rows=_rows(),
            parent_status="historical_rejected",
            parent_failure_reasons=("candidate_rejected",),
        )
    )

    assert report.status == "historical_rejected"
    assert report.profile_id is None
    assert report.terminal_holdout_opened is False
    assert report.failure_reasons == ("candidate_rejected",)


def test_a_ready_terminal_evaluation_cannot_run_without_a_scoring_profile() -> None:
    with pytest.raises(ValueError, match="profile"):
        EvaluateTerminalHoldout(TerminalHoldoutEvaluation(
            "tomorrow", "score_tomorrow_historical_candidate", "a" * 64, "b" * 64,
            _rows(), profile_id=None,
        ))


def test_terminal_holdout_requires_point_in_time_parity() -> None:
    rows = list(_rows())
    rows[0] = replace(rows[0], point_in_time_parity=False)
    with pytest.raises(ValueError, match="point-in-time"):
        EvaluateTerminalHoldout(
            TerminalHoldoutEvaluation(
                strategy="tomorrow",
                profile_id="v2",
                research_identity="score_tomorrow_historical_candidate",
                parent_hash="a" * 64,
                candidate_hash="b" * 64,
                rows=tuple(rows),
            )
        )


def test_terminal_holdout_reports_data_insufficient_when_a_preregistered_state_is_missing() -> None:
    rows = tuple(replace(row, market_state="up") for row in _rows())
    report = EvaluateTerminalHoldout(
        TerminalHoldoutEvaluation(
            strategy="tomorrow",
            profile_id="v2",
            research_identity="score_tomorrow_historical_candidate",
            parent_hash="a" * 64,
            candidate_hash="b" * 64,
            rows=rows,
        )
    )

    assert report.status == "historical_data_insufficient"
    assert "state_sample_below_40" in report.failure_reasons


def test_terminal_holdout_reports_unified_top6_risk_execution_and_capacity_metrics() -> None:
    report = EvaluateTerminalHoldout(
        TerminalHoldoutEvaluation(
            strategy="tomorrow",
            profile_id="v2",
            research_identity="score_tomorrow_historical_candidate",
            parent_hash="a" * 64,
            candidate_hash="b" * 64,
            rows=_rows(),
        )
    )

    assert report.metrics.ndcg_at_6 == pytest.approx(1.0)
    assert report.metrics.win_rate == pytest.approx(1.0)
    assert report.metrics.maximum_drawdown == pytest.approx(0.0)
    assert report.metrics.mean_mae_atr20 == pytest.approx(-0.3)
    assert report.metrics.exit_untradable_rate == pytest.approx(0.0)
    assert report.metrics.capacity == pytest.approx(6_000_000.0)


def test_terminal_holdout_rejects_worse_mae_exit_tradability_and_capacity() -> None:
    rows = tuple(
        replace(row, mae_atr20=-0.5, exit_untradable=True, capacity=500_000.0) if row.selected else row
        for row in _rows()
    )
    report = EvaluateTerminalHoldout(
        TerminalHoldoutEvaluation(
            strategy="tomorrow",
            profile_id="v2",
            research_identity="score_tomorrow_historical_candidate",
            parent_hash="a" * 64,
            candidate_hash="b" * 64,
            rows=rows,
        )
    )

    assert report.status == "historical_rejected"
    assert "capacity_below_production_baseline" in report.failure_reasons
    assert "mae_atr20_worse" in report.failure_reasons
    assert "exit_untradable_rate_worse" in report.failure_reasons


def test_terminal_holdout_rejects_a_second_terminal_open() -> None:
    report = EvaluateTerminalHoldout(
        TerminalHoldoutEvaluation(
            strategy="tomorrow",
            profile_id="v2",
            research_identity="score_tomorrow_historical_candidate",
            parent_hash="a" * 64,
            candidate_hash="b" * 64,
            rows=(),
            terminal_holdout_already_opened=True,
        )
    )

    assert report.terminal_holdout_opened is False
    assert report.status == "historical_rejected"
    assert report.failure_reasons == ("terminal_holdout_already_opened",)
