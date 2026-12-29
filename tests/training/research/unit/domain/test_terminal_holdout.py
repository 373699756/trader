from __future__ import annotations

import math
from dataclasses import replace
from datetime import date, timedelta

import pytest

from tests.helpers.training.research.registrations import CandidateRegistrationFixture
from trader.recommendation.domain.market.factors import RoundScore
from trader.recommendation.domain.scoring.profile_identity import ScoringProfileId
from trader.training.domain.evaluation.selection_experiment import (
    SELECTION_RESEARCH_IDENTITY,
    ProductionSelectionEvidence,
)
from trader.training.domain.evaluation.terminal_holdout import (
    EvaluateTerminalHoldout,
    TerminalDecision,
    TerminalHoldoutEvaluation,
    TerminalHoldoutRow,
    TerminalStrategy,
    ValidateTerminalRow,
)


def _rows(count: int = 200, *, positive: bool = True) -> tuple[TerminalHoldoutRow, ...]:
    rows: list[TerminalHoldoutRow] = []
    for index in range(count):
        day = date(2025, 1, 1) + timedelta(days=index)
        for stock in range(20):
            exit_price = 10_100 + stock if positive else 9920
            selected = stock in {(index + offset) % 20 for offset in range(6)}
            rows.append(
                TerminalHoldoutRow(
                    trade_date=day,
                    code=("600", "300", "688")[stock % 3] + f"{stock:03d}",
                    board=("main", "chinext", "star")[stock % 3],
                    industry=f"industry-{stock % 10}",
                    market_state=("up", "down", "sideways")[index % 3],
                    volatility_state=("low", "high")[index % 2],
                    liquidity_state=("high", "low")[index % 2],
                    ranking_score=(50.0 + stock) / 100.0 * 100.0, local_score=50.0 + stock,
                    target_probability=(50.0 + stock) / 100.0,
                    entry_price=10_000.0,
                    exit_prices=(float(exit_price),),
                    benchmark_returns=(0.0,),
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


def _rotating_evaluation(*, volatile: bool = False) -> TerminalHoldoutEvaluation:
    rows: list[TerminalHoldoutRow] = []
    for index, row in enumerate(_rows()):
        day, stock = divmod(index, 20)
        rank = (stock - day) % 20
        level = (440 if day < 100 else -360) if volatile else 90
        probability = (100 - rank) / 100
        rows.append(replace(
            row,
            target_probability=probability,
            ranking_score=100 * probability,
            local_score=100.0 - rank,
            exit_prices=(float(10_020 + level - rank),),
            decision=TerminalDecision(
                True, True, ProductionSelectionEvidence(True, (100 - (rank - 6) % 20) / 100, None),
                False, True, True, True,
            ),
            baseline_selected=6 <= rank < 12,
        ))
    return TerminalHoldoutEvaluation(
        "tomorrow", "score_tomorrow_historical_candidate", "a" * 64, "b" * 64, tuple(rows), profile_id="v2",
    )


def _production_evaluation() -> TerminalHoldoutEvaluation:
    evaluation = _rotating_evaluation()
    # Balance the 2,010 bp sum in the last, unselected stock on each day.
    rows = tuple(
        replace(row, exit_prices=(8081.0,)) if row.target_probability == 0.81 else row
        for row in evaluation.rows
    )
    return replace(
        evaluation, rows=rows, research_identity=SELECTION_RESEARCH_IDENTITY,
        registration=CandidateRegistrationFixture(), action_threshold=78.0,
    )


def test_higher_six_slot_return_cannot_offset_worse_order_of_the_top_six() -> None:
    evaluation = _production_evaluation()
    registration = evaluation.registration
    assert registration is not None
    control_model = replace(registration.control_components[0], model_hash="d" * 64, training_hash="e" * 64)
    registration = replace(registration, control_components=(control_model,))
    rows = []
    for index, row in enumerate(evaluation.rows):
        day, stock = divmod(index, 20)
        rank = (stock - day) % 20
        candidate_rank = 5 - rank if rank < 6 else rank if rank < 8 else 27 - rank
        control_rank = 11 - rank if rank in (5, 6) else rank
        probability = (100 - candidate_rank) / 100
        assert row.decision is not None
        control = replace(row.decision.control, target_probability=(100 - control_rank) / 100)
        rows.append(replace(
            row,
            target_probability=probability,
            ranking_score=100 * probability,
            decision=replace(row.decision, control=control),
            baseline_selected=control_rank < 6,
        ))
    report = EvaluateTerminalHoldout(replace(evaluation, rows=tuple(rows), registration=registration))
    metrics = report.metrics
    assert metrics.paired_net_increments == pytest.approx((1 / 60_000,) * 3)
    assert metrics.rank_ic == pytest.approx(0.5172932330827068)
    assert metrics.baseline_rank_ic == pytest.approx(0.9984962406015038)
    assert metrics.ndcg_at_6 == pytest.approx(0.9993998255794891)
    assert metrics.baseline_ndcg_at_6 == pytest.approx(0.9999468261493325)
    assert metrics.top_bottom_quintile_spread == pytest.approx(0.0006)
    assert metrics.baseline_top_bottom_quintile_spread == pytest.approx(0.05185)
    assert report.status == "historical_rejected"
    assert report.failure_reasons == ("ndcg_at_6_not_improved",)
    with pytest.raises(ValueError, match="ndcg_at_6_not_improved"):
        replace(report, status="historical_validated", failure_reasons=())

    # Reorder just the six seats. The other two metrics still trail the control.
    ordered_rows = tuple(
        replace(row, ranking_score=original.ranking_score, target_probability=original.target_probability)
        if row.selected else row
        for row, original in zip(rows, evaluation.rows, strict=True)
    )
    validated = EvaluateTerminalHoldout(replace(evaluation, rows=ordered_rows, registration=registration))
    improved = validated.metrics
    assert validated.status == "historical_validated"
    assert improved.ndcg_at_6 == pytest.approx(1.0)
    assert improved.rank_ic is not None and metrics.baseline_rank_ic is not None
    assert improved.rank_ic < metrics.baseline_rank_ic
    assert improved.top_bottom_quintile_spread is not None and metrics.baseline_top_bottom_quintile_spread is not None
    assert improved.top_bottom_quintile_spread < metrics.baseline_top_bottom_quintile_spread
    with pytest.raises(ValueError, match="ndcg_at_6_not_improved"):
        replace(validated, metrics=replace(improved, ndcg_at_6=metrics.baseline_ndcg_at_6))
    with pytest.raises(ValueError, match="rank_ic_not_positive"):
        replace(validated, metrics=replace(improved, rank_ic=0.0))
    with pytest.raises(ValueError, match="quintile_spread_not_positive"):
        replace(validated, metrics=replace(improved, top_bottom_quintile_spread=0.0))


def test_one_missing_control_prediction_cannot_shrink_the_comparison_population() -> None:
    evaluation = _production_evaluation()
    rows = list(evaluation.rows)
    last = rows[-1]
    assert last.decision is not None and not last.baseline_selected
    missing = replace(last.decision.control, target_probability=None, eligible=False)
    rows[-1] = replace(last, decision=replace(last.decision, control=missing))
    report = EvaluateTerminalHoldout(replace(evaluation, rows=tuple(rows)))
    assert report.metrics.ndcg_at_6 == pytest.approx(1.0)
    assert report.metrics.baseline_ndcg_at_6 is None
    assert report.status == "historical_data_insufficient"
    assert report.failure_reasons == ("ndcg_at_6_comparison_missing",)


def test_top_six_uses_both_raw_probabilities_when_percentages_collide() -> None:
    evaluation = _production_evaluation()
    high, low = 0.3201026729146284, 0.32010267291462835
    assert high > low and high * 100 == low * 100
    rows = []
    for row in evaluation.rows:
        assert row.decision is not None
        control = replace(row.decision.control, target_probability=high if row.baseline_selected else low)
        rows.append(replace(
            row,
            target_probability=high if row.selected else low,
            ranking_score=100 * low,
            decision=replace(row.decision, control=control),
        ))
    report = EvaluateTerminalHoldout(replace(evaluation, rows=tuple(rows)))
    assert report.metrics.ndcg_at_6 == pytest.approx(0.9997676483920124)
    assert report.metrics.baseline_ndcg_at_6 == pytest.approx(0.9968077670810137)
    assert report.metrics.rank_ic is report.metrics.baseline_rank_ic is None
    assert report.status == "historical_rejected"
    assert "ndcg_at_6_not_improved" not in report.failure_reasons
    independent = EvaluateTerminalHoldout(replace(_rotating_evaluation(), rows=tuple(rows)))
    assert independent.metrics.ndcg_at_6 == pytest.approx(0.946669, abs=0.000001)
    assert independent.metrics.baseline_ndcg_at_6 is None


def test_d25_v3_compares_both_event_rankings_even_with_constant_probabilities() -> None:
    evaluation = _production_evaluation()
    registration = CandidateRegistrationFixture("v3", strategy="d25")
    event_hash = registration.candidate_components[0].model_hash
    control_hash = "d" * 64
    control_model = replace(registration.control_components[0], model_hash=control_hash, training_hash="e" * 64)
    rows = []
    for index, row in enumerate(evaluation.rows):
        day, stock = divmod(index, 20)
        rank = (stock - day) % 20
        raw = 19.0 - rank
        baseline_raw = 19.0 - (rank - 6) % 20
        assert row.decision is not None
        control = ProductionSelectionEvidence(
            True,
            0.5,
            RoundScore(100 * baseline_raw / 19),
            control_hash,
            baseline_raw,
        )
        rows.append(replace(
            row,
            target_probability=0.5,
            event_rank_model_hash=event_hash,
            event_rank_raw=raw,
            ranking_score=RoundScore(100 * raw / 19),
            decision=replace(row.decision, control=control),
            exit_prices=row.exit_prices * 4,
            benchmark_returns=row.benchmark_returns * 4,
        ))
    report = EvaluateTerminalHoldout(replace(
        evaluation,
        strategy="d25",
        profile_id="v3",
        rows=tuple(rows),
        registration=replace(registration, control_components=(control_model,)),
        event_rank_model_hash=event_hash,
    ))
    assert report.status == "historical_validated"
    assert report.metrics.ndcg_at_6 == pytest.approx(1.0)
    assert report.metrics.baseline_ndcg_at_6 is not None and report.metrics.baseline_ndcg_at_6 < 1.0
    assert report.metrics.rank_ic == pytest.approx(1.0)
    assert report.metrics.baseline_rank_ic is not None and report.metrics.baseline_rank_ic < 0.0


def test_positive_paired_increment_cannot_offset_negative_market_lower_bounds() -> None:
    report = EvaluateTerminalHoldout(_rotating_evaluation(volatile=True))
    assert report.metrics.mean_net_excess_returns[:2] == pytest.approx((0.00375, 0.00075))
    assert report.metrics.bootstrap_lower_bounds[:2] == pytest.approx((0.0006, 0.0006))
    assert report.status == "historical_rejected"
    assert report.failure_reasons == ("net_excess_lower_bound_not_positive",)
    assert report.metrics.net_excess_lower_bounds[:2] == pytest.approx((-0.00825, -0.01125))


def test_only_admission_costs_require_strictly_positive_lower_bounds() -> None:
    evaluation = _rotating_evaluation()
    rows = tuple(replace(row, exit_prices=(row.exit_prices[0] - 30,)) for row in evaluation.rows)
    report = EvaluateTerminalHoldout(replace(evaluation, rows=rows))
    assert report.status == "historical_validated"
    assert report.metrics.selected_rows == report.metrics.baseline_selected_rows == 1200
    assert report.metrics.net_excess_lower_bounds[2] == pytest.approx(-0.00225)
    assert report.metrics.maximum_drawdowns[2] > 0.0
    means = report.metrics.mean_net_excess_returns
    for changes, reason in (
        ({"selected_rows": 0}, "actual selection"),
        ({"mean_net_excess_returns": (means[0], means[0], means[2])}, "cost scenarios"),
        ({"baseline_mean_net_excess_returns": means}, "paired increment"),
    ):
        with pytest.raises(ValueError, match=reason):
            replace(report, metrics=replace(report.metrics, **changes))
    for bounds in ((None, 0.01, None), (0.01, None, None), (0.0, 0.01, None), (0.01, 0.0, None)):
        for metrics in (
            replace(report.metrics, net_excess_lower_bounds=bounds),
            replace(report.metrics, bootstrap_lower_bounds=bounds),
        ):
            with pytest.raises(ValueError, match="lower bound"):
                replace(report, metrics=metrics)


def test_terminal_same_seats_use_one_price_path_and_no_paired_increment() -> None:
    evaluation = _rotating_evaluation()
    rows = tuple(replace(row, baseline_selected=row.selected) for row in evaluation.rows)
    report = EvaluateTerminalHoldout(replace(evaluation, rows=rows))
    assert report.status == "historical_rejected"
    with pytest.raises(ValueError, match="daily benchmark"):
        EvaluateTerminalHoldout(replace(evaluation, rows=(replace(rows[0], benchmark_returns=(0.01,)), *rows[1:])))
    assert report.metrics.paired_net_increments == (0.0, 0.0, 0.0)
    assert report.metrics.bootstrap_lower_bounds == (0.0, 0.0, 0.0)


def test_costs_apply_once_to_the_same_realized_excess_and_cannot_rescue_a_loss() -> None:
    evaluation = _rotating_evaluation()
    rows = tuple(
        replace(row, exit_prices=(row.exit_prices[0] + 35,), benchmark_returns=(0.01,))
        for row in evaluation.rows
    )
    report = EvaluateTerminalHoldout(replace(evaluation, rows=rows))
    assert report.status == "historical_rejected"
    assert report.metrics.net_excess_lower_bounds == pytest.approx((0.00225, -0.00075, -0.00575))
    assert report.metrics.paired_net_increments == pytest.approx((0.0006,) * 3)


def test_d25_uses_all_four_prices_and_matching_benchmarks_for_both_sides() -> None:
    evaluation = _rotating_evaluation()
    rows = tuple(
        replace(
            row, ranking_score=row.local_score,
            exit_prices=tuple(row.exit_prices[0] + delta for delta in (-80, 20, 120, -290)),
            benchmark_returns=(0.0, 0.01, 0.02, 0.03),
        )
        for row in evaluation.rows
    )
    report = EvaluateTerminalHoldout(replace(
        evaluation, rows=rows, strategy="d25", profile_id="v1", research_identity="score_d25_historical_candidate",
    ))
    assert report.status == "historical_rejected"
    assert report.metrics.horizon_mean_net_excess_returns == pytest.approx((0.00075,) * 3 + (-0.05025,))
    assert report.metrics.mean_net_excess_returns == pytest.approx((-0.012, -0.015, -0.020))
    assert report.metrics.paired_net_increments == pytest.approx((0.0006,) * 3)
    with pytest.raises(ValueError, match="D25 horizons"):
        replace(report, metrics=replace(report.metrics, horizon_mean_net_excess_returns=(0.01,) * 4))


def test_drawdown_at_the_robust_cost_blocks_admission_even_if_the_primary_cost_is_safe() -> None:
    evaluation = _rotating_evaluation()
    rows = tuple(
        replace(row, exit_prices=(10020.0 + (10 if row.selected else 40 if row.baseline_selected else 0),))
        if index < 200 else row
        for index, row in enumerate(evaluation.rows)
    )
    report = EvaluateTerminalHoldout(replace(evaluation, rows=rows))
    assert report.metrics.maximum_drawdowns[:2] == pytest.approx((0.0, 0.02))
    assert report.metrics.baseline_maximum_drawdowns[:2] == (0.0, 0.0)
    assert report.failure_reasons == ("maximum_drawdown_worse_50bp",)
    with pytest.raises(ValueError, match="maximum_drawdown_worse_50bp"):
        replace(report, status="historical_validated", failure_reasons=())


def test_production_decision_replays_both_sides_before_accepting_declared_membership() -> None:
    evaluation = _production_evaluation()
    first = evaluation.rows[0]
    baseline = evaluation.rows[6]
    assert first.decision is not None
    with pytest.raises(ValueError, match="risk or capacity"):
        EvaluateTerminalHoldout(replace(evaluation, rows=(replace(first, baseline_capacity=0.0), *evaluation.rows[1:])))
    with pytest.raises(ValueError, match="equal-weight population"):
        EvaluateTerminalHoldout(replace(evaluation, rows=_rotating_evaluation().rows))
    with pytest.raises(ValueError, match="production research identity"):
        EvaluateTerminalHoldout(replace(evaluation, research_identity="score_tomorrow_historical_candidate"))
    for row in (
        replace(first, local_score=77.99), replace(first, capacity=0.0, baseline_capacity=0.0),
        replace(first, decision=replace(first.decision, candidate_eligible=False)),
        replace(first, decision=replace(first.decision, action_eligible=False)),
        replace(first, decision=replace(first.decision, risk_eligible=False)),
        replace(first, decision=replace(first.decision, capacity_sufficient=False)),
        replace(first, decision=replace(first.decision, local_hard_veto=True)),
        replace(first, selected=False),
    ):
        with pytest.raises(ValueError, match="candidate selection"):
            EvaluateTerminalHoldout(replace(evaluation, rows=(row, *evaluation.rows[1:])))
    with pytest.raises(ValueError, match="baseline selection"):
        EvaluateTerminalHoldout(replace(evaluation, rows=(*evaluation.rows[:6], replace(baseline, local_score=0.0), *evaluation.rows[7:])))
    with pytest.raises(ValueError, match="configured action threshold"):
        EvaluateTerminalHoldout(replace(evaluation, action_threshold=None))
    # One low local score per day leaves a vacant seat. Rank seven never enters.
    rows = tuple(
        replace(row, local_score=77.99, selected=False) if row.target_probability == 1.0
        else replace(row, local_score=78.0)
        for row in evaluation.rows
    )
    report = EvaluateTerminalHoldout(replace(evaluation, rows=rows))
    assert report.metrics.selected_rows == 1_000
    assert report.metrics.baseline_selected_rows == 1_200
    assert report.metrics.mean_net_excess_returns[0] == pytest.approx(sum(range(85, 90)) / 60_000)
    with pytest.raises(ValueError, match="candidate selection"):
        EvaluateTerminalHoldout(replace(evaluation, rows=rows, action_threshold=78.01))


@pytest.mark.parametrize("side", ["candidate", "control"])
@pytest.mark.parametrize("profile", ["v2", "v3"])
def test_d25_registered_population_cannot_collapse_distinct_model_outputs_into_an_artificial_tie(
    side: str, profile: ScoringProfileId,
) -> None:
    registration = CandidateRegistrationFixture(profile, strategy="d25")
    event_hash = registration.candidate_components[0].model_hash if profile == "v3" else None
    rows = tuple(
        replace(
            row, local_score=90.0, selected=True, baseline_selected=True,
            exit_prices=(10_100.0,) * 4, benchmark_returns=(0.01,) * 4, ranking_score=100.0 * index,
            event_rank_model_hash=event_hash,
            event_rank_raw=float(index - 1) if event_hash else None,
            target_probability=0.5 if event_hash else row.target_probability,
            decision=TerminalDecision(
                True, True, ProductionSelectionEvidence(
                    True,
                    0.5 if event_hash else row.target_probability,
                    100.0 * index,
                    event_hash,
                    float(index - 1) if event_hash else None,
                ),
                False, True, True, True,
            ),
        )
        for index, row in enumerate(_rows(1)[:2])
    )
    evaluation = TerminalHoldoutEvaluation(
        "d25", SELECTION_RESEARCH_IDENTITY, "a" * 64, "b" * 64, rows, profile_id=profile,
        registration=registration, action_threshold=76.0, event_rank_model_hash=event_hash,
    )
    assert EvaluateTerminalHoldout(evaluation).status == "historical_data_insufficient"
    first, second = rows
    assert first.decision is not None
    if side == "control":
        control = replace(first.decision.control, ranking_score=100.0)
        first = replace(first, decision=replace(first.decision, control=control))
    else:
        first = replace(first, ranking_score=100.0)
    expected = "full daily LambdaRank population" if event_hash else "full daily probability population"
    with pytest.raises(ValueError, match=expected):
        EvaluateTerminalHoldout(replace(evaluation, rows=(first, second)))


def test_turnover_failure_names_even_a_single_additional_trade() -> None:
    evaluation = _rotating_evaluation()
    rows = list(evaluation.rows)
    rows[1] = replace(rows[1], selected=False)
    rows[15] = replace(rows[15], selected=True)
    report = EvaluateTerminalHoldout(replace(evaluation, rows=tuple(rows)))
    assert report.metrics.turnover - report.metrics.baseline_turnover == pytest.approx(1 / (199 * 6))
    assert "turnover_increased" in report.failure_reasons


def test_terminal_severe_loss_is_checked_even_when_mean_mae_improves() -> None:
    evaluation = _rotating_evaluation()
    rows = []
    for row in evaluation.rows:
        mae = -1.5 if row.target_probability == 1.0 else -0.01 if row.selected else -0.3
        rows.append(replace(row, mae_atr20=mae, baseline_mae_atr20=mae))
    with pytest.raises(ValueError, match="candidate severe-loss"):
        EvaluateTerminalHoldout(replace(evaluation, rows=tuple(rows)))
    fixed = tuple(
        replace(row, severe_loss=row.mae_atr20 <= -1.5, baseline_severe_loss=row.baseline_mae_atr20 <= -1.5)
        for row in rows
    )
    report = EvaluateTerminalHoldout(replace(evaluation, rows=fixed))
    assert report.status == "historical_rejected"
    assert report.failure_reasons == ("severe_loss_rate_worse",)
    assert report.metrics.severe_loss_rate == pytest.approx(1 / 6)
    assert report.metrics.baseline_severe_loss_rate == 0


@pytest.mark.parametrize(("strategy", "threshold"), [("tomorrow", -1.5), ("d25", -2.5)])
def test_terminal_mae_boundary_is_inclusive_on_both_sides(strategy: TerminalStrategy, threshold: float) -> None:
    first = _rows(1)[0]
    count = 4 if strategy == "d25" else 1
    for mae in (math.nextafter(threshold, -math.inf), threshold, math.nextafter(threshold, 0.0)):
        severe = mae <= threshold
        row = replace(
            first,
            mae_atr20=mae,
            baseline_mae_atr20=mae,
            severe_loss=severe,
            baseline_severe_loss=severe,
            exit_prices=(10120.0,) * count,
            benchmark_returns=(0.0,) * count,
        )
        evaluation = TerminalHoldoutEvaluation(
            strategy, f"score_{strategy}_historical_candidate", "a" * 64, "b" * 64, (row,), profile_id="v2",
        )
        assert EvaluateTerminalHoldout(evaluation).status == "historical_data_insufficient"
        with pytest.raises(ValueError, match="candidate severe-loss"):
            EvaluateTerminalHoldout(replace(evaluation, rows=(replace(row, severe_loss=not severe),)))
        with pytest.raises(ValueError, match="baseline severe-loss"):
            EvaluateTerminalHoldout(replace(evaluation, rows=(replace(row, baseline_severe_loss=not severe),)))


def test_rotating_six_same_board_seats_cannot_pass_by_pooled_board_share() -> None:
    evaluation = _rotating_evaluation()
    rows = []
    for index, row in enumerate(evaluation.rows):
        stock = index % 20
        board, prefix = ("main", "600") if stock < 6 else ("chinext", "300") if stock < 12 else ("star", "688")
        rows.append(replace(row, board=board, code=f"{prefix}{stock:03d}"))
    assert sum(row.selected and row.board == "star" for row in rows) / 1200 == 0.4
    with pytest.raises(ValueError, match="candidate board"):
        EvaluateTerminalHoldout(replace(evaluation, rows=tuple(rows)))


def test_registered_main_board_population_cannot_declare_three_boards() -> None:
    evaluation = _production_evaluation()
    rows = tuple(replace(row, code="600" + row.code[3:]) for row in evaluation.rows)
    with pytest.raises(ValueError, match="board"):
        ValidateTerminalRow("tomorrow", "v2", rows[1])
    with pytest.raises(ValueError, match="board"):
        EvaluateTerminalHoldout(replace(evaluation, rows=rows))


@pytest.mark.parametrize(("identity", "limit"), [("score_tomorrow_historical_candidate", 3), (SELECTION_RESEARCH_IDENTITY, 4)])
def test_both_portfolios_respect_their_daily_board_and_industry_limits(identity: str, limit: int) -> None:
    evaluation = _production_evaluation() if identity == SELECTION_RESEARCH_IDENTITY else _rotating_evaluation()
    rows = list(evaluation.rows)
    # On the last day, rotate the first six selected and the next six control rows independently.
    for side, offset in (("candidate", 0), ("baseline", 6)):
        positions = [-20 + (199 + offset + slot) % 20 for slot in range(6)]
        for slot, position in enumerate(positions):
            rows[position] = replace(
                rows[position],
                code=("600" if slot < limit else "688") + rows[position].code[3:],
                board="main" if slot < limit else "star",
                industry="bank" if slot < 2 or limit == 4 else f"industry-{slot}",
            )
        invalid = rows.copy()
        changed = invalid[positions[limit]]
        invalid[positions[limit]] = replace(changed, board="main", code="600" + changed.code[3:])
        with pytest.raises(ValueError, match=f"{side} board"):
            EvaluateTerminalHoldout(replace(evaluation, rows=tuple(invalid)))
        if limit == 3:
            invalid = rows.copy()
            invalid[positions[2]] = replace(invalid[positions[2]], industry="bank")
            with pytest.raises(ValueError, match=f"{side} industry"):
                EvaluateTerminalHoldout(replace(evaluation, rows=tuple(invalid)))
    assert EvaluateTerminalHoldout(replace(evaluation, rows=tuple(rows))).status == "historical_validated"


def test_only_independent_review_keeps_the_additional_pooled_board_gate() -> None:
    evaluation = _production_evaluation()

    def main_board_seats(row: TerminalHoldoutRow) -> TerminalHoldoutRow:
        assert row.decision is not None
        return replace(
            row,
            selected=row.target_probability >= 0.98,
            baseline_selected=0.92 <= row.target_probability <= 0.94,
            code="600" + row.code[3:] if row.selected or row.baseline_selected else row.code,
            board="main" if row.selected or row.baseline_selected else row.board,
            decision=replace(
                row.decision, candidate_eligible=row.target_probability >= 0.98,
                control=replace(row.decision.control, eligible=0.92 <= row.target_probability <= 0.94),
            ),
        )

    rows = tuple(main_board_seats(row) for row in evaluation.rows)
    independent = EvaluateTerminalHoldout(replace(_rotating_evaluation(), rows=rows))
    current = EvaluateTerminalHoldout(replace(evaluation, rows=rows, research_identity=SELECTION_RESEARCH_IDENTITY))
    assert current.metrics.maximum_board_fraction == independent.metrics.maximum_board_fraction == 1.0
    assert independent.failure_reasons == ("board_concentration",)
    assert current.status == "historical_validated"
    with pytest.raises(ValueError, match="research identity"):
        EvaluateTerminalHoldout(replace(evaluation, rows=rows, research_identity="unknown"))


def test_terminal_counts_empty_slots_as_cash_without_filling_them() -> None:
    evaluation = _rotating_evaluation()
    short = tuple(
        replace(row, selected=False, baseline_selected=False) if row.target_probability in {0.95, 0.89} else row
        for row in evaluation.rows
    )
    assert EvaluateTerminalHoldout(replace(evaluation, rows=short[:-20])).status == "historical_data_insufficient"
    report = EvaluateTerminalHoldout(replace(evaluation, rows=short))
    assert report.metrics.selected_rows == report.metrics.baseline_selected_rows == 1000
    assert report.metrics.net_excess_lower_bounds[0] == pytest.approx(sum(range(86, 91)) / 60_000)


def test_terminal_holdout_validates_positive_candidate_against_local_baseline() -> None:
    report = EvaluateTerminalHoldout(
        TerminalHoldoutEvaluation(
            strategy="tomorrow",
            profile_id="v2",
            research_identity="score_tomorrow_historical_candidate",
            parent_hash="a" * 64,
            candidate_hash="b" * 64,
            rows=_rotating_evaluation().rows,
        )
    )

    assert report.status == "historical_validated"
    assert report.metrics.evaluated_trade_dates == 200
    assert report.metrics.mean_net_excess_returns[0] > 0
    with pytest.raises(ValueError, match="turnover_increased"):
        replace(report, metrics=replace(report.metrics, turnover=report.metrics.baseline_turnover + 0.001))
    assert report.production_authority is False
    assert len(report.content_hash) == 64


@pytest.mark.parametrize("profile", ["v3", "v5"])
def test_model_ranking_metrics_use_target_probability_when_local_order_is_reversed(profile: ScoringProfileId) -> None:
    rows = tuple(replace(row, local_score=100.0 - row.local_score) for row in _rows())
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
    if strategy == "d25":
        row = replace(row, exit_prices=row.exit_prices * 4, benchmark_returns=(0.0,) * 4)
    ValidateTerminalRow(strategy, "v1", row)
    with pytest.raises(ValueError, match="local-score profile ranking mismatch"):
        ValidateTerminalRow(strategy, "v1", replace(row, ranking_score=99.0))


@pytest.mark.parametrize("profile", ["v2", "v3", "v5"])
def test_d25_model_percentile_can_differ_from_local_score(profile: ScoringProfileId) -> None:
    row = replace(
        _rows(1)[0], ranking_score=99.0, event_rank_model_hash="a" * 64 if profile == "v3" else None,
        exit_prices=(10100.0,) * 4, benchmark_returns=(0.0,) * 4,
    )
    ValidateTerminalRow("d25", profile, row)
    with pytest.raises(ValueError, match="rounded to two decimals"):
        ValidateTerminalRow("d25", profile, replace(row, ranking_score=98.999))


@pytest.mark.parametrize("profile", ["v2", "v5"])
def test_terminal_d25_probability_order_is_checked_within_each_day(profile: ScoringProfileId) -> None:
    first, second = _rows(1)[:2]
    rows = tuple(
        replace(row, exit_prices=row.exit_prices * 4, benchmark_returns=(0.0,) * 4)
        for row in (first, second, replace(first, trade_date=first.trade_date + timedelta(days=1), ranking_score=90.0))
    )
    evaluation = TerminalHoldoutEvaluation("d25", "d25_research", "b" * 64, "c" * 64, rows, profile_id=profile)
    assert EvaluateTerminalHoldout(evaluation).status == "historical_data_insufficient"
    for probability in (0.50, 0.49):
        mismatched = replace(rows[1], target_probability=probability)
        with pytest.raises(ValueError, match="daily probability order"):
            EvaluateTerminalHoldout(replace(evaluation, rows=(rows[0], mismatched, rows[2])))


def test_terminal_v3_refuses_a_return_rank_even_with_a_valid_percentile() -> None:
    row = replace(
        _rows(1)[0], ranking_score=98.0, event_rank_model_hash="a" * 64,
        exit_prices=(10100.0,) * 4, benchmark_returns=(0.0,) * 4,
    )
    with pytest.raises(ValueError, match="registered event LambdaRank"):
        EvaluateTerminalHoldout(TerminalHoldoutEvaluation(
            "d25", "d25_research", "b" * 64, "c" * 64, (row,), profile_id="v3", event_rank_model_hash="d" * 64,
        ))


@pytest.mark.parametrize("profile", ["v2", "v3", "v5"])
def test_tomorrow_ranking_keeps_the_raw_probability(profile: ScoringProfileId) -> None:
    probability = 0.753421
    row = replace(_rows(1)[0], target_probability=probability, ranking_score=100.0 * probability)
    ValidateTerminalRow("tomorrow", profile, row)
    with pytest.raises(ValueError, match="unrounded target probability"):
        ValidateTerminalRow("tomorrow", profile, replace(row, ranking_score=75.34))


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
    assert report.metrics.maximum_drawdowns == pytest.approx((0.0, 0.0, 0.0))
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
