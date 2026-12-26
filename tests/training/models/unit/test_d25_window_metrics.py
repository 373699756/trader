"""Compare differently covered model windows while preserving pending seats and failed trials."""

import json
from dataclasses import replace
from datetime import date

import pytest

from scripts.training.models.d25_window_metrics import WindowComparison, WindowIndustrySeats, WindowSeatSummary
from scripts.training.models.d25_window_seats import WindowSeats
from trader.recommendation.domain.market.models import Board
from trader.recommendation.domain.outcomes.prediction_target import PredictionTarget
from trader.recommendation.domain.publication.models import Strategy
from trader.training.domain.evaluation.study_metrics import CandidateMetrics, MeasureCandidate
from trader.training.domain.evaluation.study_run import CalibrationReceipt, StudyIndustryFit, StudyRun
from trader.training.domain.evaluation.study_schedule import StudyCandidate, StudySplit
from trader.training.domain.evaluation.study_selection import StudyForecast, StudyRealization, StudySignal

_BASE = StudyCandidate("v5", PredictionTarget(Strategy.D25, 100), "tcn", 120, ())
_TRIAL = replace(_BASE, window=61, change="window")
_FAMILY = (_BASE, _TRIAL, replace(_TRIAL, window=250), replace(_BASE, algorithm="tcn_no_sequence", change="algorithm"))


def _runs(*, pending: bool) -> tuple[StudyRun, StudyRun]:
    days = (date(2025, 4, 1),)
    codes = tuple(f"60000{i}" for i in range(4)) + ("688001", "688002", "688003")
    population = tuple(
        (code, Board.MAIN if index < 4 else Board.STAR, "A" if index else "B") for index, code in enumerate(codes)
    )
    signals = tuple(StudySignal(*item, 0.0, 0.5, None) for item in population)
    outcomes = tuple(StudyRealization(code, False, 0.0) for code in codes[:-1]) + (
        StudyRealization(codes[-1], None if pending else True, None if pending else 6.0),
    )
    forecast = StudyForecast(days[0], 0, signals, outcomes, codes, population, (), ())
    receipt = CalibrationReceipt(
        "production", 1.0, 1.0, False, 20, 5000, 20, 0.1,
        industry_fits=(StudyIndustryFit("A", 5000, 500, 61, None), StudyIndustryFit("B", 100, 2, 61, "few_rows")),
    )
    control = StudyRun((forecast,), (receipt,))
    trial = StudyRun((replace(forecast, signals=signals[1:]),), (receipt,))
    return control, trial


def _metrics(*, pending: bool) -> tuple[CandidateMetrics, CandidateMetrics]:
    control, trial = _runs(pending=pending)
    days = tuple(day.trade_date for day in control.forecasts)
    splits = (StudySplit((), (), (), days),)
    costs = (0.002, 0.005, 0.01)
    return (
        MeasureCandidate(_BASE, control, _BASE, None, splits, days, costs),
        MeasureCandidate(_TRIAL, trial, _BASE, control, splits, days, costs),
    )


def test_industry_report_keeps_unscored_and_filtered_stocks_and_unsettled_entrants() -> None:
    control, trial = _runs(pending=True)
    _, metrics = _metrics(pending=True)
    eligible = {"A": 6, "B": 1, "C": 1}
    rows = WindowIndustrySeats(eligible, _TRIAL, trial, _BASE, control, metrics)
    assert rows[0] == {
        "industry": "A", "eligible": 6, "model_population": 6, "scored": 6,
        "selected": 6, "hits": 0, "pending": 1, "entrants": 1, "replaced": 0,
    }
    assert rows[1]["scored"] == 0 and rows[1]["replaced"] == 1
    assert rows[2]["model_population"] == 0 and rows[2]["eligible"] == 1
    with pytest.raises(ValueError, match="industry_count_changed"):
        WindowIndustrySeats({"A": 6}, _TRIAL, trial, _BASE, control, metrics)
    bad = replace(control, forecasts=(replace(control.forecasts[0], model_population=()),))
    with pytest.raises(ValueError, match="industry_population_changed"):
        WindowIndustrySeats(eligible, _TRIAL, trial, _BASE, bad, metrics)


def test_window_report_distinguishes_the_full_and_shared_population_and_keeps_holm_slots() -> None:
    base, trial = _metrics(pending=False)
    report = WindowComparison("study", _FAMILY, (base, trial, None, None), lambda: None)
    encoded = json.dumps(report, allow_nan=False)
    assert "688003" not in encoded
    result = json.loads(encoded)
    arm = result["arms"][_TRIAL.identifier]
    population, = (row for row in arm["coverage_and_calibration"] if row["dimension"] == "population")
    assert (population["covered"], population["expected"], arm["paired_probability_rows"]) == (6, 7, 6)
    assert population["brier"] == 0.25 and arm["paired_brier_candidate_minus_control"] == 0.0
    assert arm["model_unavailable"]["rows"] == 1 and arm["missing_features"]["rows"] == 0
    assert arm["lower_rank"]["rows"] == arm["board_limited"]["rows"] == 0
    assert arm["folds"][0]["fitted_industries"] == 1
    paired = result["paired"]
    trial_report = paired[_TRIAL.identifier]
    assert arm["common_population"] == {"rows": 6, "mature_days": 1, "hits": 1, "control_hits": 1}
    assert arm["net_seat_hits"] == 1
    assert arm["seat_summary"]["days_with_at_least_one_hit"] == 1
    assert arm["seat_summary"]["costs"][0]["mean_selected_net_pct"] == pytest.approx(0.8)
    costs = trial_report["overall"]["costs"][0]
    assert costs["candidate_mean_net_pct"] == pytest.approx(0.8)
    assert costs["candidate_mean_excess_pct"] == pytest.approx(0.8 - 6 / 7)
    assert trial_report["inference"]["risk"]["max_cumulative_excess_drawdown_20bp_pct"] == pytest.approx(6 / 7 - 0.8)
    assert sorted(item["inference"]["holm"]["family_rank"] for item in paired.values()) == [1, 2, 3]
    assert "candidate_unavailable" in paired[_FAMILY[2].identifier]["inference"]["failures"]


def test_window_seats_keep_replacements_and_do_not_substitute_the_common_order_for_missing_predictions() -> None:
    control, trial = _runs(pending=False)
    _, metrics = _metrics(pending=False)
    costs = (0.002, 0.005, 0.01)
    report = WindowSeats(_TRIAL, trial, _BASE, control, metrics, costs, lambda: None)
    result = json.loads(json.dumps(report, allow_nan=False))
    day, = result["daily"]
    assert day["incoming"] == ["688003"] and day["outgoing"] == ["600000"]
    assert day["seats"][-1]["hit"] is True and day["seats"][-1]["return_pct"] == 6.0
    assert day["common_candidate"] == day["common_control"] and day["common_rows"] == 6
    assert day["full_population_gap"] == "prediction_incomplete"
    assert all(value is None for value in result["full_population_net_return_ndcg_at_6"].values())
    shared = result["common_coverage"]
    assert shared["control"]["costs"] == shared["candidate"]["costs"]
    assert shared["candidate"]["costs"][0]["mean_selected_net_excess_pct"] == pytest.approx(0.8 - 6 / 7)


def test_pre_filter_ranking_is_independent_of_the_admitted_order_and_missing_benchmark() -> None:
    for pending in (False, True):
        run, _ = _runs(pending=pending)
        forecast, = run.forecasts
        full = (*forecast.signals[:-1], replace(forecast.signals[-1], probability=1.0))
        admitted = replace(forecast, model_population=forecast.model_population[:-1], signals=forecast.signals[:-1])
        base = replace(run, forecasts=(replace(admitted, pre_filter_signals=forecast.signals),))
        trial = replace(run, forecasts=(replace(admitted, pre_filter_signals=full),))
        dates = (forecast.trade_date,)
        splits = (StudySplit((), (), (), dates),)
        costs = (0.002, 0.005, 0.01)
        metrics = MeasureCandidate(_TRIAL, trial, _BASE, base, splits, dates, costs)
        report = WindowSeats(_TRIAL, trial, _BASE, base, metrics, costs, lambda: None)
        result = json.loads(json.dumps(report, allow_nan=False))
        day, = result["daily"]
        assert day["incoming"] == day["outgoing"] == []
        assert all(item["code"] != "688003" for item in day["seats"])
        measure = result["full_population_net_return_ndcg_at_6"]
        if pending:
            assert day["full_population_gap"] == "benchmark_or_price_missing"
            assert measure["improved"] is None
        else:
            assert day["full_population_gap"] is None
            assert measure["improved"] is True and measure["candidate"] == pytest.approx(1.0)


def test_pending_seat_and_missing_reference_do_not_create_paired_evidence() -> None:
    base, trial = _metrics(pending=True)
    result = WindowComparison("study", _FAMILY, (base, trial, None, None), lambda: None)
    report = json.loads(json.dumps(result, allow_nan=False))
    pair = report["paired"][_TRIAL.identifier]
    arm = report["arms"][_TRIAL.identifier]
    assert arm["entrants"]["pending"] == 1
    assert arm["net_seat_hits"] is arm["common_population"]["hits"] is None
    assert pair["overall"]["priced_days"] == 0
    summary = arm["seat_summary"]
    assert summary["pending"] == summary["missing_prices"] == 1
    assert summary["fixed_six_hit_rate_lower"] == 0
    assert summary["fixed_six_hit_rate_upper"] == pytest.approx(1 / 6)
    assert summary["longest_miss_streak"] is None
    assert summary["close_loss_at_least_5pct_rate"] is None
    control = report["arms"][_BASE.identifier]["seat_summary"]
    assert control["missing_prices"] == 0 and control["missing_benchmark_days"] == 1
    assert control["costs"][0]["mean_six_slot_net_pct"] == pytest.approx(-0.2)
    for cost in (*summary["costs"], *control["costs"]):
        assert cost["mean_six_slot_net_excess_pct"] is cost["mean_selected_net_excess_pct"] is None
        assert cost["max_cumulative_excess_drawdown_pct"] is None
    for cost in summary["costs"]:
        assert cost["mean_six_slot_net_pct"] is cost["mean_selected_net_pct"] is None
    missing = WindowComparison("study", _FAMILY, (None,) * 4, lambda: None)
    failed = json.loads(json.dumps(missing, allow_nan=False))["paired"][_TRIAL.identifier]
    assert failed["unavailable"] == "control_unavailable" and "overall" not in failed
    with pytest.raises(ValueError, match="unpaired_seats"):
        WindowComparison("study", _FAMILY, (base, base, None, None), lambda: None)


def test_window_seats_separate_cash_from_unpriced_positions_and_weight_by_stock_day() -> None:
    run, _ = _runs(pending=False)
    forecast, = run.forecasts
    signals = forecast.signals
    dates = tuple(date(2025, 4, i) for i in range(1, 5))
    forecasts = tuple(
        replace(forecast, trade_date=day, signals=seats)
        for day, seats in zip(dates, (signals[-1:], signals[:2], (), signals[:2]), strict=True)
    )
    metrics = MeasureCandidate(
        _BASE,
        replace(run, forecasts=forecasts),
        _BASE,
        None,
        (StudySplit((), (), (), dates),),
        dates,
        (0.002, 0.005, 0.01),
    )
    summary = json.loads(json.dumps(WindowSeatSummary(metrics.days), allow_nan=False))
    assert (summary["slots"], summary["selected"], summary["empty_slots"], summary["empty_days"]) == (24, 5, 19, 1)
    assert summary["days_with_at_least_one_hit"] == 1 and summary["longest_miss_streak"] == 3
    assert summary["turnover_pairs"] == 3 and summary["turnover_at_6"] == pytest.approx(4 / 18)
    assert summary["fixed_six_hit_rate_lower"] == summary["fixed_six_hit_rate_upper"] == pytest.approx(1 / 24)
    assert summary["selected_hit_rate_lower"] == summary["selected_hit_rate_upper"] == pytest.approx(1 / 5)
    for row, bps in zip(summary["costs"], (20, 50, 100), strict=True):
        assert row["cost_bps"] == bps and row["stress_only"] == (bps == 100)
        net = 6 - 5 * bps / 100
        excess = net - 5 * 6 / 7
        assert row["mean_six_slot_net_pct"] == pytest.approx(net / 24)
        assert row["mean_selected_net_pct"] == pytest.approx(net / 5)
        assert row["mean_six_slot_net_excess_pct"] == pytest.approx(excess / 24)
        assert row["mean_selected_net_excess_pct"] == pytest.approx(excess / 5)
        assert row["max_cumulative_excess_drawdown_pct"] == pytest.approx(4 * (6 / 7 + bps / 100) / 6)

    cash = replace(metrics.days[2], benchmark_pct=None, net_excess_pct=())
    empty = json.loads(json.dumps(WindowSeatSummary((cash,)), allow_nan=False))
    assert empty["turnover_at_6"] is empty["selected_hit_rate_upper"] is None
    for row in empty["costs"]:
        assert row["mean_six_slot_net_pct"] == row["mean_six_slot_net_excess_pct"] == 0
        assert row["mean_selected_net_pct"] is row["mean_selected_net_excess_pct"] is None

    _, pending = _metrics(pending=True)
    unresolved = replace(pending.days[0], trade_date=dates[2])
    mixed = json.loads(json.dumps(WindowSeatSummary((metrics.days[1], unresolved, metrics.days[3]))))
    assert mixed["longest_miss_streak"] == 1 and mixed["settled_days"] == 2
    assert mixed["turnover_at_6"] is None
    assert all(row["max_cumulative_excess_drawdown_pct"] is None for row in mixed["costs"])
