from __future__ import annotations

from dataclasses import replace
from datetime import date, timedelta
from decimal import Decimal

import pytest

from tests.helpers.training.research.registrations import CandidateRegistrationFixture
from trader.recommendation.domain.market.factors import AverageRankPercentiles, RoundScore
from trader.recommendation.domain.outcomes.prediction_target import EvaluatePredictionTarget
from trader.recommendation.domain.outcomes.target_outcome import TargetOutcome
from trader.recommendation.domain.scoring.profile_identity import ScoringProfileId
from trader.training.domain.evaluation.baseline import MeasureSeatTurnover
from trader.training.domain.evaluation.point_in_time_dataset import PointInTimeDateSplit
from trader.training.domain.evaluation.selection_experiment import (
    EvaluatePairedSelectionExperiment,
    PairedSelectionRow,
    PairedSelectionSpecification,
    ProductionSelectionEvidence,
    SelectionEvidenceTarget,
    SelectionStrategy,
    SelectionTargetEvidence,
    TomorrowAblationModels,
    TomorrowAblationPredictions,
)


def _split() -> PointInTimeDateSplit:
    return PointInTimeDateSplit(
        (date(2025, 1, 2),),
        (date(2025, 2, 3),),
        (date(2025, 3, 3),),
        tuple(date(2025, 4, 1) + timedelta(days=index) for index in range(5)),
        (date(2026, 1, 5),),
        tuple(date(2026, 1, 6) + timedelta(days=index) for index in range(5)),
        tuple(date(2026, 1, 12) + timedelta(days=index) for index in range(200)),
    )


def _specification(strategy: SelectionStrategy = "tomorrow", *, profile_id: ScoringProfileId = "v2") -> PairedSelectionSpecification:
    return PairedSelectionSpecification(
        strategy=strategy,
        dataset_hash="a" * 64,
        dataset_manifest_hash="f" * 64,
        candidate_recall_hash="b" * 64,
        profile_model_id=f"{strategy}_{profile_id}_event",
        profile_model_hash="c" * 64,
        tomorrow_ablation=(
            TomorrowAblationModels("pooled_ridge", "d" * 64, "pooled_lightgbm", "e" * 64)
            if strategy == "tomorrow" else None
        ),
        research_dates=(date(2026, 1, 5),),
        predefined_exit_identity="close_at_first_target_or_t5",
        profile_id=profile_id,
        date_split=_split(),
        partition="confirmation",
        configuration_hash="2" * 64,
        cost_reference_hash="3" * 64,
        bootstrap_master_seed=20261022,
        registration=CandidateRegistrationFixture(profile_id, strategy=strategy),
        production_action_threshold=78 if strategy == "tomorrow" else 76,
    )


def _target(target: SelectionEvidenceTarget, value: float) -> SelectionTargetEvidence:
    return SelectionTargetEvidence(
        target=target,
        tomorrow_ablation=TomorrowAblationPredictions(value, value + 0.001, value + 0.002) if target == "t1" else None,
        actual_pre_cost_excess_return=value,
        exit_untradable=False,
    )


_CODES = ("000000", "000001", "000002", "300003", "300004", "300005", "688006", "688007", "688008")


def _production(
    strategy: SelectionStrategy, profile_id: ScoringProfileId, score: float, *, position: int = 0,
) -> ProductionSelectionEvidence:
    if strategy == "tomorrow":
        return ProductionSelectionEvidence(True, score / 100, None)
    rank = 100 - position * 12.5 if profile_id != "v1" else None
    if profile_id == "v3":
        return ProductionSelectionEvidence(True, score / 100, rank, "c" * 64, score)
    return ProductionSelectionEvidence(True, score / 100, rank)


def _rows(strategy: SelectionStrategy = "tomorrow", profile_id: ScoringProfileId = "v2") -> tuple[PairedSelectionRow, ...]:
    rows: list[PairedSelectionRow] = []
    for index in range(9):
        evidence = (
            (_target("t1", 0.018 - index / 1000),)
            if strategy == "tomorrow"
            else (
                _target("t2", 0.016 - index / 1000),
                _target("t3", 0.017 - index / 1000),
                _target("t4", 0.018 - index / 1000),
                _target("t5", 0.019 - index / 1000),
                _target("predefined_exit", 0.015 - index / 1000),
            )
        )
        rows.append(
            PairedSelectionRow(
                trade_date=date(2026, 1, 5),
                code=_CODES[index],
                board=("main", "chinext", "star")[index // 3],
                industry=f"industry-{index}",
                parent_row_hash=f"{index + 1:x}" * 64,
                rule_score=float(100 - index),
                estimated_round_trip_cost=0.002,
                risk_eligible=True,
                action_eligible=True,
                capacity_sufficient=index != 0,
                execution_capacity=1_000_000.0,
                severe_loss=False,
                mae_atr20=-0.2,
                target_evidence=evidence,
                point_in_time_parity=True,
                local_hard_veto=False,
                profile_production=_production(strategy, profile_id, float(100 - index), position=index),
                control_production=_production(strategy, profile_id, float(100 - index), position=index),
            )
        )
    return tuple(rows)


def test_paired_order_includes_ineligible_and_vetoed_predictions_before_selecting_seats() -> None:
    rows = _rows()
    example = (*rows[:7], replace(rows[7], local_hard_veto=True, profile_production=ProductionSelectionEvidence(
        True, 1.0, None,
    )), replace(rows[8], control_production=ProductionSelectionEvidence(False, 1.0, None)))
    report = EvaluatePairedSelectionExperiment(_specification(), example)
    arms = {r.variant.arm: r for r in report.results}
    for name in ("production_chain", "production_control"):
        assert arms[name].days[0].fixed_codes == _CODES[:6]
        metrics = arms[name].metrics
        assert metrics.ndcg_at_6 is not None and metrics.ndcg_at_6 < 1
        assert metrics.rank_ic is not None and metrics.rank_ic < 1


@pytest.mark.parametrize("gap", ("unscored", "no_positive_gain"))
def test_paired_order_never_drops_an_incomplete_or_zero_ideal_day(gap: str) -> None:
    rows = _rows()
    dates = (date(2025, 12, 31), rows[0].trade_date)
    plan = replace(_specification(), date_split=replace(_split(), confirmation_dates=dates), research_dates=dates)
    extra = tuple(replace(row, trade_date=dates[0]) for row in rows)
    if gap == "unscored":
        extra = (*extra[:-1], replace(extra[-1], control_production=ProductionSelectionEvidence(False, None, None)))
    else:
        # At +10 bp before costs, the ideal is zero after the registered 20 bp cost.
        extra = tuple(replace(row, target_evidence=(_target("t1", 0.001),)) for row in extra)
    report = EvaluatePairedSelectionExperiment(plan, extra + rows)
    metrics = {r.variant.arm: r.metrics for r in report.results}
    assert metrics["production_control"].ndcg_at_6 is None
    assert metrics["production_control"].rank_ic is None
    assert metrics["production_chain"].ndcg_at_6 == (1 if gap == "unscored" else None)


@pytest.mark.parametrize("profile_id", ("v2", "v3", "v5"))
def test_production_replay_distinguishes_near_probabilities_at_board_limit(profile_id: ScoringProfileId) -> None:
    lower, higher = 0.32010267291462835, 0.3201026729146284
    assert lower < higher and lower * 100 == higher * 100
    probabilities = (0.9, 0.8, 0.7, lower, higher)
    rows = tuple(
        replace(
            row, board="main", code="600" + row.code[-3:],
            profile_production=ProductionSelectionEvidence(True, value, None),
            control_production=ProductionSelectionEvidence(True, lower if value == higher else value, None),
        )
        for row, value in zip(_rows("tomorrow", profile_id)[1:6], probabilities, strict=True)
    )
    report = EvaluatePairedSelectionExperiment(_specification("tomorrow", profile_id=profile_id), rows)
    fixed = {result.variant.arm: result.days[0].fixed_codes for result in report.results}
    assert fixed["production_chain"] == ("600001", "600002", "600003", "600005")
    assert fixed["production_control"] == ("600001", "600002", "600003", "600004")
    rank_ics = {result.variant.arm: result.metrics.rank_ic for result in report.results}
    assert rank_ics["production_chain"] == pytest.approx(0.9)
    assert rank_ics["production_control"] == pytest.approx(0.95 ** 0.5)


@pytest.mark.parametrize("profile_id", ["v1", "v2", "v3", "v5"])
@pytest.mark.parametrize("strategy", ["tomorrow", "d25"])
def test_production_control_and_chain_use_the_profile_ranking_and_local_gates_without_refilling(profile_id: ScoringProfileId, strategy: SelectionStrategy) -> None:
    rows = tuple(
        replace(
            row, rule_score=float(95 - index) if index < 8 else 10.0,
            profile_production=_production(strategy, profile_id, float(90 + index), position=8 - index),
            control_production=_production(strategy, profile_id, float(100 - (index + 3) % 9), position=(index + 3) % 9),
            local_hard_veto=index == 7,
            capacity_sufficient=index != 0, risk_eligible=index != 7, action_eligible=index != 4,
        )
        for index, row in enumerate(_rows(strategy, profile_id))
    )
    report = EvaluatePairedSelectionExperiment(_specification(strategy, profile_id=profile_id), rows)
    target = "tomorrow" if strategy == "tomorrow" else "mean_t2_t5"
    control = next(result for result in report.results if result.variant.arm == "production_control" and result.variant.target == target)
    production = next(result for result in report.results if result.variant.arm == "production_chain" and result.variant.target == target)
    if strategy == "tomorrow" and profile_id != "v1":
        assert control.days[0].fixed_codes == ("688006", "688008", "000000", "000001", "000002", "300003")
        assert control.days[0].selected_codes == ("688006", "000001", "000002", "300003")
        assert production.days[0].fixed_codes == ("688008", "688006", "300005", "300004", "300003", "000002")
        assert production.days[0].selected_codes == ("688006", "300005", "300003", "000002")
    elif profile_id != "v1":
        assert control.days[0].fixed_codes == ("688006", "688007", "688008", "000000", "000001", "000002")
        assert control.days[0].selected_codes == ("688006", "000001", "000002")
        assert production.days[0].fixed_codes == ("688008", "688007", "688006", "300005", "300004", "300003")
        assert production.days[0].selected_codes == ("688006", "300005", "300003")
    else:
        for result in (control, production):
            assert result.days[0].fixed_codes == tuple(_CODES[index] for index in range(6))
            assert result.days[0].selected_codes == ("000001", "000002", "300003", "300005")
            assert "688006" not in result.days[0].selected_codes
    ablation = next(result for result in report.results if result.variant.arm == "rule_only" and result.variant.target == target and result.variant.selection_mode == "fixed_score_top6")
    assert ablation.days[0].fixed_codes == tuple(_CODES[index] for index in range(6))
    assert "688008" not in control.days[0].selected_codes and "688008" not in production.days[0].selected_codes


@pytest.mark.parametrize("profile_id", ["v1", "v2", "v3", "v5"])
@pytest.mark.parametrize("strategy", ["tomorrow", "d25"])
@pytest.mark.parametrize("below_threshold,selected", [(0.005, True), (0.006, False)])
def test_every_production_profile_uses_half_up_local_action_threshold(profile_id: ScoringProfileId, strategy: SelectionStrategy, below_threshold: float, selected: bool) -> None:
    specification = _specification(strategy, profile_id=profile_id)
    threshold = specification.production_action_threshold
    rows = tuple(
        replace(
            row, rule_score=threshold - (below_threshold if index == 0 else 1),
            capacity_sufficient=True,
        )
        for index, row in enumerate(_rows(strategy, profile_id))
    )
    report = EvaluatePairedSelectionExperiment(specification, rows)
    for result in report.results:
        if result.variant.arm in {"production_control", "production_chain"}:
            assert len(result.days[0].fixed_codes) == 6
            assert result.days[0].selected_codes == (("000000",) if selected else ())


@pytest.mark.parametrize("profile_id", ["v1", "v2", "v3", "v5"])
def test_tomorrow_production_requires_real_probability_but_not_positive_utility(profile_id: ScoringProfileId) -> None:
    probabilities = (0.750041, 0.750049, 0.60, 0.50, 0.40, 0.0, 0.99, None, 1.0)
    local_scores = (90.005, 90.014, 89.0, 88.0, 87.0, 86.0, 99.0, 99.0, 99.0)
    rows = tuple(
        replace(
            row,
            rule_score=local_scores[index],
            profile_production=ProductionSelectionEvidence(index != 6, p, None),
            control_production=ProductionSelectionEvidence(index != 6, p, None),
            target_evidence=(_target("t1", -0.01),),
            local_hard_veto=index == 8,
            capacity_sufficient=True,
        )
        for index, (row, p) in enumerate(zip(_rows("tomorrow", profile_id), probabilities, strict=True))
    )
    report = EvaluatePairedSelectionExperiment(_specification(profile_id=profile_id), rows)
    first_two = ("000000", "000001") if profile_id == "v1" else ("000001", "000000")
    for result in report.results:
        if result.variant.arm in {"production_control", "production_chain"}:
            assert result.days[0].fixed_codes == (*first_two, "000002", "300003", "300004", "300005")
            assert result.days[0].selected_codes == result.days[0].fixed_codes
        elif result.variant.arm == "rule_model_gate" and result.variant.selection_mode == "model_gate_then_fixed_top6":
            assert result.days[0].fixed_codes == ()


@pytest.mark.parametrize("profile_id", ["v1", "v2", "v3", "v5"])
def test_tomorrow_b_to_c_changes_only_v1_seats_on_the_same_synthetic_day(profile_id: ScoringProfileId) -> None:
    # Isolated B fixture: probabilities increase with code, while local scores decrease.
    next_closes = (106, 105, 101, 101, 101, 107, 103, 103, 95)
    specification = _specification(profile_id=profile_id)
    assert specification.registration is not None
    rows = tuple(
        replace(
            row, capacity_sufficient=True, profile_production=_production("tomorrow", profile_id, index * 10.0),
            control_production=_production("tomorrow", profile_id, index * 10.0),
            severe_loss=index == 8, mae_atr20=-1.5 if index == 8 else -0.2,
            target_evidence=(replace(row.target_evidence[0], actual_pre_cost_excess_return=next_closes[index] / 100 - 1.01),),
        ) for index, row in enumerate(_rows("tomorrow", profile_id))
    )
    b_codes = tuple(row.code for row in reversed(rows[3:]))
    production = EvaluatePairedSelectionExperiment(specification, rows).results[1]
    c_codes = production.days[0].selected_codes
    hits = {
        row.code for row, close in zip(rows, next_closes, strict=True)
        if EvaluatePredictionTarget(
            specification.registration.prediction_target, Decimal(100), (Decimal(close),),
        ) is TargetOutcome.HIT
    }
    assert len(hits.intersection(b_codes)) == 1
    assert sum(row.severe_loss for row in rows if row.code in b_codes) == 1
    if profile_id == "v1":
        assert c_codes == tuple(row.code for row in rows[:6])
        assert set(c_codes) - set(b_codes) == {row.code for row in rows[:3]}
        assert set(b_codes) - set(c_codes) == {row.code for row in rows[6:]}
        assert len(hits.intersection(c_codes)) == 3
        assert production.metrics.severe_loss_rate == 0.0
    else:
        assert c_codes == b_codes
        assert production.metrics.severe_loss_rate == pytest.approx(1 / 6)


@pytest.mark.parametrize("profile_id", ["v1", "v2", "v3", "v5"])
def test_d25_b_to_c_recovers_synthetic_coverage_and_seats_before_cost_stress(profile_id: ScoringProfileId) -> None:
    # B covers stocks 1..8, and the former return screen leaves 1..5. C receives all nine.
    inputs = _rows("d25", profile_id)
    signal = tuple(8 - i for i in range(9))
    probabilities = tuple(0.5 if profile_id == "v3" else value / 10 for value in signal)
    b_percentiles = AverageRankPercentiles(signal[1:], scale=100.0)
    c_percentiles = AverageRankPercentiles(signal, scale=100.0)
    rows = []
    for index, row in enumerate(inputs):
        prediction = ProductionSelectionEvidence(
            True, probabilities[index], None if profile_id == "v1" else RoundScore(c_percentiles[index]),
            "c" * 64 if profile_id == "v3" else None,
            float(signal[index]) if profile_id == "v3" else None,
        )
        rows.append(replace(row, capacity_sufficient=True, profile_production=prediction, control_production=prediction))
    specification = _specification("d25", profile_id=profile_id)
    assert specification.registration is not None
    production = EvaluatePairedSelectionExperiment(specification, tuple(rows)).results[1]
    day = production.days[0]
    assert production.metrics.population_rows == 9
    assert tuple(row.profile_production.target_probability for row in rows[1:]) == probabilities[1:]
    if profile_id != "v1":
        assert rows[1].profile_production.ranking_score != RoundScore(b_percentiles[0])
    b_codes = tuple(row.code for row in rows[1:6])
    assert day.fixed_codes == day.selected_codes == (rows[0].code, *b_codes)
    # The benchmark lost 60 bp on each horizon. The label uses the stock's own mean close gain.
    hits = set()
    for row in rows:
        closes = tuple(
            Decimal(100) * (Decimal("0.994") + Decimal(str(outcome.actual_pre_cost_excess_return)))
            for outcome in row.target_evidence if outcome.target != "predefined_exit"
        )
        label = EvaluatePredictionTarget(specification.registration.prediction_target, Decimal(100), closes)
        if label is TargetOutcome.HIT:
            hits.add(row.code)
    assert (len(hits.intersection(b_codes)), len(hits.intersection(day.selected_codes))) == (1, 2)
    for cost, actual in zip((0.002, 0.005, 0.01), day.six_slot_net_excess_returns, strict=True):
        baseline = sum(0.0175 - index / 1000 - cost for index in range(1, 6)) / 6
        assert actual - baseline == pytest.approx((0.0175 - cost) / 6)


@pytest.mark.parametrize("strategy", ["tomorrow", "d25"])
def test_v1_probability_swaps_do_not_break_local_ties_or_fill_missing_predictions(strategy: SelectionStrategy) -> None:
    rows = tuple(
        replace(
            row, capacity_sufficient=True, rule_score=90.001 if index == 0 else 90.004,
            profile_production=ProductionSelectionEvidence(True, None if index == 2 else index / 8, None),
            control_production=ProductionSelectionEvidence(True, None if index == 2 else 1 - index / 8, None),
        ) for index, row in enumerate(_rows(strategy, "v1"))
    )
    paired = EvaluatePairedSelectionExperiment(_specification(strategy, profile_id="v1"), rows).results[:2]
    for result in paired:
        assert result.days[0].selected_codes == ("000000", "000001", "300003", "300004", "300005", "688006")


@pytest.mark.parametrize("profile_id", ["v1", "v2", "v3", "v5"])
def test_d25_production_does_not_screen_on_returns_or_costs_across_research_exits(profile_id: ScoringProfileId) -> None:
    rows = tuple(
        replace(
            row,
            estimated_round_trip_cost=0.05,
            capacity_sufficient=True,
            target_evidence=tuple(replace(
                evidence,
                actual_pre_cost_excess_return=0.03 if evidence.target == "predefined_exit" else -0.02,
            ) for evidence in row.target_evidence),
            local_hard_veto=index == 1,
        )
        for index, row in enumerate(_rows("d25", profile_id))
    )
    report = EvaluatePairedSelectionExperiment(_specification("d25", profile_id=profile_id), rows)
    production = tuple(result for result in report.results if result.variant.arm in {"production_control", "production_chain"})
    assert len(production) == 8
    assert all(result.days[0].fixed_codes == tuple(_CODES[index] for index in range(6)) for result in production)
    assert all(result.days[0].selected_codes == ("000000", "000002", "300003", "300004", "300005") for result in production)
    assert len({result.days[0].six_slot_net_excess_returns for result in production}) > 1


@pytest.mark.parametrize(
    "profile_id,evidence",
    (
        ("v1", ProductionSelectionEvidence(True, 0.75, 80.0)),
        ("v2", ProductionSelectionEvidence(True, 0.75, None)),
        ("v3", ProductionSelectionEvidence(True, 0.75, None)),
        ("v5", ProductionSelectionEvidence(True, None, 80.0)),
    ),
)
def test_d25_refuses_incomplete_or_wrong_profile_production_evidence(
    profile_id: ScoringProfileId, evidence: ProductionSelectionEvidence,
) -> None:
    first, *rest = _rows("d25", profile_id)
    with pytest.raises(ValueError, match="D25 production evidence must match"):
        EvaluatePairedSelectionExperiment(
            _specification("d25", profile_id=profile_id), (replace(first, profile_production=evidence), *rest),
        )


@pytest.mark.parametrize("arm", ["candidate", "control"])
def test_d25_v3_rejects_an_unregistered_event_rank_for_either_arm(arm: str) -> None:
    first, *rest = _rows("d25", "v3")
    wrong = replace(first.profile_production, event_rank_model_hash="9" * 64)
    first = replace(first, profile_production=wrong) if arm == "candidate" else replace(first, control_production=wrong)
    with pytest.raises(ValueError, match="registered event LambdaRank"):
        EvaluatePairedSelectionExperiment(_specification("d25", profile_id="v3"), (first, *rest))


@pytest.mark.parametrize("profile_id", ["v2", "v5"])
@pytest.mark.parametrize("arm", ["candidate", "control"])
def test_d25_rejects_probability_percentiles_in_reversed_order(profile_id: ScoringProfileId, arm: str) -> None:
    first, *rest = _rows("d25", profile_id)
    wrong = replace(first.profile_production, ranking_score=0.0)
    first = replace(first, profile_production=wrong) if arm == "candidate" else replace(first, control_production=wrong)
    with pytest.raises(ValueError, match="full daily probability population"):
        EvaluatePairedSelectionExperiment(_specification("d25", profile_id=profile_id), (first, *rest))


@pytest.mark.parametrize("profile_id", ("v2", "v3", "v5"))
@pytest.mark.parametrize("arm", ("profile_production", "control_production"))
def test_full_population_refuses_fabricated_ties_on_either_side(profile_id: ScoringProfileId, arm: str) -> None:
    spec = _specification("d25", profile_id=profile_id)
    rows = tuple(
        replace(
            row, capacity_sufficient=True, code=("600", "300", "688")[index % 3] + f"{index:03d}",
            board=("main", "chinext", "star")[index % 3],
            profile_production=_production("d25", profile_id, 50.0 + index, position=8 - index),
            control_production=_production("d25", profile_id, 50.0 + index, position=8 - index),
        )
        for index, row in enumerate(_rows("d25", profile_id))
    )
    correct = EvaluatePairedSelectionExperiment(spec, rows)
    for side in ("production_chain", "production_control"):
        day = next(result.days[0] for result in correct.results
                   if result.variant.arm == side and result.variant.target == "mean_t2_t5")
        assert day.selected_codes == tuple(row.code for row in reversed(rows[3:]))
        assert day.six_slot_net_excess_returns == pytest.approx((0.01, 0.007, 0.002))
    flat = tuple(
        replace(row, profile_production=replace(row.profile_production, ranking_score=50.0))
        if arm == "profile_production" else replace(row, control_production=replace(row.control_production, ranking_score=50.0))
        for row in rows
    )
    with pytest.raises(ValueError, match="full daily"):
        EvaluatePairedSelectionExperiment(spec, flat)
    single = replace(rows[0].profile_production, ranking_score=50.0)
    result = EvaluatePairedSelectionExperiment(
        spec, (replace(rows[0], profile_production=single, control_production=single),),
    )
    assert result.results[0].days[0].fixed_codes == (rows[0].code,)


def test_paired_selection_rejects_wrong_board_and_unexecutable_capacity() -> None:
    rows = _rows()
    with pytest.raises(ValueError, match="board"):
        EvaluatePairedSelectionExperiment(_specification(), tuple(
            replace(row, code=f"600{index:03d}") for index, row in enumerate(rows)
        ))
    unavailable = tuple(replace(row, execution_capacity=0.0, capacity_sufficient=False) for row in rows)
    report = EvaluatePairedSelectionExperiment(_specification(), unavailable)
    assert all(result.metrics.selected_rows == 0 for result in report.results)
    with pytest.raises(ValueError, match="positive execution capacity"):
        EvaluatePairedSelectionExperiment(
            _specification(), tuple(replace(row, capacity_sufficient=True) for row in unavailable),
        )


def test_d25_v3_compares_event_ranking_to_preregistered_logistic_probability_ranking() -> None:
    spec = _specification("d25", profile_id="v3")
    assert spec.registration is not None
    event, = spec.registration.candidate_components
    logistic = replace(event, family="logistic", model_hash="9" * 64)
    registration = replace(
        spec.registration, changed_factor="d25_probability_algorithm", control_components=(logistic,),
    )
    spec = replace(spec, registration=registration)
    rows = tuple(
        replace(
            row,
            profile_production=replace(row.profile_production, target_probability=1.0),
            control_production=ProductionSelectionEvidence(True, 0.8 + index / 100, 12.5 * index),
        )
        for index, row in enumerate(_rows("d25", "v3"))
    )
    report = EvaluatePairedSelectionExperiment(spec, rows)
    control, candidate = report.results[:2]
    assert control.days[0].fixed_codes == tuple(_CODES[index] for index in reversed(range(3, 9)))
    assert candidate.days[0].fixed_codes == tuple(_CODES[index] for index in range(6))
    with pytest.raises(ValueError, match="exclusive to the D25 V3 LambdaRank model"):
        EvaluatePairedSelectionExperiment(spec, _rows("d25", "v3"))
    ineligible = replace(rows[0].control_production, eligible=False)
    with pytest.raises(ValueError, match="same eligibility"):
        EvaluatePairedSelectionExperiment(spec, (replace(rows[0], control_production=ineligible), *rows[1:]))
    tied = replace(rows[0].control_production, target_probability=rows[1].control_production.target_probability)
    with pytest.raises(ValueError, match="full daily probability population"):
        EvaluatePairedSelectionExperiment(spec, (replace(rows[0], control_production=tied), *rows[1:]))


@pytest.mark.parametrize("profile_id", ["v1", "v2", "v3", "v5"])
def test_tomorrow_ablation_arms_keep_their_original_ranking_semantics(profile_id: ScoringProfileId) -> None:
    rows = tuple(
        replace(
            row, capacity_sufficient=True,
            target_evidence=tuple(replace(
                target, tomorrow_ablation=TomorrowAblationPredictions(
                    0.02 + index / 1000, 0.03 + index / 1000, 0.04 - index / 1000,
                ),
            ) for target in row.target_evidence),
        )
        for index, row in enumerate(_rows("tomorrow", profile_id))
    )
    report = EvaluatePairedSelectionExperiment(_specification("tomorrow", profile_id=profile_id), rows)
    for result in report.results:
        if result.variant.arm in {"rule_only", "rule_model_gate"}:
            assert result.days[0].fixed_codes == tuple(_CODES[index] for index in range(6))
        elif result.variant.arm == "profile_model_utility" or (
            result.variant.arm == "pooled_model_utility" and result.variant.pooled_model_family == "ridge"
        ):
            assert result.days[0].fixed_codes == tuple(_CODES[index] for index in range(8, 2, -1))
        elif result.variant.arm == "pooled_model_utility":
            assert result.variant.pooled_model_family == "lightgbm"
            assert result.days[0].fixed_codes == tuple(_CODES[index] for index in range(6))


def test_tomorrow_experiment_runs_four_arms_two_pooled_families_and_two_selection_modes() -> None:
    report = EvaluatePairedSelectionExperiment(_specification(), _rows())

    assert report.status == "historical_experiment_completed"
    assert len(report.results) == 12
    assert {item.variant.arm for item in report.results} == {
        "rule_only",
        "rule_model_gate",
        "profile_model_utility",
        "pooled_model_utility",
        "production_control",
        "production_chain",
    }
    fixed = next(
        item
        for item in report.results
        if item.variant.arm == "rule_only" and item.variant.selection_mode == "fixed_score_top6"
    )
    refilled = next(
        item
        for item in report.results
        if item.variant.arm == "rule_only" and item.variant.selection_mode == "model_gate_then_fixed_top6"
    )
    assert fixed.metrics.selected_rows == 5
    assert refilled.metrics.selected_rows == 5
    assert len(refilled.days[0].fixed_codes) == 6
    assert "688006" not in refilled.days[0].selected_codes
    assert refilled.metrics.capacity_shortfall_rate == pytest.approx(1 / 9)
    assert report.production_authority is False
    assert report.terminal_holdout_opened is False


def test_board_limit_applies_before_fixing_seats_without_an_industry_limit() -> None:
    rows = tuple(
        replace(
            row,
            board="main" if index < 6 else "star",
            code=("600" if index < 6 else "688") + f"{index:03d}",
            industry="same-industry",
            capacity_sufficient=True,
        )
        for index, row in enumerate(_rows())
    )
    report = EvaluatePairedSelectionExperiment(_specification(), rows)
    fixed = next(
        result
        for result in report.results
        if result.variant.arm == "rule_only" and result.variant.selection_mode == "fixed_score_top6"
    )
    refilled = next(
        result
        for result in report.results
        if result.variant.arm == "rule_only" and result.variant.selection_mode == "model_gate_then_fixed_top6"
    )
    assert fixed.metrics.selected_rows == 6
    assert fixed.days[0].fixed_codes == ("600000", "600001", "600002", "600003", "688006", "688007")
    assert refilled.metrics.selected_rows == 6


def test_d25_experiment_compares_only_preregistered_realizable_targets() -> None:
    report = EvaluatePairedSelectionExperiment(_specification("d25"), _rows("d25"))

    assert len(report.results) == 24
    assert {item.variant.arm for item in report.results} == {
        "production_control", "production_chain", "rule_only", "rule_model_gate",
    }
    assert {item.variant.target for item in report.results} == {
        "mean_t2_t5",
        "fixed_t5",
        "predefined_exit",
        "multi_horizon",
    }
    aggregate = next(
        item
        for item in report.results
        if item.variant.arm == "rule_only"
        and item.variant.selection_mode == "model_gate_then_fixed_top6"
        and item.variant.target == "mean_t2_t5"
    )
    assert len(aggregate.metrics.horizon_mean_net_excess_returns_20bp) == 4
    assert len(aggregate.days[0].horizon_six_slot_returns) == 4
    assert aggregate.days[0].six_slot_net_excess_returns == pytest.approx(
        tuple(sum(horizon[index] for horizon in aggregate.days[0].horizon_six_slot_returns) / 4 for index in range(3))
    )


def test_experiment_rejects_incomplete_point_in_time_rows() -> None:
    rows = list(_rows())
    rows[0] = replace(rows[0], point_in_time_parity=False)

    with pytest.raises(ValueError, match="point-in-time"):
        EvaluatePairedSelectionExperiment(_specification(), tuple(rows))


def test_model_gate_moves_before_fixed_seats_but_action_and_veto_never_refill() -> None:
    rows = list(_rows())
    rows[0] = replace(rows[0], capacity_sufficient=True, target_evidence=(_target("t1", -0.01),))
    rows[2] = replace(rows[2], risk_eligible=False)
    rows[3] = replace(rows[3], action_eligible=False)
    report = EvaluatePairedSelectionExperiment(_specification(), tuple(rows))
    fixed, production = tuple(item for item in report.results if item.variant.arm == "rule_model_gate")
    assert fixed.days[0].fixed_codes == tuple(_CODES[index] for index in range(6))
    assert production.days[0].fixed_codes == tuple(_CODES[index] for index in range(1, 7))
    assert production.days[0].selected_codes == ("000001", "300004", "300005", "688006")
    assert "688007" not in production.days[0].selected_codes


def test_turnover_counts_adjacent_entrants_without_an_initial_position() -> None:
    full = frozenset(_CODES[:6])
    empty: frozenset[str] = frozenset()
    assert MeasureSeatTurnover((full,)) == (0, None)
    assert MeasureSeatTurnover((full, full)) == (1, 0.0)
    assert MeasureSeatTurnover((full, empty)) == (1, 0.0)
    assert MeasureSeatTurnover((empty, full)) == (1, 1.0)
    assert MeasureSeatTurnover((empty, None, full)) == (0, None)
    assert MeasureSeatTurnover((empty, full, empty)) == (2, 0.5)


def test_empty_day_and_selected_mean_keep_distinct_denominators_and_cost_once() -> None:
    rows = tuple(replace(row, risk_eligible=False) for row in _rows())
    empty = EvaluatePairedSelectionExperiment(_specification(), rows).results[0]
    assert empty.metrics.empty_portfolio_days == 1
    assert empty.metrics.turnover_pairs == 0 and empty.metrics.turnover is None
    assert empty.metrics.mean_six_slot_net_excess_returns == (0.0, 0.0, 0.0)
    assert empty.metrics.mean_selected_net_excess_returns == ()
    high = ProductionSelectionEvidence(True, 1.0, None)
    selected = replace(rows[-1], rule_score=100, risk_eligible=True, profile_production=high, control_production=high)
    single = EvaluatePairedSelectionExperiment(_specification(), rows[:-1] + (selected,)).results[0]
    assert single.metrics.mean_selected_net_excess_returns[0] == pytest.approx(0.008)
    assert single.metrics.mean_six_slot_net_excess_returns[0] == pytest.approx(0.008 / 6)


def test_complete_population_has_no_business_capacity_or_same_industry_cutoff() -> None:
    prototype = replace(_rows()[0], capacity_sufficient=True)
    rows = tuple(
        replace(
            prototype, code=("000" if index % 2 == 0 else "688") + f"{index:03d}", board=("main", "star")[index % 2],
            control_production=ProductionSelectionEvidence(True, 0.90 if index == 390 else 0.80, None),
        )
        for index in range(391)
    )
    report = EvaluatePairedSelectionExperiment(_specification(), rows)
    assert report.results[0].metrics.population_rows == 391
    assert report.results[0].days[0].fixed_codes[0] == "000390"
    assert len(report.results[0].days[0].fixed_codes) == 6


def test_research_identity_rejects_old_grid_partition_and_seals_cost_reference() -> None:
    spec = _specification()
    assert spec.research_identity == "eleven_layer_full_population"
    assert spec.bootstrap_block_days == 5
    assert _specification("d25").bootstrap_block_days == 10
    assert replace(spec, cost_reference_hash="4" * 64).content_hash != spec.content_hash
    with pytest.raises(ValueError, match="partition"):
        replace(spec, partition="training")  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        replace(spec, capacities=(120,))  # type: ignore[call-arg]


@pytest.mark.parametrize("strategy,threshold", [("tomorrow", -1.5), ("d25", -2.5)])
def test_severe_loss_labels_use_mae_atr_multiples_instead_of_return_percent(strategy: SelectionStrategy, threshold: float) -> None:
    rows = _rows(strategy)
    with pytest.raises(ValueError, match="MAE/ATR20"):
        EvaluatePairedSelectionExperiment(_specification(strategy), (replace(rows[0], mae_atr20=threshold), *rows[1:]))
    correct = (replace(rows[0], mae_atr20=threshold, severe_loss=True), *rows[1:])
    assert (
        EvaluatePairedSelectionExperiment(_specification(strategy), correct).status == "historical_experiment_completed"
    )
