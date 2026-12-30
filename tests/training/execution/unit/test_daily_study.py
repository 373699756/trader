"""Daily studies use synthetic histories, isolated scores and a calendar with a reserved tail."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import date, timedelta
from pathlib import Path

import pytest

from tests.training.study_settings import StudySettingsFixture
from trader import bootstrap
from trader.download.domain.history_revision import HistoryTrainingPoint
from trader.entrypoints.cli import Main
from trader.recommendation.domain.market.models import Board
from trader.recommendation.domain.outcomes.prediction_target import PredictionTarget
from trader.recommendation.domain.publication.models import Strategy
from trader.training.application import daily_study
from trader.training.application.daily_study import ExecuteDailyStudy
from trader.training.application.research_commands import DailyStudyCommand
from trader.training.application.terminal_holdout_execution import ResearchCancelledError
from trader.training.domain.evaluation.history_qualification import HistoryCoverage, HistoryDayQualification
from trader.training.domain.evaluation.study_inputs import (
    StudyDay,
    StudyHeatPasses,
    StudyIndustryReceipt,
    StudySecurity,
)
from trader.training.domain.evaluation.study_local import ConstrainedLocalWeights, LocalRanks, MeasureLocalSpread
from trader.training.domain.evaluation.study_run import CalibrationReceipt, StudyRun
from trader.training.domain.evaluation.study_schedule import RollingStudySplits, StudyCandidate, StudyEvaluationDates
from trader.training.domain.evaluation.study_selection import StudyForecast, StudyRealization, StudySignal
from trader.training.infra import memory_admission
from trader.training.infra.memory_admission import TrainingMemoryBudget
from trader.training.infra.research import study_history
from trader.training.infra.research.study_fit import StudyFitRunner
from trader.training.infra.research_settings import LoadResearchPlan

_CONFIG = Path(__file__).resolve().parents[4] / "config"
_ARGUMENTS = ["--config", str(_CONFIG / "runtime.json")]
_CALENDAR = tuple(date(2018, 1, 1) + timedelta(days=n) for n in range(2000))
_LAST = _CALENDAR[-206]
_TARGET = PredictionTarget(Strategy.TOMORROW, 500)


def _row(day, i=0, board=Board.MAIN, change=8.0):
    point = HistoryTrainingPoint(
        day, 100 + change, 1000, raw_high=120, raw_low=100, raw_close_price=100 + change, raw_preclose=100,
    )
    return StudySecurity(str(601500 + i), board, (point,), "one", True, 5.0 if i % 2 else -2.0, 1.0)


class _Data:
    calendar = _CALENDAR
    industry_receipt = None
    snapshot_hash = "d" * 64
    universe_size = 8
    pending_date: date | None = None

    def __init__(self):
        self.read = []

    def days(self, dates, *, lookback=120):
        self.read.append(dates)
        for day in dates:
            assert day <= _LAST
            rows = tuple(_row(day, i, Board.MAIN if i < 4 else Board.STAR, 9 if i == 1 else 5) for i in range(8))
            if day == self.pending_date:
                rows = tuple(replace(row, tomorrow_return_pct=None) for row in rows)
            yield StudyDay(day, rows, HistoryDayQualification(day, HistoryCoverage(8, 8, 8)))


@pytest.fixture
def source(monkeypatch):
    data = _Data()
    monkeypatch.setattr(memory_admission, "FittingMemoryCapacity", lambda settings: 3 * 1024**3)
    monkeypatch.setattr(study_history, "StudyHistory", lambda *args, **kwargs: data)
    monkeypatch.setattr(bootstrap, "OpenExternalHttp", lambda: pytest.fail("unexpected HTTP"))
    monkeypatch.setattr(StudyFitRunner, "run", lambda *args: pytest.fail("unexpected fit"))
    return data


@pytest.mark.parametrize("name", ["research-heat", "research-models", "research-factors", "research-data-qualification"])
def test_default_cli_uses_only_development_dates_and_emits_no_individual_data(name, source, tmp_path, capsys):
    options = ["--offline", "--history-root", str(tmp_path / "history")] if name == "research-data-qualification" else []
    assert Main([*_ARGUMENTS, name, "--evaluation-days", "2", *options]) == 1
    raw = capsys.readouterr().out
    report = json.loads(raw)
    assert "601500" not in raw and str(tmp_path) not in raw
    assert not report["production_authority"] and not report["terminal_holdout_opened"] and not report["fit_requested"]
    assert source.read == [_CALENDAR[-207:-205]]
    assert report["dates"][-1] == _LAST.isoformat() and len(report["registration_hash"]) == 64
    assert "historical_universe_not_proven" in report["qualification"]["failure_reasons"]
    if name == "research-heat":
        assert len(report["results"]) == 48
        assert all(result["metrics"] is None and result["unavailable"] == "fit_not_requested" for result in report["results"])
        assert report["results"][0]["heat"]["rejected"] == {"hits": 2, "rows": 2, "pending": 0, "mature_hit_rate": 1}
    elif name == "research-models":
        results = report["results"]
        sequence = [item for item in results if item["profile"] == "v5"]
        assert len(sequence) == 2
        assert all(item["window"] == 30 and item["change"] == "control" for item in sequence)
        assert {item["window"] for item in results if item["profile"] == "v1"} == {250, 500, 750, 1000}
        assert len([item for item in results if item["change"] == "control"]) == 8
        assert all(item["input_audit"]["retained"] == 14 for item in results if item["change"] == "control")
        assert all(
            item["algorithm"] == "sequence_audit" and "epochs" not in item
            for item in results if item["profile"] == "v5"
        )
        assert not any(item["algorithm"] == "tree_equal" and item["strategy"] == "d25" for item in results)
    elif name == "research-factors":
        assert report["factors"] and not report["results"]


def test_model_audit_preserves_the_denominator_when_a_new_listing_leaves_the_cross_section(source, capsys):
    def days(dates, *, lookback):
        assert dates == (_LAST,) and lookback == 120
        history = _CALENDAR[-457:-205]
        stocks = []
        for i, sessions in enumerate((62, 61, 37, 36)):
            stock = _row(_LAST, i, change=5)
            prior = tuple(
                HistoryTrainingPoint(day, 100 + j * (i + 1) / 100, 1000)
                for j, day in enumerate(history[:-1])
            )
            points = (*prior, *stock.history)
            stocks.append(replace(
                stock, history=(None,) * (252 - sessions) + points[-sessions:], listed_sessions=sessions,
                d25_return_pct=None if sessions == 61 else 1.0,
            ))
        yield StudyDay(_LAST, tuple(stocks), HistoryDayQualification(_LAST, HistoryCoverage(4, 4, 4)))

    source.days = days
    assert Main([*_ARGUMENTS, "research-models", "--profiles", "v2,v3", "--evaluation-days", "1"]) == 1
    raw = capsys.readouterr().out
    report = json.loads(raw)
    assert "601500" not in raw and not report["fit_requested"] and not report["terminal_holdout_opened"]
    controls = {(r["profile"], r["strategy"]): r["input_audit"] for r in report["results"] if r["change"] == "control"}
    for profile, required, complete in (("v2", 36, 3), ("v3", 61, 1)):
        assert controls[profile, "tomorrow"]["completed_history"] is None
        audit = controls[profile, "d25"]
        assert (audit["retained"], audit["complete_features"]) == (4, complete)
        comparison = audit["completed_history"]
        assert (comparison["required_prior"], comparison["common_rows"]) == (required, complete)
        assert comparison["removed_short_listing"] == 1 and comparison["removed_gaps"] == 0
        assert (comparison["removed_hits"], comparison["removed_pending"]) == ((1, 0) if profile == "v2" else (0, 1))
        day, = comparison["daily"]
        assert day["date"] == _LAST.isoformat() and len(day["membership_hash"]) == 64
        assert comparison["residual_changed"] == day["residual_changed"] > 0
        assert comparison["market_changed"] == (3 if profile == "v2" else None)


def test_model_audit_does_not_compare_partial_calendar_coverage(source, capsys):
    def days(dates, *, lookback):
        for day in dates:
            row = _row(day)
            prior = tuple(HistoryTrainingPoint(d, 105, 1000) for d in _CALENDAR[:_CALENDAR.index(day)])
            row = replace(row, history=(*prior, *row.history))
            yield StudyDay(day, (row,), HistoryDayQualification(day, HistoryCoverage(1, 1, 1)))

    source.days = days
    dates = [d.isoformat() for d in _CALENDAR[60:62]]
    assert Main([*_ARGUMENTS, "research-models", "--profiles", "v3", "--dates", *dates]) == 1
    report = json.loads(capsys.readouterr().out)
    audit, = (r["input_audit"] for r in report["results"] if r["change"] == "control" and r["strategy"] == "d25")
    assert audit["days"] == 2 and audit["complete_features"] == 1
    assert audit["completed_history"] is None


def test_window_study_stops_all_registered_trials_before_fit_when_market_states_are_missing(source, capsys):
    argv = [
        *_ARGUMENTS, "research-models", "--fit", "--evaluation-days", "365", "--folds", "6",
        "--confirm-days", "180", "--require-regimes", "--profiles", "v2,v3",
        "--trials", "lightgbm_recent", "window_750", "window_500",
    ]
    source.industry_receipt = StudyIndustryReceipt("c" * 64, "a" * 64, None, 8, 0, None)
    assert Main(argv) == 1
    result = json.loads(capsys.readouterr().out)
    assert source.read == [_CALENDAR[-570:-390]]
    assert result["development_regimes"] == {
        "declining": 0, "neutral": 0, "rising": 180, "minimum_days_each": 40,
        "sufficient": False, "signal_only_no_labels": True,
    }
    assert result["confirmation_registration_hash"] is None
    assert result["qualification"]["totals"]["eligible_label_evidence"] is None
    assert result["d25_industry_grouping"]["content_hash"] == "a" * 64
    assert not result["d25_industry_grouping"]["point_in_time"]
    assert len(result["results"]) == 12
    assert all(item["unavailable"] == "regime_days_insufficient" and len(item["splits"]) == 6
               for item in result["results"])
    source.industry_receipt = replace(source.industry_receipt, content_hash="b" * 64)
    assert Main(argv) == 1
    other = json.loads(capsys.readouterr().out)
    assert other["registration_hash"] != result["registration_hash"]
    assert other["observed_input_hash"] != result["observed_input_hash"]


def test_natural_distribution_allows_fitting_and_preserves_the_evidence_gap(source, capsys, monkeypatch):
    def days(dates, *, lookback=120):
        source.read.append((dates, lookback))
        for index, day in enumerate(dates):
            row = _row(day, change=-1 if index < 36 else 0 if index < 126 else 1)
            yield StudyDay(day, (row,), HistoryDayQualification(day, HistoryCoverage(1, 1, 1, tomorrow_priced=1)))

    source.days = days
    fits = []

    def run(self, candidate, splits, required, check):
        fits.append((candidate.profile, candidate.window, len(splits)))
        return StudyRun((), (), "study_control_unavailable")

    monkeypatch.setattr(StudyFitRunner, "run", run)
    assert Main([
        *_ARGUMENTS, "research-models", "--fit", "--evaluation-days", "365", "--folds", "6",
        "--confirm-days", "180",
    ]) == 1
    result = json.loads(capsys.readouterr().out)
    assert source.read == [(_CALENDAR[-570:-390], 120)]
    assert fits == [("v1", 250, 6)] * 2 + [("v2", 250, 6), ("v2", 500, 6)] + [("v3", 250, 6)] * 2
    assert result["development_regimes"] == {
        "declining": 36, "neutral": 90, "rising": 54, "minimum_days_each": 40,
        "sufficient": False, "signal_only_no_labels": False,
    }
    assert "regime_days_insufficient" in result["gaps"]
    assert result["qualification"]["totals"]["eligible_label_evidence"]["tomorrow_priced"] == 180
    assert result["confirmation_registration_hash"] is None
    assert not result["return_validation_passed"] and not result["terminal_holdout_opened"]


def test_regime_gate_allows_exactly_forty_days_and_keeps_confirmation_sealed(source, capsys, monkeypatch):
    def days(dates, *, lookback=120):
        source.read.append((dates, lookback))
        for index, day in enumerate(dates):
            row = _row(day, change=(-1, 0, 1)[index % 3])
            yield StudyDay(day, (row,), HistoryDayQualification(day, HistoryCoverage(1, 1, 1)))

    source.days = days
    fits = []

    def run(self, candidate, splits, required, check):
        fits.append((candidate.profile, candidate.window))
        return StudyRun((), (), "study_control_unavailable")

    monkeypatch.setattr(StudyFitRunner, "run", run)
    argv = [
        *_ARGUMENTS, "research-models", "--fit", "--evaluation-days", "245", "--folds", "6",
        "--confirm-days", "120", "--require-regimes", "--profiles", "v1,v3", "--trials", "window_500",
    ]
    assert Main(argv) == 1
    result = json.loads(capsys.readouterr().out)
    assert result["development_regimes"]["sufficient"]
    assert source.read == [(_CALENDAR[-450:-330], 0), (_CALENDAR[-450:-330], 120)]
    assert fits == [("v1", 250)] * 2 + [("v3", 250)] * 2
    assert result["confirmation_registration_hash"] is None
    assert Main([*_ARGUMENTS, "research-models", "--require-regimes"]) == 2


def test_high_level_output_is_external_idempotent_and_cannot_overlap_inputs(source, tmp_path, capsys):
    root = tmp_path / "data"
    root.mkdir()
    argv = [*_ARGUMENTS, "research-heat", "--evaluation-days", "1", "--evidence-dir", str(root), "--output"]
    assert Main([*argv, str(root / "bad.json")]) == 2
    assert not source.read and not (root / "bad.json").exists()
    path = tmp_path / "reports" / "summary.json"
    assert Main([*argv, str(path)]) == Main([*argv, str(path)]) == 1
    old = path.read_bytes()
    assert json.loads(old)["study"] == "heat"
    assert Main([*argv, str(path), "--features", "return_5d"]) == 2
    assert path.read_bytes() == old
    assert "artifact_conflict" in capsys.readouterr().out


@pytest.mark.parametrize("options", [
    ["--dates", _CALENDAR[-205].isoformat()], ["--dates", _LAST.isoformat(), _LAST.isoformat()],
    ["--evaluation-days", "0"], ["--profiles", "v1", "--window", "120"],
    ["--profiles", "v1", "--algorithms", "rankglu"], ["--features", "no_such_factor"],
    ["--folds", "13"], ["--confirm-days", "20"], ["--fit", "--confirm-days", "58"],
    ["--fit", "--profiles", "v5"], ["--fit", "--profiles", "v2,v5"],
    ["--trials", "bogus"], ["--trials", "rolling", "rolling"],
    ["--trials", "equal", "rolling", "no_risk", "probability"],
])
def test_reject_invalid_registration_before_reading_any_label(options, source, capsys):
    assert Main([*_ARGUMENTS, "research-models", *options]) == 2
    assert not source.read
    assert json.loads(capsys.readouterr().out)["error_code"] == "invalid_study_evidence"


def test_memory_and_cancellation_block_input_scan(source, tmp_path):
    plan = LoadResearchPlan(_CONFIG, _CONFIG / "strategy.json")
    command = DailyStudyCommand("heat", tmp_path, profiles=("v1", "v2", "v3"), fit=True)
    runner = StudyFitRunner(source, TrainingMemoryBudget(1), settings=StudySettingsFixture(), monotonic=lambda: 0, cpu_time=lambda: 0)
    def execute(cancel):
        return ExecuteDailyStudy(
            command, plan, source, runner, capacity_bytes=1, implementation_hash="1" * 64,
            diagnostics=None, cancel_requested=lambda: cancel, monotonic=lambda: 0.0,
        )
    with pytest.raises(ResearchCancelledError):
        execute(True)
    assert execute(False).gaps == ("study_memory_budget_insufficient",)
    assert not source.read


def test_confirmation_freezes_separate_passing_trials_before_reading_reserved_days(source, tmp_path, monkeypatch):
    plan = LoadResearchPlan(_CONFIG, _CONFIG / "strategy.json")
    command = DailyStudyCommand("models", tmp_path, profiles=("v1",), trials=("equal", "window_500", "features"),
                                fit=True, confirm_days=10)
    runner = StudyFitRunner(source, TrainingMemoryBudget(1), settings=StudySettingsFixture(), monotonic=lambda: 0, cpu_time=lambda: 0)
    consumed = []

    def compare(family, dates, identity, *unused, blocked=False):
        assert not blocked
        if family[0].change == "control":
            assert len(source.read) == 1 and dates == _CALENDAR[-265:-220]
        else:
            assert len(source.read) == 2 and dates == _CALENDAR[-215:-205]
            assert {(item.change, item.window, item.local_rule) for item in family} == {
                ("confirmation_control", 250, "full"),
                ("confirm_window", 500, "full"),
                ("confirm_local_rule", 250, "equal"),
            }
        consumed.append(identity)
        return tuple(daily_study.StudyExecution(item, (), 0, (), None) for item in family)

    monkeypatch.setattr(daily_study, "_execute_family", compare)
    monkeypatch.setattr(daily_study.StudyExecution, "passed",
                        property(lambda item: item.candidate.trial_key in {"equal", "window_500"}))
    result = ExecuteDailyStudy(
        command, plan, source, runner, capacity_bytes=3 * 1024**3, implementation_hash="e" * 64,
        diagnostics=None, cancel_requested=lambda: False, monotonic=lambda: 0.0,
    )
    assert len(consumed) == 4 and consumed[0] == consumed[1] != consumed[2] == consumed[3]
    assert consumed[0] == result.registration_hash and len(result.qualification.days) == 55
    assert consumed[2] == result.confirmation_hash


def test_rolling_weights_use_only_mature_fitting_spreads_and_stay_inside_bounds():
    rows = (LocalRanks("a", (100, 50, 0), 0), LocalRanks("b", (0, 50, 100), 10))
    assert MeasureLocalSpread(rows, (("a", True),)) is None
    spread = MeasureLocalSpread(rows, (("a", True), ("b", False)))
    assert spread == (100.0, 0.0, -100.0)
    assert ConstrainedLocalWeights((spread,)) == pytest.approx((0.6, 0.2, 0.2))
    assert ConstrainedLocalWeights(((0, 0, -1),)) is None


def test_model_trial_budget_and_frozen_window_controls(source, tmp_path):
    plan = LoadResearchPlan(_CONFIG, _CONFIG / "strategy.json")
    command = DailyStudyCommand("models", tmp_path, profiles=("v1", "v2", "v3"), fit=True)
    runner = StudyFitRunner(source, TrainingMemoryBudget(1), settings=StudySettingsFixture(), monotonic=lambda: 0, cpu_time=lambda: 0)
    families = daily_study._families(command, plan, runner)
    assert len(families) == 6
    assert all(family[0].change == "control" and len(family) <= 4 for family in families)
    assert tuple(family[0].window for family in families) == (250, 250, 250, 500, 250, 250)
    v2 = replace(command, profiles=("v2",))
    for request in (replace(v2, window=500), replace(v2, trials=("window_500",))):
        (control,), = daily_study._families(request, plan, runner)
        assert (control.target.strategy, control.window, control.change) == (Strategy.D25, 500, "control")
    with pytest.raises(ValueError, match="study_registration_invalid"):
        daily_study._families(replace(command, profiles=("v3", "v5")), plan, runner)
    candidate = replace(command, profiles=("v1",), trials=("logistic_interactions", "rolling", "heat_structure"))
    for control, interactions, structure, rolling in daily_study._families(candidate, plan, runner):
        assert len(interactions.factors) == 10 and structure.group == "E"
        assert rolling.local_rule == "rolling" and control.local_rule == "full"
    with pytest.raises(ValueError, match="budget_exceeded"):
        daily_study._families(replace(command, algorithms=(
            "logistic_interactions", "elastic_net", "logistic_experts", "logistic_daily_zscore",
        )), plan, runner)
    assert source.read == []


def test_an_unverified_company_publication_keeps_counts_and_disables_fitting(source, monkeypatch, capsys):
    days = source.days

    def damaged(dates, *, lookback):
        for day in days(dates, lookback=lookback):
            yield replace(day, qualification=replace(day.qualification, company_issue="company_publication_checksum_mismatch"))

    monkeypatch.setattr(source, "days", damaged)
    assert Main([*_ARGUMENTS, "research-heat", "--fit", "--evaluation-days", "1"]) == 1
    report = json.loads(capsys.readouterr().out)
    assert "company_publication_checksum_mismatch" in report["gaps"]
    assert report["qualification"]["requested_days"] == 1
    assert not any(row["metrics"] for row in report["results"])


def test_d25_v2_requires_prior_bars_in_addition_to_the_fitting_window_and_reserved_tail():
    plan = LoadResearchPlan(_CONFIG, _CONFIG / "strategy.json")
    candidate = StudyCandidate(
        "v2", plan.prediction_targets.for_profile("v2", Strategy.D25), "lightgbm",
        plan.study_windows("v2", Strategy.D25)[0], (), v2_history_sessions=plan.v2_history_sessions,
    )
    assert candidate.window == 500 and candidate.v2_history_sessions == 36

    def splits(size, count):
        calendar = _CALENDAR[:size]
        evaluation = StudyEvaluationDates(calendar, (), count, plan, strategies=frozenset((Strategy.D25,)))
        return RollingStudySplits(candidate, calendar, evaluation, 1, plan)

    for size in (800, 820, 855):
        assert not splits(size, 60)
    first, = splits(856, 60)
    assert first.fitting[0] == _CALENDAR[36] and len(first.fitting) == 500
    assert len(first.evaluation) == 60 and first.evaluation[-1] == _CALENDAR[650]
    assert not splits(800, 5) and len(splits(800, 4)) == 1


@pytest.mark.parametrize(("profile", "strategy", "factors", "prior"), (
    ("v1", Strategy.D25, (), 251),
    ("v2", Strategy.TOMORROW, (), 0),
    ("v2", Strategy.TOMORROW, ("market_breadth",), 0),
    ("v2", Strategy.TOMORROW, ("return_20d",), 20),
    ("v2", Strategy.D25, (), 31),
    ("v3", Strategy.D25, (), 61),
    ("v5", Strategy.TOMORROW, (), 61),
))
def test_study_calendar_uses_only_real_feature_history_and_configured_validation_periods(
    profile, strategy, factors, prior,
):
    plan = LoadResearchPlan(_CONFIG, _CONFIG / "strategy.json")
    plan = replace(plan, settings=replace(plan.settings, early_sessions=7, calibration_sessions=12))
    window = plan.study_windows(profile, strategy)[0]
    candidate = StudyCandidate(
        profile, plan.prediction_targets.for_profile(profile, strategy), "audit",
        window, factors, v2_history_sessions=31,
    )
    day = prior + window + 7 + 12 + 3 * 5
    split, = RollingStudySplits(candidate, _CALENDAR, (_CALENDAR[day],), 1, plan)
    assert split.fitting[0] == _CALENDAR[prior]
    assert len(split.early) == 7 and len(split.calibration) == 12
    assert not RollingStudySplits(candidate, _CALENDAR, (_CALENDAR[day - 1],), 1, plan)


def test_chronological_windows_reserve_every_embargo_and_refuse_partial_periods():
    plan = LoadResearchPlan(_CONFIG, _CONFIG / "strategy.json")
    candidate = StudyCandidate("v1", _TARGET, "logistic", 500, (), calibration="logistic_120")
    dates = StudyEvaluationDates(_CALENDAR, (), 61, plan, strategies=frozenset((_TARGET.strategy,)))
    splits = RollingStudySplits(candidate, _CALENDAR, dates, 3, plan)
    assert tuple(day for split in splits for day in split.evaluation) == dates
    for split in splits:
        assert (len(split.fitting), len(split.early), len(split.calibration)) == (500, 20, 120)
        periods = split.fitting, split.early, split.calibration, split.evaluation
        for before, after in zip(periods, periods[1:]):
            assert _CALENDAR.index(after[0]) - _CALENDAR.index(before[-1]) == 6
    assert RollingStudySplits(candidate, _CALENDAR, _CALENDAR[500:510], 1, plan) == ()


@pytest.mark.parametrize("board,multiplier", [(Board.MAIN, 1), (Board.STAR, 2), (Board.CHINEXT, 2)])
def test_heat_comparison_uses_unrounded_strict_thresholds_and_missing_structure_fails_closed(board, multiplier):
    for group, bound in zip("ABCD", (6, 8, 9, 9.5), strict=True):
        assert StudyHeatPasses(_row(_LAST, board=board, change=bound * multiplier), group)
        hot = _row(_LAST, board=board, change=bound * multiplier + 0.001)
        assert not StudyHeatPasses(hot, group) and StudyHeatPasses(hot, "E")
    hot = _row(_LAST, board=board, change=9 * multiplier)
    assert StudyHeatPasses(hot, "F")
    assert not StudyHeatPasses(replace(hot, history=(replace(hot.history[-1], raw_high=None),)), "F")
    assert not StudyHeatPasses(replace(hot, history=(replace(hot.history[-1], raw_high=200),)), "F")


def test_inconsistent_or_future_points_cannot_supply_an_anchor_or_determinate_label():
    row = _row(_LAST, i=1)
    assert row.hit(_TARGET) is True
    assert replace(row, tomorrow_raw_return_pct=4.99).hit(_TARGET) is None
    assert replace(row, confirmed_suspended=True).hit(_TARGET) is False
    with pytest.raises(ValueError, match="history_invalid"):
        replace(row, history=row.history * 2)
    with pytest.raises(ValueError, match="date_mismatch"):
        StudyDay(_LAST, (replace(row, eligible=False, history=(_row(_CALENDAR[-1]).history[0], None)),),
                 HistoryDayQualification(_LAST, HistoryCoverage(1, 1, 0)))


@pytest.fixture
def synthetic_fits(source, monkeypatch):
    executed = []

    def synthetic_run(self, candidate, splits, required, check):
        check()
        executed.append(candidate.identifier)
        forecasts = []
        for split in splits:
            for day in source.days(split.evaluation):
                signals = tuple(
                    StudySignal(row.code, row.board, row.industry, 1.0 - i / 10, 1.0 - i / 10, 100 - i)
                    for i, row in enumerate(day.rows) if StudyHeatPasses(row, candidate.group)
                )
                forecasts.append(StudyForecast(
                    day.trade_date, 0, signals,
                    tuple(StudyRealization(row.code, row.hit(candidate.target), row.realized(candidate.target.strategy))
                          for row in day.rows),
                    tuple(row.code for row in day.rows),
                    tuple((signal.code, signal.board, signal.industry) for signal in signals), (), (),
                ))
        return StudyRun(tuple(forecasts), (CalibrationReceipt("production", 1, 1, False, 8, 400, 10, 0.5),) * len(splits))
    monkeypatch.setattr(StudyFitRunner, "run", synthetic_run)
    return executed


@pytest.mark.parametrize("options", (("--window", "250"), ("--trials", "window_250")))
def test_tomorrow_only_never_requests_or_registers_d25_industry(
    source, synthetic_fits, monkeypatch, capsys, options,
):
    def history(*args, **kwargs):
        assert kwargs["current_industry_at"] is None
        return source

    monkeypatch.setattr(study_history, "StudyHistory", history)
    argv = [*_ARGUMENTS, "research-models", "--profiles", "v2", "--fit", "--evaluation-days", "2", *options]
    assert Main(argv) == 0
    original = json.loads(capsys.readouterr().out)
    source.industry_receipt = StudyIndustryReceipt(None, None, None, 0, 8, "industry_publication_missing")
    assert Main(argv) == 0
    report = json.loads(capsys.readouterr().out)
    assert len(synthetic_fits) == 2 and report["d25_industry_grouping"] is None
    assert not report["gaps"] and report["results"][0]["metrics"]
    assert report["registration_hash"] == original["registration_hash"]
    assert report["observed_input_hash"] == original["observed_input_hash"]


@pytest.mark.parametrize("sessions,count", ((800, 4), (856, 60)))
def test_d25_only_ignores_longer_tomorrow_embargo(source, synthetic_fits, tmp_path, sessions, count):
    plan = LoadResearchPlan(_CONFIG, _CONFIG / "strategy.json")
    plan = replace(plan, settings=replace(plan.settings, tomorrow_embargo_sessions=6))
    source.calendar = _CALENDAR[:sessions]
    command = DailyStudyCommand("models", tmp_path, profiles=("v2",), fit=True, window=500, evaluation_days=count)
    assert daily_study.DailyStudyNeedsIndustry(command, plan)
    runner = StudyFitRunner(source, TrainingMemoryBudget(1), settings=StudySettingsFixture(), monotonic=lambda: 0, cpu_time=lambda: 0)
    report = ExecuteDailyStudy(
        command, plan, source, runner, capacity_bytes=3 * 1024**3, implementation_hash="e" * 64,
        diagnostics=None, cancel_requested=lambda: False, monotonic=lambda: 0,
    )
    result, = report.results
    assert len(synthetic_fits) == 1 and result.metrics is not None and report.complete
    assert result.splits[0].fitting[0] == source.calendar[36]
    assert report.dates[-1] == source.calendar[-206]
    joint = frozenset((Strategy.TOMORROW, Strategy.D25))
    assert StudyEvaluationDates(source.calendar, (), count, plan, strategies=joint)[-1] == source.calendar[-207]


@pytest.mark.parametrize("pending", (False, True))
def test_heat_comparison_reranks_trainable_profiles_against_matching_controls(source, synthetic_fits, capsys, pending):
    source.pending_date = _LAST if pending else None
    executed = synthetic_fits
    assert Main([*_ARGUMENTS, "research-heat", "--evaluation-days", "2", "--folds", "2", "--fit"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert len(executed) == len(set(executed)) == len(report["results"]) == 36
    assert {row["profile"] for row in report["results"]} == {"v1", "v2", "v3"}
    control, _, expanded = report["results"][:3]
    assert control["heat_group"] == "B" and control["inference"] is None
    assert expanded["heat_group"] == "C" and expanded["metrics"]["entrants"]["hits"] == (1 if pending else 2)
    assert expanded["metrics"]["replaced"]["rows"] == 2
    metrics = expanded["metrics"]
    days = metrics["daily"]
    assert all(day["entrants"] is None and day["common_population"] is None for day in control["metrics"]["daily"])
    assert all(day["pre_heat_company_exclusions"] is None for day in days)
    for key in ("entrants", "replaced"):
        for field in ("rows", "hits", "pending"):
            assert sum(day[key][field] for day in days) == metrics[key][field]
    assert all(day["common_population"]["rows"] == 7 for day in days)
    if pending:
        assert days[-1]["net_seat_hits"] is metrics["net_seat_hits"] is None
        assert days[-1]["entrants"]["pending"] == days[-1]["replaced"]["pending"] == 1
        assert days[-1]["common_population"] == {"rows": 7, "hits": None, "control_hits": None, "mature_days": 0}
    else:
        assert sum(day["net_seat_hits"] for day in days) == metrics["net_seat_hits"]
    for field in ("rows", "hits", "control_hits", "mature_days"):
        known = (day["common_population"][field] for day in days)
        assert sum(value for value in known if value is not None) == metrics["common_population"][field]
    assert not expanded["development_passed"] and not report["return_validation_passed"]
