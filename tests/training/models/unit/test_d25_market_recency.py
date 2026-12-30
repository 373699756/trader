"""Market half-lives share only past fitting rows and are fixed before evaluation."""

import json
import sys
from collections.abc import Callable, Iterator
from dataclasses import replace
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import Mock

import numpy as np
import pytest
from numpy.typing import NDArray

from scripts.core.cli import ParseArguments
from scripts.core.contracts import DiagnosticResult
from scripts.core.projections import BuildReport
from scripts.training.models import d25_market_recency as study
from scripts.training.models.d25_market_recency import MarketPeriod, MarketPeriods, _Arm, _period_report
from tests.helpers.shared.configuration import RuntimeSettingsFixture
from tests.training.study_settings import StudySettingsFixture
from trader.download.domain.history_revision import HistoryTrainingPoint
from trader.recommendation.domain.market.models import Board
from trader.recommendation.domain.outcomes.prediction_target import PredictionTarget
from trader.recommendation.domain.publication.models import Strategy
from trader.recommendation.domain.scoring.profile_identity import ScoringProfileId
from trader.training.domain.evaluation.history_qualification import HistoryCoverage, HistoryDayQualification
from trader.training.domain.evaluation.study_inputs import StudyDay, StudyIndustryReceipt, StudySecurity
from trader.training.domain.evaluation.study_run import StudyRun
from trader.training.domain.evaluation.study_schedule import StudyCandidate, StudySplit
from trader.training.infra.memory_admission import TrainingMemoryBudget
from trader.training.infra.research import study_fit
from trader.training.infra.research.study_algorithms import StudyMatrix
from trader.training.infra.research.study_features import StudyFeatureRow, StudyPopulation
from trader.training.infra.research.study_fit import StudyFitRunner
from trader.training.infra.research.study_history import StudyHistory
from trader.training.infra.research.study_scoring import FitStudyScores
from trader.training.infra.research_settings import LoadResearchPlan


def test_market_tool_reports_both_periods_and_keeps_live_progress_separate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    action = ["training", "models", "d25-market-recency"]
    path = tmp_path / "progress.log"
    options = ["--config", str(tmp_path / "product" / "runtime.json"), "--progress-file", str(path)]
    definition, args = ParseArguments([*action, "--", *options])
    assert definition.worker == study.__name__ and args.command_timeout_seconds == 21_660
    with pytest.raises(SystemExit):
        ParseArguments([*action, "--report", str(path), "--", *options])
    with pytest.raises(SystemExit):
        ParseArguments([*action, "--command-timeout-seconds", "21661"])
    capsys.readouterr()
    monkeypatch.setattr(sys, "argv", ["worker", *args.native_arguments])
    runtime = Mock(project_root=tmp_path / "product")
    runtime.data_paths.root = tmp_path / "data"
    runtime.data_paths.history = runtime.data_paths.root / "history"
    monkeypatch.setattr(study, "LoadRuntimeSettings", Mock(return_value=runtime))
    summary = {"periods": ["sensitivity", "replication"], "production_authority": False}
    run = Mock(return_value=summary)
    monkeypatch.setattr(study, "_study", run)
    assert study.Main() == 0
    observed = path.read_text(encoding="utf-8")
    assert "checking published inputs" in observed and "study complete" in observed
    result = DiagnosticResult(definition.identity, 0, 1.0, json.loads(capsys.readouterr().out), None)
    checks = BuildReport(result.name, (result,))["checks"]
    assert isinstance(checks, list) and checks[0]["summary"] == summary
    with pytest.raises(FileExistsError):
        study.Main()
    assert path.read_text(encoding="utf-8") == observed
    monkeypatch.setattr(sys, "argv", ["worker", *options[:-1], str(runtime.data_paths.root / "progress.log")])
    with pytest.raises(ValueError, match="overlaps_product_checkout"):
        study.Main()
    run.assert_called_once()


def test_market_registration_binds_both_scripts_and_rechecks_after_comparison(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    entry = tmp_path / "d25_market_recency.py"
    metrics = tmp_path / "d25_market_metrics.py"
    entry.write_bytes(b"initial study")
    metrics.write_bytes(b"initial comparison")
    monkeypatch.setattr(study, "__file__", str(entry))
    split = StudySplit((date(2023, 1, 3),), (), (), (date(2023, 4, 28),))
    base = StudyCandidate("v2", PredictionTarget(Strategy.D25, 100), "lightgbm_market", 1, ())
    period = MarketPeriod("synthetic", (base,), (split,))
    days = tuple(HistoryDayQualification(day, HistoryCoverage(1, 1, 1), company_hash="a" * 64) for day in split.dates)
    source = Mock(spec=StudyHistory)
    source.calendar = split.dates
    source.snapshot_hash = "b" * 64
    source.industry_receipt = StudyIndustryReceipt("c" * 64, "d" * 64, None, 1, 0, None)
    source.days.return_value = (StudyDay(split.fitting[0], (), days[0]),)

    def replay(
        _jobs: object, _check: object, observe: Callable[[HistoryDayQualification], None], _consume: object
    ) -> None:
        for day in days:
            observe(day)

    runner = Mock(spec=StudyFitRunner)
    runner.run_market_folds.side_effect = replay
    comparison = Mock(return_value={})
    monkeypatch.setattr(study, "RequireHistoryRepackIdle", Mock())
    monkeypatch.setattr(study, "StudyHistory", Mock(return_value=source))
    monkeypatch.setattr(study, "MarketPeriods", Mock(return_value=(period,)))
    monkeypatch.setattr(study, "StudyFitRunner", Mock(return_value=runner))
    monkeypatch.setattr(study, "FittingMemoryCapacity", Mock(return_value=256 * 1024**2))
    monkeypatch.setattr(study, "version", Mock(return_value="fixture"))
    monkeypatch.setattr(study, "_period_report", comparison)
    runtime = RuntimeSettingsFixture()

    def report() -> dict[str, object]:
        return study._study(runtime.project_root / "config/runtime.json", runtime, float("inf"), Mock())

    original = report()
    assert report() == original
    metrics.write_bytes(b"changed comparison")
    revised = report()
    entry.write_bytes(b"changed study")
    current = report()
    for key in ("implementation", "registration"):
        assert len({original[key], revised[key], current[key]}) == 3
    comparison.side_effect = lambda *_: metrics.write_bytes(b"changed during comparison")
    with pytest.raises(ValueError, match="market_recency_implementation_changed"):
        report()


def test_market_dates_preserve_gap_and_do_not_select_a_winner_for_replication() -> None:
    config = Path(__file__).resolve().parents[4] / "config"
    plan = LoadResearchPlan(config, config / "strategy.json")
    first, last = date(2023, 4, 28), date(2024, 7, 24)
    calendar = tuple(first + timedelta(days=i) for i in range(-1100, 299)) + tuple(
        last + timedelta(days=i) for i in range(250)
    )
    initial, repeat = MarketPeriods(calendar, plan)
    assert [len(s.evaluation) for s in initial.splits + repeat.splits] == [60, 60, 60, 57, 58]
    assert initial.splits[0].evaluation[0] == first and repeat.splits[-1].evaluation[-1] == last
    assert calendar.index(repeat.splits[0].evaluation[0]) - calendar.index(initial.splits[-1].evaluation[-1]) == 6
    assert [c.algorithm for c in repeat.family] == ["lightgbm_market", "lightgbm_recent_market"]
    for split in initial.splits + repeat.splits:
        assert len(split.fitting) == 750 and len(split.calibration) == 20
        assert calendar.index(split.evaluation[0]) - calendar.index(split.calibration[-1]) == 6
    with pytest.raises(ValueError, match="calendar_incomplete"):
        MarketPeriods(tuple(d for d in calendar if d != first), plan)
    with pytest.raises(ValueError, match="outside_development_period"):
        MarketPeriods(calendar[:-50], plan)


def test_market_folds_share_read_only_blind_scores_and_forbid_new_industries(monkeypatch: pytest.MonkeyPatch) -> None:
    calendar = tuple(date(2020, 1, 1) + timedelta(days=i) for i in range(44))
    splits = tuple(StudySplit(
        calendar[i:i + 5], calendar[10 + i:11 + i], calendar[16 + i:36 + i], calendar[41 + i:42 + i],
    ) for i in (0, 1))
    base = StudyCandidate("v2", PredictionTarget(Strategy.D25, 100), "lightgbm_market", 5, ())
    family = (base, replace(base, algorithm="lightgbm_recent_market", change="algorithm"))
    period = MarketPeriod("test", family, splits)
    arms = tuple(_Arm(candidate) for candidate in family)
    observations: list[HistoryDayQualification] = []
    matrices: list[StudyMatrix] = []
    computed: list[date] = []

    def days(dates: tuple[date, ...], *, lookback: int) -> Iterator[StudyDay]:
        assert lookback == 36
        for day in dates:
            point = HistoryTrainingPoint(day, 100, 100)
            rows = tuple(StudySecurity(
                str(600000 + i), Board.MAIN if i < 4 else Board.STAR, (point,),
                "new" if day >= calendar[16] and i == 7 else "known", True, None, 2.0 * (i % 2),
            ) for i in range(8))
            yield StudyDay(day, rows, HistoryDayQualification(day, HistoryCoverage(listed=8, complete=8, eligible=8)))

    def population(day: StudyDay, *args: object, **kwargs: object) -> StudyPopulation:
        computed.append(day.trade_date)
        return StudyPopulation(tuple(
            StudyFeatureRow(row, (float(int(row.code) % 2),) * base.width, None) for row in day.rows
        ), 0, ())

    def fit(
        profile: ScoringProfileId, strategy: Strategy, algorithm: str, fitting: StudyMatrix, early: StudyMatrix,
        prediction: StudyMatrix, **kwargs: object,
    ) -> NDArray[np.float64]:
        assert all(not part.features.flags.writeable for part in (fitting, early, prediction))
        assert np.all(prediction.labels == -1) and np.all(np.isnan(prediction.returns_pct))
        assert np.all(prediction.industries[7::8] == -1)
        assert fitting.dates[0] == len(matrices) // 2
        matrices.append(prediction)
        return FitStudyScores(
            profile, strategy, algorithm, fitting, early, prediction, settings=StudySettingsFixture(), check=lambda: None,
        )

    def consume(split: StudySplit, candidate: StudyCandidate, run: StudyRun, control: StudyRun | None) -> None:
        assert (candidate == base) == (control is None)
        assert len(run.forecasts[0].signals) == 7 and run.receipts[0].rows == 140
        arms[family.index(candidate)].consume(split, run, control, base, (0.002, 0.005, 0.01))

    source = Mock(spec=StudyHistory)
    source.calendar = calendar
    source.universe_size = 8
    source.days.side_effect = days
    monkeypatch.setattr(study_fit, "BuildStudyPopulation", population)
    runner = StudyFitRunner(
        source, TrainingMemoryBudget(256 * 1024**2), settings=StudySettingsFixture(),
        monotonic=lambda: 0.0, cpu_time=lambda: 0.0, fit=fit,
    )
    runner.run_market_folds(tuple((s, family) for s in splits), Mock(), observations.append, consume)
    union = sorted(set(splits[0].dates + splits[1].dates))
    assert [item.trade_date for item in observations] == computed == union
    source.days.assert_called_once_with(tuple(union), lookback=36)
    assert matrices[0] is matrices[1] and matrices[2] is matrices[3] and matrices[0] is not matrices[2]
    report = json.loads(json.dumps(_period_report(period, arms, "test", Mock()), allow_nan=False))
    pair = report["paired"]["lightgbm_recent_market"]
    assert pair["overall"]["ties"] == pair["overall"]["priced_days"] == 2
    assert "regime_days_insufficient" in pair["inference"]["failures"]
    with pytest.raises(ValueError, match="study_market_plan_mismatch"):
        runner.run_market_folds(((splits[0], (base, replace(family[1], window=4))),), Mock(), Mock(), Mock())
    with pytest.raises(ValueError, match="study_market_plan_mismatch"):
        leaking = replace(splits[0], evaluation=calendar[40:41])
        runner.run_market_folds(((leaking, family),), Mock(), Mock(), Mock())
    assert source.days.call_count == 1


def test_market_replay_rebuilds_labels_and_industry_codes_for_later_partitions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calendar = tuple(date(2020, 1, 1) + timedelta(days=i) for i in range(82))
    # The first evaluation dates enter the next calibration and eventually the third fitting set.
    splits = tuple(StudySplit(
        calendar[i:i + 5], calendar[10 + i:11 + i], calendar[16 + i:36 + i], calendar[41 + i:43 + i],
    ) for i in (0, 8, 39))
    base = StudyCandidate("v2", PredictionTarget(Strategy.D25, 100), "lightgbm_market", 5, ())
    matrices: list[tuple[bytes, ...]] = []
    results: list[StudyRun] = []
    closed: list[bool] = []

    def days(dates: tuple[date, ...], *, lookback: int) -> Iterator[StudyDay]:
        try:
            for day in dates:
                point = HistoryTrainingPoint(day, 100, 100)
                rows = tuple(StudySecurity(
                    str(600000 + i), Board.MAIN, (point,),
                    "new" if i == 2 and day >= calendar[41] else "known", True, None,
                    None if i == 3 and day == calendar[41] else float(i % 2) * 2,
                ) for i in range(4))
                yield StudyDay(day, rows, HistoryDayQualification(day, HistoryCoverage(listed=4, complete=4, eligible=4)))
        finally:
            closed.append(True)

    def population(day: StudyDay, *args: object, **kwargs: object) -> StudyPopulation:
        return StudyPopulation(tuple(
            StudyFeatureRow(row, (float(i % 2), float(day.trade_date.day)) + (0.0,) * (base.width - 2), None)
            for i, row in enumerate(day.rows)
        ), 1, ())

    def fit(
        profile: ScoringProfileId, strategy: Strategy, algorithm: str, fitting: StudyMatrix, early: StudyMatrix,
        prediction: StudyMatrix, **kwargs: object,
    ) -> NDArray[np.float64]:
        matrices.append(tuple(
            column.tobytes() for part in (fitting, early, prediction)
            for column in (part.features, part.labels, part.returns_pct, part.dates, part.industries, part.regimes)
        ))
        assert np.all(prediction.labels == -1) and np.all(np.isnan(prediction.returns_pct))
        return np.where(prediction.industries < 0, np.nan, prediction.features[:, 0].astype(np.float64))

    def consume(split: StudySplit, candidate: StudyCandidate, run: StudyRun, control: StudyRun | None) -> None:
        results.append(run)

    source = Mock(spec=StudyHistory)
    source.calendar = calendar
    source.universe_size = 4
    source.days.side_effect = days
    monkeypatch.setattr(study_fit, "BuildStudyPopulation", population)
    runner = StudyFitRunner(
        source, TrainingMemoryBudget(256 * 1024**2), settings=StudySettingsFixture(),
        monotonic=lambda: 0.0, cpu_time=lambda: 0.0, fit=fit,
    )
    jobs = tuple((split, (base,)) for split in splits)
    runner.run_market_folds(jobs, Mock(), Mock(), consume)
    assert len(closed) == 1
    assert len(results[0].forecasts[0].signals) == 3
    assert results[1].receipts[0].rows == 76
    assert results[2].receipts[0].training_rows == 19 and len(results[2].forecasts[0].signals) == 4
    for job in jobs:
        runner.run_market_folds((job,), Mock(), Mock(), consume)
    assert matrices[:3] == matrices[3:] and results[:3] == results[3:]

    source.check_publication.side_effect = [None, ValueError("study_price_publication_changed")]
    with pytest.raises(ValueError, match="study_price_publication_changed"):
        runner.run_market_folds(jobs, Mock(), Mock(), consume)
    assert len(closed) == 5 and len(results) == 7
