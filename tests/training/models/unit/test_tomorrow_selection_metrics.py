"""In-memory checks for local, calibrated and downside-adjusted Tomorrow rankings."""

import json
from dataclasses import replace
from datetime import date

import pytest

from scripts.training.models.tomorrow_rank_metrics import FixedSeatInference, RankAdmission
from scripts.training.models.tomorrow_selection_metrics import AdmittedLocal, SelectionComparison, VolatilityDay
from trader.recommendation.domain.market.models import Board
from trader.recommendation.domain.outcomes.prediction_target import PredictionTarget
from trader.recommendation.domain.publication.models import Strategy
from trader.recommendation.domain.scoring.profile_identity import ScoringProfileId
from trader.training.domain.evaluation.study_run import CalibrationReceipt, StudyRun
from trader.training.domain.evaluation.study_schedule import StudyCandidate, StudySplit
from trader.training.domain.evaluation.study_selection import (
    EvaluateStudyDay,
    RankStudySignals,
    StudyForecast,
    StudyRealization,
    StudySignal,
)

_DAY = date(2025, 3, 27)
_SPLIT = StudySplit((), (), (), (_DAY,))
_TARGET = PredictionTarget(Strategy.TOMORROW, 500)
_COSTS = (0.002, 0.005, 0.01)
_CODES = ("600001", "600002", "600003", "600004", "600005", "688001", "688002", "688003")
_LOSSES = ((0.75, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.5),)
_GATES = (RankAdmission(_DAY, _CODES, ()),)
_LOCAL = tuple((code, float(i)) for i, code in enumerate(_CODES))


def _run() -> StudyRun:
    population = tuple((code, Board.MAIN if code.startswith("60") else Board.STAR, "A") for code in _CODES)
    signals = tuple(StudySignal(*item, 1.0, 0.5, float(i)) for i, item in enumerate(population))
    outcomes = tuple(
        StudyRealization(code, i == 4, 5.0 if i == 4 else -5.0 if i == 0 else 0.0)
        for i, code in enumerate(_CODES)
    )
    day = StudyForecast(_DAY, 0, signals, outcomes, _CODES, population, (), ())
    receipt = CalibrationReceipt("production", 1.0, 1.0, False, 20, 100, 20, 0.1)
    return StudyRun((day,), (receipt,))


def test_downside_only_changes_order_and_preserves_board_limits_and_probability() -> None:
    arm = StudyCandidate("v2", _TARGET, "lightgbm", 750, ())
    run = _run()
    report = SelectionComparison(
        (arm, arm), (run, run), _SPLIT, (_DAY,), _COSTS, _LOSSES, admissions=_GATES, identity="v2", check=lambda: None,
    )
    result = json.loads(json.dumps(report, allow_nan=False))
    day, = result["daily"]
    assert day["incoming_codes"] == ["600005"]
    assert day["outgoing_codes"] == ["600001"]
    incoming, outgoing = day["seat_changes"]
    assert (incoming["code"], incoming["control_stage"], incoming["candidate_rank"]) == ("600005", "board_cap", 4)
    assert (outgoing["code"], outgoing["candidate_stage"], outgoing["return_pct"]) == ("600001", "lower_rank", -5)
    stages = day["control"]["seat_summary"]["first_exit_or_selected"]
    assert stages["board_cap"]["hits"] == stages["selected"]["close_losses_at_least_5pct"] == 1
    assert sum(item["count"] for item in stages.values()) == len(_CODES)
    assert day["incoming"]["hits"] == day["outgoing"]["close_losses_at_least_5pct"] == 1
    assert day["candidate"]["seats"] == list(_CODES[1:7])
    assert day["candidate"]["heads"]["3"]["hits"] == 0
    assert day["candidate"]["heads"]["6"]["hits"] == 1
    assert day["control"]["heads"]["1"]["close_losses_at_least_5pct"] == 1
    assert day["control"]["heads"]["1"]["net_excess_pct"] == pytest.approx([-5.2, -5.5, -6.0])
    assert day["candidate"]["heads"]["3"]["net_excess_pct"] == pytest.approx([-0.2, -0.5, -1.0])
    assert all(item["target_probability"] == 0.5 for item in day["candidate"]["seat_details"])
    costs = result["paired"]["overall"]["costs"]
    assert [row["candidate_mean_excess_pct"] for row in costs] == pytest.approx([5 / 6 - c for c in (0.2, 0.5, 1)])
    control, candidate = result["full_population_net_return_ndcg_at_6"]
    assert 0 < control < candidate <= 1
    assert result["common_brier_delta"] == 0
    assert result["rankable_downside_errors"]["priced"] == len(_CODES)
    assert result["rankable_downside_errors"]["brier"] == (0.25**2 + 0.5**2) / 8
    assert day["common_paired_hits"] == [0, 1] and day["swap_hit_delta"] == 1
    assert result["swaps_by_regime"]["0"]["outgoing"]["close_losses_at_least_5pct"] == 1
    assert day["candidate"]["common_seats"] == day["candidate"]["seats"]
    summary = result["seat_diagnostics"]["candidate"]
    assert summary["overall"]["settled_probability_sum"] == 3.0
    assert summary["overall"]["expected_minus_observed"] == 2.0
    assert summary["overall"]["eligible_settled_hit_rate"] == 1 / 8
    assert summary["regimes"]["-1"]["fixed_hit_rate_bounds"] is None
    assert summary["regime_sample_sufficient"] is False
    inference = result["fixed_six_inference"]
    assert inference["precision_increment"]["mean"] == pytest.approx(1 / 6)
    assert inference["precision_increment"]["invalid_reason"] == "sample_shorter_than_block"
    assert inference["costs"][0]["mean_increment_pct"] == pytest.approx(10 / 6)
    assert inference["costs"][2]["stress_only"] and inference["costs"][2]["increment_pct"] is None
    assert inference["terminal_eligible"] is False


def test_volatility_uses_twenty_after_admission_without_moving_unknowns_or_reading_labels() -> None:
    arm = StudyCandidate("v2", _TARGET, "lightgbm", 750, ())
    codes = tuple(f"600{i:03d}" if i < 6 else f"688{i:03d}" for i in range(22))
    population = tuple((code, Board.MAIN if i < 6 else Board.STAR, "A") for i, code in enumerate(codes))
    signals = tuple(StudySignal(*item, 1.0, 0.5, None) for item in population)
    labels = tuple(StudyRealization(code, i == 20, 5.0 if i == 20 else 0.0) for i, code in enumerate(codes))
    day = StudyForecast(_DAY, 0, signals, labels, codes, population, (), ())
    values = tuple((c, None if i in (2, 21) else 3.999 if i == 20 else 4.0) for i, c in enumerate(codes))

    def compare(forecast: StudyForecast, evidence: VolatilityDay) -> dict[str, object]:
        run = replace(_run(), forecasts=(forecast,))
        return SelectionComparison(
            (arm, replace(arm, change="volatility_top20")), (run, run), _SPLIT, (_DAY,), _COSTS,
            admissions=(RankAdmission(_DAY, codes[1:], ()),), identity="v2", check=lambda: None,
            volatility=(evidence,),
        )

    evidence = VolatilityDay(_DAY, values)
    row, = json.loads(json.dumps(compare(day, evidence), allow_nan=False))["daily"]
    assert row["control"]["seats"] == [*codes[1:5], *codes[6:8]]
    assert row["candidate"]["seats"] == [codes[20], codes[2], codes[1], codes[3], codes[4], codes[6]]
    bands = row["rank_bands"]
    assert len(bands["observations"]) == 20
    assert bands["rankable_unknown_volatility"] == 2 and bands["top20_unknown_volatility"] == 1
    assert bands["observations"][1]["revised_rank"] == 2
    assert bands["observations"][6]["original_seat"] and not bands["observations"][6]["revised_seat"]
    assert bands["first_six"]["hits"] == 0 and bands["seven_to_twenty"]["hits"] == 1
    assert row["control"]["full_population_net_return_ndcg_at_6"] == row["candidate"]["full_population_net_return_ndcg_at_6"] == 0
    changed = replace(day, outcomes=tuple(StudyRealization(c, None, None) for c in codes))
    pending, = json.loads(json.dumps(compare(changed, evidence)))["daily"]
    assert pending["candidate"]["seats"] == row["candidate"]["seats"]
    assert pending["rank_bands"]["seven_to_twenty"]["pending"] == 14
    assert pending["candidate"]["net_excess_pct"] is None
    with pytest.raises(ValueError, match="alignment_invalid"):
        compare(day, replace(evidence, values=values[::-1]))
    with pytest.raises(ValueError, match="outcome_population_mismatch"):
        compare(replace(day, outcomes=labels[:7] + labels[8:]), evidence)
    with pytest.raises(ValueError, match="arms_invalid"):
        compare(day, replace(evidence, trade_date=date(2024, 11, 12)))


def test_v1_filters_before_recomputing_seat_scores_but_keeps_pre_filter_ranking() -> None:
    arm = StudyCandidate("v1", _TARGET, "logistic", 500, ())
    run = _run()
    retained = _CODES[1:-1]
    gate = RankAdmission(_DAY, retained, (_CODES[0],))
    local = AdmittedLocal(_LOCAL[1:-1], tuple((code, 10 - score) for code, score in _LOCAL[1:-1]))
    report = SelectionComparison(
        (arm, replace(arm, local_rule="rolling")),
        (run, run),
        _SPLIT,
        (_DAY,),
        _COSTS,
        admissions=(gate,),
        identity="v1",
        check=lambda: None,
        admitted_local=(local,),
    )
    result = json.loads(json.dumps(report, allow_nan=False))
    row, = result["daily"]
    assert row["control"]["pre_filter_rankable"] == len(_CODES)
    assert row["control"]["seats"] == list(reversed(retained))
    assert row["candidate"]["seats"] == list(retained)
    assert row["seat_changes"] == []
    stages = row["control"]["seat_summary"]["first_exit_or_selected"]
    assert stages["company_veto"]["close_losses_at_least_5pct"] == stages["heat"]["count"] == 1
    assert row["control"]["local_score_quintiles"]["4"]["selected"]["hits"] == 1
    assert result["full_population_improved"] is False


def test_v2_pre_filter_ranking_uses_downside_of_stock_excluded_by_heat() -> None:
    arm = StudyCandidate("v2", _TARGET, "lightgbm", 750, ())
    run = _run()
    report = SelectionComparison(
        (arm, arm),
        (run, run),
        _SPLIT,
        (_DAY,),
        _COSTS,
        _LOSSES,
        admissions=(RankAdmission(_DAY, _CODES[1:], ()),),
        identity="v2",
        check=lambda: None,
    )
    result = json.loads(json.dumps(report, allow_nan=False))
    row, = result["daily"]
    assert row["control"]["seats"] == row["candidate"]["seats"]
    assert row["candidate"]["seat_details"][0]["downside_probability"] == 0
    assert result["full_population_improved"] is True


@pytest.mark.parametrize("profile", ("v1", "v5"))
def test_local_and_probability_heads_keep_unknown_outcomes_and_benchmark_gaps(profile: ScoringProfileId) -> None:
    arm = StudyCandidate(profile, _TARGET, "logistic" if profile == "v1" else "tcn", 500, ())
    run = _run()
    day, = run.forecasts
    missing = replace(day, outcomes=day.outcomes[:-1] + (StudyRealization(_CODES[-1], None, None),))
    changed = replace(missing, signals=missing.signals[:-1], missing_factors=(_CODES[-1],))
    report = SelectionComparison(
        (arm, arm),
        (replace(run, forecasts=(missing,)), replace(run, forecasts=(changed,))),
        _SPLIT,
        (_DAY,),
        _COSTS,
        admissions=_GATES,
        identity=profile,
        check=lambda: None,
        admitted_local=(AdmittedLocal(_LOCAL, _LOCAL),) if profile == "v1" else None,
    )
    result = json.loads(json.dumps(report, allow_nan=False))
    row, = result["daily"]
    assert row["common_rankable"] == 7
    assert row["control"]["seats"][0] == ("688003" if profile == "v1" else "600001")
    assert row["control"]["heads"]["1"]["pending"] == int(profile == "v1")
    assert row["candidate"]["net_excess_pct"] is None
    assert row["candidate"]["heads"]["3"]["net_excess_pct"] is None
    assert row["candidate"]["heads"]["3"]["net_return_pct"] is not None
    candidate_cost = result["seat_diagnostics"]["candidate"]["costs"][0]
    assert candidate_cost["fixed_mean_net_pct"] == pytest.approx(row["candidate"]["heads"]["6"]["net_return_pct"][0])
    assert candidate_cost["selected_mean_net_pct"] == candidate_cost["fixed_mean_net_pct"]
    assert candidate_cost["fixed_mean_excess_pct"] is None
    assert result["paired"]["overall"]["excess_days"] == 0
    inference = result["fixed_six_inference"]
    assert "paired_returns_missing" in inference["failures"]
    assert inference["costs"][0]["mean_increment_pct"] is None
    assert result["paired"]["overall"]["costs"][0]["control_mean_excess_pct"] is None
    assert result["full_population_net_return_ndcg_at_6"] is None
    assert row["candidate"]["full_population_gap"] == "prediction_incomplete"
    assert row["control"]["full_population_gap"] == "benchmark_or_price_missing"
    stages = row["candidate"]["seat_summary"]["first_exit_or_selected"]
    assert stages["missing_features"]["pending"] == stages["missing_features"]["unpriced"] == 1
    assert stages["missing_features"]["hits"] == stages["missing_features"]["close_losses_at_least_5pct"] == 0
    if profile == "v1":
        assert row["swap_hit_delta"] is None
        summary = result["seat_diagnostics"]["control"]
        assert summary["overall"]["settled_probability_sum"] == 2.5
        assert summary["overall"]["fixed_hit_rate_bounds"] == [1 / 6, 2 / 6]
        assert summary["costs"][0]["fixed_mean_net_pct"] is None
        assert summary["costs"][0]["fixed_max_drawdown_pct"] is None


def test_short_list_has_no_six_seat_cost_proxy() -> None:
    arm = StudyCandidate("v5", _TARGET, "tcn", 120, ())
    run = _run()
    day, = run.forecasts
    short = replace(run, forecasts=(replace(day, signals=day.signals[:4]),))
    report = SelectionComparison(
        (arm, arm), (run, short), _SPLIT, (_DAY,), _COSTS, admissions=_GATES, identity="v5", check=lambda: None,
    )
    result = json.loads(json.dumps(report, allow_nan=False))
    candidate = result["daily"][0]["candidate"]
    assert candidate["heads"]["3"]["net_excess_pct"] is not None
    assert candidate["heads"]["6"]["net_return_pct"] is None
    assert candidate["heads"]["6"]["net_excess_pct"] is candidate["net_excess_pct"] is None
    assert result["paired"]["overall"]["priced_days"] == 0
    assert result["fixed_six_inference"]["costs"][0]["mean_increment_pct"] == pytest.approx(0.4 / 6)
    assert candidate["fixed_six_net_excess_pct"] == pytest.approx([(-5 - 4 * c) / 6 for c in (0.2, 0.5, 1)])
    cost = result["seat_diagnostics"]["candidate"]["costs"][0]
    assert cost["selected_mean_excess_pct"] == cost["selected_mean_net_pct"] == pytest.approx(-1.45)
    assert cost["fixed_mean_net_pct"] == pytest.approx((-5 - 4 * 0.2) / 6)


def test_downside_comparison_rejects_misaligned_rows_and_changed_primary_signal() -> None:
    arm = StudyCandidate("v2", _TARGET, "lightgbm", 750, ())
    pair, run = (arm, arm), _run()
    day, = run.forecasts
    flipped = replace(run, forecasts=(replace(day, signals=tuple(reversed(day.signals))),))
    with pytest.raises(ValueError, match="arms_invalid"):
        SelectionComparison(
            pair, (run, flipped), _SPLIT, (_DAY,), _COSTS, _LOSSES, admissions=_GATES, identity="v2", check=lambda: None,
        )
    for values in (_LOSSES[0][1:], (float("nan"),) * 8, (-0.1,) * 8):
        with pytest.raises(ValueError, match="alignment_invalid"):
            SelectionComparison(
                pair, (run, run), _SPLIT, (_DAY,), _COSTS, (values,), admissions=_GATES, identity="v2", check=lambda: None,
            )


def test_gaps_in_market_calendar_break_streaks_and_unpriced_dates_void_period_means() -> None:
    arm = StudyCandidate("v5", _TARGET, "tcn", 120, ())
    run = _run()
    day, = run.forecasts
    calendar = (_DAY, date(2025, 3, 28), date(2025, 3, 31), date(2025, 4, 1))
    dates = (calendar[0], calendar[1], calendar[-1])
    final = replace(day, trade_date=dates[-1], outcomes=day.outcomes[:-1] + (StudyRealization(_CODES[-1], None, None),))
    series = replace(run, forecasts=(day, replace(day, trade_date=dates[1]), final))
    report = SelectionComparison(
        (arm, arm),
        (series, series),
        replace(_SPLIT, evaluation=dates),
        calendar,
        _COSTS,
        admissions=tuple(RankAdmission(stamp, _CODES, ()) for stamp in dates),
        identity="v5",
        check=lambda: None,
    )
    result = json.loads(json.dumps(report, allow_nan=False))
    summary = result["seat_diagnostics"]["control"]
    assert summary["longest_no_hit_streak"] == 2
    assert summary["turnover_pairs"] == 1
    assert summary["costs"][0]["priced_excess_days"] == 2
    assert summary["costs"][0]["fixed_mean_excess_pct"] is None
    assert result["full_population_net_return_ndcg_at_6"] is None
    assert result["fixed_six_inference"]["unavailable"] == "nonconsecutive_sessions"


def test_rank_evidence_preserves_unrun_holm_slots_and_never_opens_confirmation() -> None:
    arm = StudyCandidate("v3", _TARGET, "lambdarank", 500, ())
    forecast, = _run().forecasts
    ranking = RankStudySignals(arm, forecast.signals)
    metrics = EvaluateStudyDay(arm, forecast, ranking, None, _COSTS, None, arm)
    dates = tuple(date(2025, 4, i) for i in (1, 2, 3, 7, 8, 9))
    days = tuple(replace(metrics, trade_date=day) for day in dates)
    report = FixedSeatInference(
        days,
        days,
        dates,
        identity="v3",
        challenger="graded",
        challengers=("graded", "second", "third"),
        check=lambda: None,
    )
    inference = json.loads(json.dumps(report, allow_nan=False))
    assert inference["not_evaluated_in_this_run"] == ["second", "third"]
    assert inference["holm"]["threshold"] == pytest.approx(0.05 / 3)
    assert inference["block_days"] == 5 and inference["repetitions"] == 10_000
    assert inference["precision_increment"]["lower_95"] == 0
    assert inference["costs"][0]["increment_pct"]["lower_95"] == 0
    assert "regime_days_insufficient" in inference["failures"]
    assert inference["proxy_passed"] is inference["terminal_eligible"] is False
