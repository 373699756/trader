"""Compare differently covered model windows while preserving pending seats and failed trials."""

import json
from dataclasses import replace
from datetime import date

import pytest

from scripts.training.models.d25_window_metrics import (
    WindowComparison,
    WindowIndustryChanges,
    WindowIndustrySeats,
    WindowSeatSummary,
)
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


def test_industry_changes_charge_occupied_replacements_only_and_keep_unknowns() -> None:
    dates = (date(2025, 4, 1), date(2025, 4, 2))
    kept = {"code": "600000", "industry": "A", "hit": True, "return_pct": 3.0}
    removed = {"code": "600001", "industry": "A", "hit": False, "return_pct": -5.0}
    added = {"code": "688001", "industry": "B", "hit": True, "return_pct": 1.0}
    control = {"daily": [{"date": day.isoformat(), "seats": [kept, removed]} for day in dates]}
    trial = {"daily": [
        {"date": dates[0].isoformat(), "seats": [kept, added], "incoming": ["688001"], "outgoing": ["600001"]},
        {"date": dates[1].isoformat(), "seats": [removed], "incoming": [], "outgoing": ["600000"]},
    ]}
    report = json.loads(json.dumps(WindowIndustryChanges(dates, control, trial), allow_nan=False))
    assert report["slots"] == 12
    left, right = report["industries"]
    assert left["industry"] == "A" and left["outgoing"] == {
        "count": 2, "hits": 1, "pending": 0, "priced": 2, "missing_prices": 0, "close_losses_at_least_5pct": 1,
    }
    assert right["industry"] == "B" and right["incoming"]["hits"] == 1
    for index, cost in enumerate((0.2, 0.5, 1.0)):
        total = report["overall"]["costs"][index]
        assert total["stress_only"] is (cost == 1)
        assert left["costs"][index]["incoming_net_pct"] == right["costs"][index]["outgoing_net_pct"] == 0
        assert total["incoming_net_pct"] == pytest.approx((1 - cost) / 12)
        assert total["outgoing_net_pct"] == pytest.approx((-2 - 2 * cost) / 12)
        assert total["delta_net_pct"] == pytest.approx((3 + cost) / 12)
        assert sum(row["costs"][index]["delta_net_pct"] for row in report["industries"]) == pytest.approx(
            total["delta_net_pct"]
        )

    added.update(hit=None, return_pct=None)
    pending = json.loads(json.dumps(WindowIndustryChanges(dates, control, trial), allow_nan=False))
    assert pending["overall"]["incoming"]["missing_prices"] == pending["overall"]["incoming"]["pending"] == 1
    assert pending["industries"][0] == left
    for row in pending["overall"]["costs"]:
        assert row["incoming_net_pct"] is row["delta_net_pct"] is None
        assert row["outgoing_net_pct"] is not None


def test_industry_changes_reject_mixed_dates_classifications_and_outcomes() -> None:
    dates = (date(2025, 4, 1), date(2025, 4, 2))
    seat = {"code": "600000", "industry": "A", "hit": True, "return_pct": 3.0}
    control = {"daily": [{"date": day.isoformat(), "seats": [seat]} for day in dates]}
    first = {"date": dates[0].isoformat(), "seats": [seat], "incoming": [], "outgoing": []}
    second = {**first, "date": dates[1].isoformat()}
    for changes, error in (
        ({"date": dates[0].isoformat()}, "date_mismatch"),
        ({"seats": [seat, seat]}, "seats_invalid"),
        ({"seats": [{**seat, "industry": "B"}]}, "industry_mismatch"),
        ({"seats": [{**seat, "return_pct": 4.0}]}, "outcome_mismatch"),
        ({"incoming": ["600000"]}, "codes_mismatch"),
    ):
        with pytest.raises(ValueError, match=error):
            WindowIndustryChanges(dates, control, {"daily": [first, {**second, **changes}]})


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
    incoming, outgoing = day["seat_changes"]
    assert (incoming["code"], incoming["control_stage"], incoming["candidate_rank"]) == ("688003", "lower_rank", 6)
    assert (outgoing["code"], outgoing["candidate_stage"], outgoing["candidate_rank"]) == (
        "600000", "model_unavailable", None,
    )
    assert day["seats"][-1]["hit"] is True and day["seats"][-1]["return_pct"] == 6.0
    assert day["common_candidate"] == day["common_control"] and day["common_rows"] == 6
    assert day["full_population_gap"] == "prediction_incomplete"
    assert all(value is None for value in result["full_population_net_return_ndcg_at_6"].values())
    shared = result["common_coverage"]
    assert shared["control"]["costs"] == shared["candidate"]["costs"]
    assert shared["candidate"]["costs"][0]["mean_selected_net_excess_pct"] == pytest.approx(0.8 - 6 / 7)
    attribution = shared["fixed_six_attribution"]
    assert attribution["hit_rate_delta_pp"]["restrict_control_to_common"] == pytest.approx(100 / 6)
    for cost in attribution["costs"]:
        assert cost["net_excess_delta_pct"] == pytest.approx({
            "restrict_control_to_common": 1, "rerank_common": 0,
            "restore_candidate_coverage": 0, "candidate_minus_control": 1,
        })


def test_attribution_distinguishes_reranking_cash_pending_and_no_shared_predictions() -> None:
    run, _ = _runs(pending=False)
    forecast, = run.forecasts
    signals = forecast.signals
    dates = (forecast.trade_date,)
    splits = (StudySplit((), (), (), dates),)
    costs = (0.002, 0.005, 0.01)

    def compare(left: StudyForecast, right: StudyForecast) -> dict[str, object]:
        base, trial = replace(run, forecasts=(left,)), replace(run, forecasts=(right,))
        metrics = MeasureCandidate(_TRIAL, trial, _BASE, base, splits, dates, costs)
        report = WindowSeats(_TRIAL, trial, _BASE, base, metrics, costs, lambda: None)
        return report

    promoted = replace(forecast, signals=(*signals[:-1], replace(signals[-1], probability=0.9)))
    report = json.loads(json.dumps(compare(forecast, promoted)))
    changed = report["common_coverage"]["fixed_six_attribution"]
    assert changed["hit_rate_delta_pp"]["rerank_common"] == pytest.approx(100 / 6)
    assert [row["net_excess_delta_pct"]["rerank_common"] for row in changed["costs"]] == pytest.approx([1, 1, 1])

    # The extra main-board name competes for the fourth board seat even though the list still has room.
    extra = replace(signals[3], code="600004")
    capped = replace(
        forecast,
        signals=(*signals, extra),
        outcomes=(*forecast.outcomes, StudyRealization(extra.code, False, 0)),
        eligible=(*forecast.eligible, extra.code),
        model_population=(*forecast.model_population, (extra.code, extra.board, extra.industry)),
    )
    promoted_main = replace(capped, signals=(*signals, replace(extra, probability=0.9)))
    swaps = json.loads(json.dumps(compare(capped, promoted_main)))["daily"][0]["seat_changes"]
    assert [(row["control_stage"], row["candidate_stage"]) for row in swaps] == [
        ("board_cap", "selected"), ("selected", "board_cap"),
    ]

    # Two slots versus one. The extra stock alone incurs costs, the five empty slots contribute zero.
    left = replace(forecast, signals=signals[:1])
    right = replace(forecast, signals=(signals[0], signals[-1]))
    cash = json.loads(json.dumps(compare(left, right)))["common_coverage"]["fixed_six_attribution"]
    assert cash["common_days"] == cash["settled_days"] == cash["priced_excess_days"] == 1
    for row in cash["costs"]:
        excess = row["net_excess_delta_pct"]
        assert excess["restrict_control_to_common"] == excess["rerank_common"] == 0
        assert excess["restore_candidate_coverage"] == pytest.approx((6 - 6 / 7 - row["cost_bps"] / 100) / 6)
        assert excess["candidate_minus_control"] == excess["restore_candidate_coverage"]

    pending, _ = _runs(pending=True)
    unknown, = pending.forecasts
    for base_day, trial_day, common, settled in (
        (left, replace(right, signals=signals[-1:]), 0, 0),
        (unknown, replace(unknown, signals=signals[1:]), 1, 0),
        (unknown, unknown, 1, 1),
    ):
        result = json.loads(json.dumps(compare(base_day, trial_day)))["common_coverage"]["fixed_six_attribution"]
        assert (result["common_days"], result["settled_days"], result["priced_excess_days"]) == (common, settled, 0)
        assert (result["hit_rate_delta_pp"] is not None) == bool(settled)
        assert all(row["net_excess_delta_pct"] is None for row in result["costs"])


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


@pytest.mark.parametrize("overlap", [(False,), (True, False, True, True)])
def test_missing_common_predictions_break_the_comparison_series(overlap: tuple[bool, ...]) -> None:
    run, _ = _runs(pending=False)
    forecast, = run.forecasts
    dates = tuple(date(2025, 4, i + 1) for i in range(len(overlap)))
    left = tuple(replace(forecast, trade_date=day, signals=forecast.signals[:1]) for day in dates)
    right = tuple(
        replace(day, signals=day.signals if shared else forecast.signals[-1:])
        for day, shared in zip(left, overlap, strict=True)
    )
    control, trial = replace(run, forecasts=left), replace(run, forecasts=right)
    costs = (0.002, 0.005, 0.01)
    metrics = MeasureCandidate(_TRIAL, trial, _BASE, control, (StudySplit((), (), (), dates),), dates, costs)
    report = WindowSeats(_TRIAL, trial, _BASE, control, metrics, costs, lambda: None)
    result = json.loads(json.dumps(report, allow_nan=False))
    common = result["common_coverage"]
    assert len(result["daily"]) == len(dates)
    assert common["control"]["days"] == common["candidate"]["days"] == sum(overlap)
    assert common["no_overlap_dates"] == [dates[overlap.index(False)].isoformat()]
    assert common["paired"]["overall"]["days"] == sum(overlap)
    assert common["fixed_six_attribution"]["days"] == len(dates)
    assert common["fixed_six_attribution"]["hit_rate_delta_pp"] is None
    for side in ("control", "candidate"):
        summary = common[side]
        assert summary["empty_days"] == 0 and summary["settled_days"] == sum(overlap)
        assert summary["turnover_pairs"] == (1 if any(overlap) else 0)
        assert summary["turnover_at_6"] is None
        assert summary["longest_miss_streak"] == (2 if any(overlap) else None)
        for cost in summary["costs"]:
            assert cost["max_cumulative_excess_drawdown_pct"] is None
            if any(overlap):
                assert cost["mean_six_slot_net_pct"] == pytest.approx(-cost["cost_bps"] / 600)
            else:
                assert cost["mean_six_slot_net_pct"] is cost["mean_six_slot_net_excess_pct"] is None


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
