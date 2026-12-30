"""Run the daily selection comparisons on a synthetic calendar with injected model scores."""

import json
from collections.abc import Iterator
from dataclasses import replace
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Literal
from unittest.mock import Mock
from zoneinfo import ZoneInfo

import numpy as np
import pytest
from numpy.typing import NDArray

from scripts.training.models import tomorrow_downside, tomorrow_loss_weight
from scripts.training.models import tomorrow_selection_study as study
from tests.helpers.download.company.company_score_ledger import BuildCompanyFacts
from tests.helpers.download.configuration import CompanyEventPolicyFixture
from tests.helpers.shared.configuration import SQLitePolicyFixture
from trader.download.domain.company_events import CompanyRiskType
from trader.download.domain.history_reference import HistoryStEvidence
from trader.download.domain.history_revision import HistoryTrainingPoint
from trader.download.domain.prepared_reference import PreparedReference
from trader.download.domain.security_master import ListedSecurity
from trader.download.infra.reference_index import SQLiteReferenceIndex
from trader.recommendation.domain.market.models import Board
from trader.recommendation.domain.publication.models import Strategy
from trader.training.domain.evaluation.history_qualification import HistoryCoverage, HistoryDayQualification
from trader.training.domain.evaluation.study_inputs import StudyDay, StudySecurity
from trader.training.infra.memory_admission import TrainingMemoryBudget
from trader.training.infra.research import study_trees
from trader.training.infra.research.study_algorithms import StudyMatrix
from trader.training.infra.research.study_history import StudyHistory, _company
from trader.training.infra.research_settings import LoadResearchPlan

_CONFIG = Path(__file__).resolve().parents[4] / "config"
_CALENDAR = tuple(date(2025, 3, 27) + timedelta(days=i) for i in range(-870, 29)) + tuple(
    date(2025, 5, 13) + timedelta(days=i) for i in range(206)
)
_GAINS = (-5.0, -4.99999999, None, None, 0.0, 0.0, 2.0, 5.0, 6.0, 7.0)
_COSTS = (0.002, 0.005, 0.01)


def test_v5_study_rejected_before_history_loading(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setattr("sys.argv", ["worker", "--config", "missing.json", "--batch", "v5"])
    assert study.Main() == 1
    assert json.loads(capsys.readouterr().out)["summary"]["reason"] == "V5 仅允许单独显式执行 train v5"


def _volatility_calendar() -> tuple[date, ...]:
    first = date(2024, 11, 12)
    days = tuple(first + timedelta(days=i) for i in range(-870, 42 + 205))
    return tuple(d for d in days if not first <= d <= date(2024, 12, 23) or d.weekday() < 5)


def test_registered_selection_windows_share_evaluation_and_preserve_the_terminal_interval() -> None:
    plan = LoadResearchPlan(_CONFIG, _CONFIG / "strategy.json")
    v2, v1 = study.SelectionTrials(_CALENDAR, plan, "v1-v2")
    v5, = study.SelectionTrials(_CALENDAR, plan, "v5")
    assert v2.split.fitting[-500:] == v1.split.fitting
    assert v2.split.fitting[-120:] == v5.split.fitting
    assert v1.candidate.local_rule == "rolling" and v2.candidate.change == "up_minus_down"
    assert v5.candidate.factors == ("breadth_open_return_pct",)
    for trial, size in ((v1, 500), (v2, 750), (v5, 120)):
        split = trial.split
        assert trial.control.window == trial.candidate.window == len(split.fitting) == size
        assert len(split.early) == len(split.calibration) == 20
        assert split.evaluation == _CALENDAR[-235:-205]
        for end, start in (
            (split.fitting[-1], split.early[0]), (split.early[-1], split.calibration[0]),
            (split.calibration[-1], split.evaluation[0]), (split.evaluation[-1], _CALENDAR[-200]),
        ):
            assert _CALENDAR.index(start) - _CALENDAR.index(end) == 6
    with pytest.raises(ValueError, match="outside_development_period"):
        study.SelectionTrials(_CALENDAR[:-1], plan, "v1-v2")


def _history(monkeypatch: pytest.MonkeyPatch, read: Mock, calendar: tuple[date, ...]) -> study._History:
    def point(day: date, index: int) -> HistoryTrainingPoint:
        # One more missing feature on the first evaluation date changes all later score offsets.
        absent = index == 4 or (index == 5 and day == calendar[-235])
        return HistoryTrainingPoint(
            day, 100, 1_000_000, 100, 105, 95, 1000 + index, None if absent else 100,
            105, 95, 98 + 0.5 * index, 100, 1_000_000,
        )

    histories = tuple(tuple(point(day, i) for day in calendar) for i in range(len(_GAINS)))

    def days(source: StudyHistory, dates: tuple[date, ...], *, lookback: int) -> Iterator[StudyDay]:
        read(lookback)
        for day in dates:
            end = calendar.index(day) + 1
            rows = tuple(
                StudySecurity(
                    f"60000{i}" if i < 5 else f"68800{i}", Board.MAIN if i < 5 else Board.STAR,
                    histories[i][end - lookback - 1:end], "A", True, gain, None,
                    confirmed_suspended=i == 2,
                    company=(("financial_fraud_history", 1.0),) if i == 7 and day == calendar[-235] else (),
                )
                for i, gain in enumerate(_GAINS)
            )
            yield StudyDay(day, rows, HistoryDayQualification(day, HistoryCoverage(10, 10, 10), company_hash="a" * 64))

    def init(source: StudyHistory, *args: object, **kwargs: object) -> None:
        source.universe_size = len(_GAINS)
        source.calendar = calendar

    monkeypatch.setattr(StudyHistory, "__init__", init)
    monkeypatch.setattr(StudyHistory, "days", days)
    monkeypatch.setattr(StudyHistory, "check_publication", Mock())
    return study._History(_CONFIG, sqlite_policy=Mock(), cancel_requested=lambda: False)


@pytest.mark.parametrize("batch", ["v1-v2", "v5", "v2-volatility", "v2-loss-weight"])
def test_single_scan_aligns_targets_and_forecasts_without_training_models(
    batch: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    calendar = _volatility_calendar() if batch in ("v2-volatility", "v2-loss-weight") else _CALENDAR
    trials = study.SelectionTrials(calendar, LoadResearchPlan(_CONFIG, _CONFIG / "strategy.json"), batch)
    calls = []

    def scores(
        profile: str, strategy: Strategy, algorithm: str, fitting: StudyMatrix, early: StudyMatrix,
        prediction: StudyMatrix, **kwargs: object,
    ) -> NDArray[np.float64]:
        assert strategy is Strategy.TOMORROW and algorithm in ("logistic", "lightgbm", "tcn")
        assert np.all(prediction.labels == -1) and np.isnan(prediction.returns_pct).all()
        for matrix in (fitting, early, prediction):
            assert not matrix.features.flags.writeable and not matrix.labels.flags.writeable
        split = next(t.split for t in trials if t.control.profile == profile)
        assert np.array_equal(fitting.dates, np.repeat([calendar.index(day) for day in split.fitting], 8))
        assert len(early.labels) == 20 * 8 and len(prediction.labels) == 50 * 9 - 1
        assert fitting.labels[:8].tolist() == [0, 0, 0, 0, 0, 1, 1, 1]
        calls.append(profile)
        if profile == "v5":
            assert prediction.sequences is not None
            assert prediction.features.shape[1] == 5 + len(calls)
            if len(calls) == 2:
                # Five of ten eligible stocks advance, including all pre-filter observations in the denominator.
                for matrix in (fitting, early, prediction):
                    np.testing.assert_allclose(matrix.features[:, 6], 50 * matrix.features[:, 0], atol=1e-6)
        return prediction.features[:, 0].astype(np.float64)

    def losses(
        profile: str, strategy: Strategy, algorithm: str, fitting: StudyMatrix, early: StudyMatrix,
        prediction: StudyMatrix, **kwargs: object,
    ) -> NDArray[np.float64]:
        assert profile == "v2" and algorithm == "lightgbm"
        # The suspended row is a target miss but has no comparable downside label.
        for matrix, size in ((fitting, 750), (early, 20)):
            assert np.array_equal(matrix.labels, np.tile([1, 0, 0, 0, 0, 0, 0], size))
            assert matrix.returns_pct[:2].tolist() == [-5.0, -5.0]
        assert np.all(prediction.labels == -1) and np.isnan(prediction.returns_pct).all()
        return -prediction.features[:, 0].astype(np.float64)

    def weighted(
        algorithm: str, fitting: StudyMatrix, prediction: NDArray[np.float32], check: object,
        *, sample_weight: NDArray[np.float32],
    ) -> NDArray[np.float64]:
        assert algorithm == "lightgbm" and not sample_weight.flags.writeable
        assert fitting.returns_pct[:2].tolist() == [-5.0, -5.0]
        np.testing.assert_allclose(sample_weight, np.tile([2, 1, 1, 1, 1, 1, 1, 1], 750) * 8 / 9)
        assert fitting.labels[:8].tolist() == [0, 0, 0, 0, 0, 1, 1, 1]
        calls.append("weighted")
        return -prediction[:, 0].astype(np.float64)

    monkeypatch.setattr(study_trees, "TreeScores", weighted)
    monkeypatch.setattr(tomorrow_downside, "FitStudyScores", losses)
    read = Mock()
    source = _history(monkeypatch, read, calendar)
    evidence = study._Observations(trials, source)
    runner = study.SelectionRunner(
        source, TrainingMemoryBudget(16 * 1024**2), monotonic=lambda: 0.0, cpu_time=lambda: 0.0,
        fit=scores, observe_population=evidence.capture, evaluate_before_filters=True,
    )
    reports = runner.compare(
        trials,
        evidence,
        _COSTS,
        8 * 1024**2,
        lambda: None,
        identity="synthetic",
        implementation=study._implementation(),
    )
    result = json.loads(json.dumps(reports, allow_nan=False))
    read.assert_called_once_with(61 if batch == "v5" else 21)
    assert calls == {
        "v1-v2": ["v2", "v1"], "v2-volatility": ["v2"], "v5": ["v5", "v5"], "v2-loss-weight": ["v2", "weighted"],
    }[batch]
    assert evidence.admissions[0].vetoes == ("688007",)
    assert evidence.admissions[1].vetoes == ()
    for profile, arm in result.items():
        window = {"v1": 500, "v2": 750, "v5": 120}[profile]
        assert arm["partitions"]["fitting"]["matrix_rows"] == 8 * window
        assert arm["partitions"]["evaluation"]["matrix_rows"] == 269
        assert len(arm["comparison"]["daily"]) == 30
        diagnostics = arm["comparison"]["failure_analysis"]
        assert diagnostics["control_only"] and diagnostics["overall"]["sessions"] == 30
        assert sum(group["sessions"] for group in diagnostics["by_regime"].values()) == 30
        for i, day in enumerate(arm["comparison"]["daily"]):
            assert day["eligible"] == 10 and day["common_rankable"] == (7 if i == 0 else 9)
            assert len(day["control"]["seats"]) == len(day["candidate"]["seats"]) == 6
            if i == 0:
                for name in ("control", "candidate"):
                    assert "688007" not in day[name]["seats"]
                    assert day[name]["full_population_gap"] == "prediction_incomplete"
    if batch == "v2-volatility":
        trial, = trials
        assert trial.split.evaluation == calendar[-235:-205]
        assert trial.split.evaluation[0] == date(2024, 11, 12)
        assert trial.split.evaluation[-1] == date(2024, 12, 23)
        assert len(evidence.volatility) == 30 and not evidence.losses and not evidence.interactions
        assert result["v2"]["downside"] is None
        comparison = result["v2"]["comparison"]
        assert comparison["arms"]["candidate"]["ranking"] == "volatility_top20"
        assert comparison["common_brier_delta"] == 0
        assert comparison["daily"][0]["rank_bands"]["top20_unknown_volatility"] == 0
        assert comparison["replacement_days"] == 0
    if batch == "v2-loss-weight":
        assert len(evidence.losses) == 750 * 8
        assert evidence.losses[:8].tolist() == [1, 0, -1, 0, 0, 0, 0, 0]
        profile_report = result["v2"]
        assert profile_report["downside"] is None
        weights = profile_report["loss_weight"]
        assert weights["training_rows"] == 6000
        assert weights["close_losses_at_least_5pct"] == weights["unknown_returns"] == 750
        assert weights["normalized_other_weight"] == pytest.approx(8 / 9)
        assert weights["normalized_loss_weight"] == pytest.approx(16 / 9)
        assert not weights["calibration_weighted"]
        assert profile_report["training"][0]["rows"] == profile_report["training"][1]["rows"] == 160
        comparison = profile_report["comparison"]
        assert comparison["arms"]["candidate"]["ranking"] == "target_probability"
        assert comparison["rankable_downside_errors"] is None
    if batch == "v1-v2":
        first_view = evidence.scores[0]
        assert "688007" in dict(first_view.full) and "688007" not in dict(first_view.admitted.full)
        assert dict(first_view.full)["688006"] != dict(first_view.admitted.full)["688006"]
        assert result["v1"]["shared_matrix"] == result["v2"]["shared_matrix"]
        local, rolling = result["v1"]["training"]
        assert local["rolling_local_weights"] is None and len(evidence.spreads) == 60
        assert rolling["rolling_local_weights"] == pytest.approx([0.2, 0.2, 0.6])
        assert result["v2"]["downside"]["calibration"] == {"rows": 180, "known": 140, "losses": 20, "dates": 20}
        assert result["v2"]["downside"]["predicted_rows"] == 269
        first, second = result["v2"]["comparison"]["daily"][:2]
        assert first["candidate"]["seat_details"][0] == second["candidate"]["seat_details"][0]


def test_volatility_requires_twenty_completed_returns_and_excludes_signal_close() -> None:
    days = _volatility_calendar()[-256:-234]
    points = tuple(
        HistoryTrainingPoint(day, 150 if day == days[-1] else 100, 1_000_000) for day in days
    )
    complete = StudySecurity("600001", Board.MAIN, points, None, True, None, None)
    short = StudySecurity("600002", Board.MAIN, points[1:], None, True, None, None)
    assert study.ComputeStudyFactors((complete, short), ("volatility_20d",)) == ((0.0,), (None,))


def _independent_security(stamp: date) -> StudySecurity:
    at = datetime(stamp.year, stamp.month, stamp.day, 15, tzinfo=ZoneInfo("Asia/Shanghai"))
    company = _company(BuildCompanyFacts(at=at), None, at, CompanyEventPolicyFixture())
    assert company.announcements and not company.financial and dict(company.values)["risk_count"] == 0
    point = HistoryTrainingPoint(stamp, 100, 1_000_000, 100, 105, 95, 10_000, 100, 105, 95, 100, 100, 1_000_000)
    return StudySecurity(
        "600001", Board.MAIN, (point,), None, True, 5.0, None,
        announcements_visible=company.announcements, company=company.values,
    )


def test_independent_weighted_window_requires_new_dates_and_preserves_terminal_calendar() -> None:
    plan = LoadResearchPlan(_CONFIG, _CONFIG / "strategy.json")
    batch = "v2-loss-weight-independent"
    with pytest.raises(ValueError, match="independent_dates_unavailable"):
        study.SelectionTrials(_volatility_calendar(), plan, batch)
    cutoff = date(2026, 12, 25)
    past = tuple(cutoff - timedelta(days=i) for i in reversed(range(871)))
    future = tuple(
        session for i in range(1, 400)
        if (session := cutoff + timedelta(days=i)).weekday() < 5 and session != date(2027, 1, 1)
        and not date(2027, 2, 5) <= session <= date(2027, 2, 14)
    )
    calendar = past + future[:240]
    trial, = study.SelectionTrials(calendar, plan, batch)
    assert trial.split.evaluation == future[5:35]
    assert trial.split.evaluation[0] == date(2027, 1, 5) and trial.split.evaluation[-1] == date(2027, 2, 23)
    assert trial.split.calibration[-1] == cutoff
    assert trial.candidate == replace(trial.control, change="loss_weight_2x")
    with pytest.raises(ValueError, match="outside_development_period"):
        study.SelectionTrials(calendar[:-1], plan, batch)
    with pytest.raises(ValueError, match="independent_dates_unavailable"):
        study.SelectionTrials(past + future[1:], plan, batch)

    stamp = trial.split.evaluation[0]
    security = _independent_security(stamp)
    coverage = HistoryCoverage(1, 1, 1, official=1, matched=1, tomorrow_priced=1, announcements_visible=1)
    qualified = HistoryDayQualification(stamp, coverage, reference_hash="f" * 64, company_hash="a" * 64)
    day = StudyDay(stamp, (security,), qualified)
    target = trial.control.target
    required = frozenset({security.code})
    tomorrow_loss_weight.RequireIndependentDay(day, target, required)
    with pytest.raises(ValueError, match="independent_population_incomplete"):
        tomorrow_loss_weight.RequireIndependentDay(
            replace(day, qualification=HistoryDayQualification(stamp, HistoryCoverage(1, 1, 1))), target, required,
        )
    for result in (replace(security, tomorrow_return_pct=None), replace(security, tomorrow_raw_return_pct=4.9)):
        with pytest.raises(ValueError, match="independent_labels_incomplete"):
            tomorrow_loss_weight.RequireIndependentDay(replace(day, rows=(result,)), target, required)


def test_independent_day_rejects_missing_and_late_company_coverage_including_vetoed_names() -> None:
    at = datetime(2027, 1, 5, 15, tzinfo=ZoneInfo("Asia/Shanghai"))
    stamp = at.date()
    row = _independent_security(stamp)
    target = LoadResearchPlan(_CONFIG, _CONFIG / "strategy.json").prediction_targets.for_profile("v2", Strategy.TOMORROW)
    counts = HistoryCoverage(1, 1, 1, official=1, matched=1, tomorrow_priced=1)
    info = HistoryDayQualification(stamp, counts, reference_hash="f" * 64, company_hash="a" * 64)
    for facts in (None, BuildCompanyFacts(at=at + timedelta(microseconds=1))):
        evidence = _company(facts, None, at, CompanyEventPolicyFixture())
        assert not evidence.announcements and evidence.after_cutoff == (facts is not None)
        missing = replace(row, announcements_visible=evidence.announcements, company=evidence.values)
        coverage = replace(counts, company_after_cutoff=int(evidence.after_cutoff))
        day = StudyDay(stamp, (missing,), replace(info, coverage=coverage))
        with pytest.raises(ValueError, match="independent_company_incomplete"):
            tomorrow_loss_weight.RequireIndependentDay(day, target, frozenset({row.code}))

    # A complete receipt for one stock cannot cover another stock removed by a company risk.
    excluded = replace(
        row, code="600002", eligible=False, company_exclusions=(CompanyRiskType.MAJOR_ILLEGAL,),
        announcements_visible=False, company=(),
    )
    coverage = replace(counts, listed=2, complete=2, official=2, matched=2, announcements_visible=1, financial_visible=2)
    pair = StudyDay(stamp, (row, excluded), replace(info, coverage=coverage))
    with pytest.raises(ValueError, match="independent_company_incomplete"):
        tomorrow_loss_weight.RequireIndependentDay(pair, target, frozenset({row.code, excluded.code}))


def test_independent_day_checks_missing_preclose_before_the_stock_disappears_from_eligibility() -> None:
    stamp = date(2027, 1, 5)
    row = _independent_security(stamp)
    point = row.history[-1]
    assert point is not None
    missed = replace(row, code="600002", history=(replace(point, raw_preclose=None),), eligible=False)
    counts = HistoryCoverage(2, 2, 1, official=2, matched=2, preclose_missing=1, tomorrow_priced=1, announcements_visible=2)
    info = HistoryDayQualification(stamp, counts, reference_hash="f" * 64, company_hash="a" * 64)
    target = LoadResearchPlan(_CONFIG, _CONFIG / "strategy.json").prediction_targets.for_profile("v2", Strategy.TOMORROW)
    required = frozenset({row.code, missed.code})
    day = StudyDay(stamp, (row, missed), info)
    with pytest.raises(ValueError, match="independent_prices_incomplete"):
        tomorrow_loss_weight.RequireIndependentDay(day, target, required)

    # An observed, traded preceding session can supply the Tencent fallback. A count alone cannot.
    restored = replace(counts, eligible=2, tomorrow_priced=2, tencent_previous_close=1)
    prior = replace(point, trade_date=date(2027, 1, 4))
    actual = replace(missed, eligible=True, history=(prior, point))
    accepted = StudyDay(stamp, (row, actual), replace(info, coverage=restored))
    tomorrow_loss_weight.RequireIndependentDay(accepted, target, required)
    unsupported = replace(info, coverage=replace(counts, tencent_previous_close=1))
    with pytest.raises(ValueError, match="independent_prices_incomplete"):
        tomorrow_loss_weight.RequireIndependentDay(replace(day, qualification=unsupported), target, required)


@pytest.mark.parametrize(("name", "status", "excluded"), [
    ("*ST样本", "unknown", True), ("普通样本", "ever_st", True), ("普通样本", "unknown", False),
])
def test_independent_population_requires_the_signal_day_download_codes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str, status: Literal["unknown", "ever_st"], excluded: bool,
) -> None:
    at = datetime(2027, 1, 5, 14, 59, tzinfo=ZoneInfo("Asia/Shanghai"))
    stamp = at.date()
    first = ListedSecurity("600001", "甲", "main", date(2020, 1, 1), None, "fixture")
    other = replace(first, code="600002", name=name)
    future = replace(first, code="600003", listed_on=stamp + timedelta(days=1))
    records = (
        HistoryStEvidence(first.code, stamp, "unknown"), HistoryStEvidence(other.code, stamp, status),
        HistoryStEvidence(future.code, stamp, "unknown"),
    )
    reference = PreparedReference((first, other, future), records, at, (stamp,))
    index = SQLiteReferenceIndex(tmp_path / "reference.sqlite3", sqlite_policy=SQLitePolicyFixture())
    index.publish(reference, records, completion_clock=lambda: at)
    # A later publication would remove the first code from the download even though it was required at 15:00.
    later = replace(reference, official_universe=(replace(first, name="ST甲"), other, future))
    index.publish(later, records, completion_clock=lambda: at + timedelta(minutes=2))

    def init(source: StudyHistory, *args: object, **kwargs: object) -> None:
        source._references = index

    monkeypatch.setattr(StudyHistory, "__init__", init)
    source = study._History(tmp_path, sqlite_policy=SQLitePolicyFixture(), cancel_requested=lambda: False)
    coverage = HistoryCoverage(1, 1, 1, official=2, matched=1, tomorrow_priced=1, st_unknown=1, announcements_visible=1)
    info = HistoryDayQualification(stamp, coverage, reference_hash=reference.identity, company_hash="a" * 64)
    row = _independent_security(stamp)
    day = StudyDay(stamp, (row,), info)
    target = LoadResearchPlan(_CONFIG, _CONFIG / "strategy.json").prediction_targets.for_profile("v2", Strategy.TOMORROW)
    required = source.required_codes(day)
    if excluded:
        assert required == {first.code}
        tomorrow_loss_weight.RequireIndependentDay(day, target, required)
        # Equal counts cannot hide a substituted code.
        wrong = replace(day, rows=(replace(row, code=other.code),))
        with pytest.raises(ValueError, match="independent_population_incomplete"):
            tomorrow_loss_weight.RequireIndependentDay(wrong, target, source.required_codes(wrong))
    else:
        assert required == {first.code, other.code}
        with pytest.raises(ValueError, match="independent_population_incomplete"):
            tomorrow_loss_weight.RequireIndependentDay(day, target, required)
    with pytest.raises(ValueError, match="independent_reference_unavailable"):
        source.required_codes(replace(day, qualification=replace(info, reference_hash=later.identity)))


def test_actual_weighted_tree_changes_only_the_loss_class_and_rejects_misaligned_weights() -> None:
    # With constant features the raw score equals the log odds of the weighted training labels.
    features = np.ones((80, 6), dtype=np.float32)
    indices = np.zeros(80, dtype=np.int32)
    labels = np.tile(np.array([1, 0, 0, 0], dtype=np.int8), 20)
    returns = np.tile(np.array([5, -5, 1, -1], dtype=np.float32), 20)
    fitting = StudyMatrix(features, labels, returns, indices, indices, np.zeros(80, dtype=np.int8))
    losses = np.tile(np.array([0, 1, 0, 0], dtype=np.int8), 20)
    fit = tomorrow_loss_weight.PrepareLossWeightedTree(fitting, losses)
    control = study_trees.TreeScores("lightgbm", fitting, features[:1], lambda: None)
    weighted = study_trees.TreeScores("lightgbm", fitting, features[:1], lambda: None, sample_weight=fit.weights)
    np.testing.assert_allclose(control, np.log(1 / 3))
    np.testing.assert_allclose(weighted, np.log(1 / 4))
    with pytest.raises(ValueError, match="loss_rows_misaligned"):
        tomorrow_loss_weight.PrepareLossWeightedTree(fitting, losses[::-1])
    with pytest.raises(ValueError, match="tree_weights_invalid"):
        study_trees.TreeScores("lightgbm", fitting, features[:1], lambda: None, sample_weight=fit.weights[1:])
