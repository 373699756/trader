"""The four D25 V5 arms must share only the declared inputs and preserve blind prediction."""

import json
import sys
from collections.abc import Iterator
from dataclasses import replace
from datetime import date, timedelta
from functools import partial
from pathlib import Path
from unittest.mock import Mock

import numpy as np
import pytest
from numpy.typing import NDArray

from scripts.core.cli import ParseArguments
from scripts.training.models import d25_window_study as study
from tests.helpers.shared.configuration import RuntimeSettingsFixture
from trader.download.domain.history_revision import HistoryTrainingPoint
from trader.recommendation.domain.market.models import Board
from trader.recommendation.domain.publication.models import Strategy
from trader.recommendation.domain.scoring.profile_identity import ScoringProfileId
from trader.training.domain.evaluation.history_qualification import HistoryCoverage, HistoryDayQualification
from trader.training.domain.evaluation.study_inputs import StudyDay, StudyIndustryReceipt, StudySecurity
from trader.training.domain.evaluation.study_run import StudyRun
from trader.training.domain.evaluation.study_schedule import StudyCandidate, StudySplit
from trader.training.infra.memory_admission import TrainingMemoryBudget, TrainingMemoryRequestExceedsBudget
from trader.training.infra.research import study_fit
from trader.training.infra.research.study_algorithms import (
    IndustryFitCollector,
    StudyAlgorithmUnavailableError,
    StudyMatrix,
)
from trader.training.infra.research.study_features import StudyFeatureRow, StudyPopulation
from trader.training.infra.research.study_fit import StudyFitRunner
from trader.training.infra.research.study_history import StudyHistory
from trader.training.infra.research_settings import LoadResearchPlan

_CALENDAR = tuple(date(2025, 3, 27) + timedelta(days=i) for i in range(-410, 29)) + tuple(
    date(2025, 5, 13) + timedelta(days=i) for i in range(220)
)
_CONFIG = Path(__file__).resolve().parents[4] / "config"


def test_window_development_dates_are_fixed_and_isolated_before_reading_rows() -> None:
    plan = LoadResearchPlan(_CONFIG, _CONFIG / "strategy.json")
    jobs = study.WindowJobs(_CALENDAR, plan)
    assert [(c.window, c.algorithm) for c, _ in jobs] == [
        (120, "tcn"), (61, "tcn"), (250, "tcn"), (120, "tcn_no_sequence"),
    ]
    full = jobs[2][1]
    for candidate, split in jobs:
        assert split == replace(full, fitting=full.fitting[-candidate.window:])
        assert len(split.evaluation) == 30
        for end, start in (
            (split.fitting[-1], split.early[0]), (split.early[-1], split.calibration[0]),
            (split.calibration[-1], split.evaluation[0]),
        ):
            assert _CALENDAR.index(start) - _CALENDAR.index(end) == 6
    with pytest.raises(ValueError, match="calendar_incomplete"):
        study.WindowJobs(tuple(day for day in _CALENDAR if day != full.evaluation[1]), plan)
    with pytest.raises(ValueError, match="outside_development_period"):
        study.WindowJobs(_CALENDAR[:-15], plan)
    targets = plan.prediction_targets
    changed = replace(targets.v5, d25=replace(targets.v5.d25, threshold_bps=101))
    with pytest.raises(ValueError, match="d25_window_target_changed"):
        study.WindowJobs(_CALENDAR, replace(plan, prediction_targets=replace(targets, v5=changed)))


def test_window_runner_fits_only_declared_suffixes_and_keeps_failed_candidate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    jobs = study.WindowJobs(_CALENDAR, LoadResearchPlan(_CONFIG, _CONFIG / "strategy.json"))
    base, reference = jobs[0]
    source = Mock(spec=StudyHistory)
    source.calendar, source.universe_size = _CALENDAR, 8
    reads: list[date] = []
    predictions: list[StudyMatrix] = []
    results: list[StudyRun] = []

    def days(dates: tuple[date, ...], *, lookback: int) -> Iterator[StudyDay]:
        assert lookback == 61 or (lookback == 0 and dates == jobs[2][1].fitting[:1])
        for current in dates:
            point = HistoryTrainingPoint(current, 100, 100)
            rows = tuple(StudySecurity(
                str(600000 + i), Board.MAIN if i < 4 else Board.STAR, (point,), "known", True, None, 2.0 * (i % 2),
            ) for i in range(8))
            yield StudyDay(current, rows, HistoryDayQualification(
                current, HistoryCoverage(listed=8, complete=8, eligible=8), company_hash="c" * 64,
            ))

    def population(day: StudyDay, *args: object, **kwargs: object) -> StudyPopulation:
        rows = day.rows[:-1] if day.trade_date == reference.evaluation[0] else day.rows
        return StudyPopulation(tuple(
            StudyFeatureRow(row, (float(i),) * 365, None) for i, row in enumerate(rows)
        ), 0, ())

    def ranking_rows(day: StudyDay, *args: object) -> tuple[StudyFeatureRow, ...]:
        assert day.trade_date == reference.evaluation[0]
        return tuple(
            StudyFeatureRow(row, (float(i + 1),) * 5 + (float(i),) * 360, None) for i, row in enumerate(day.rows)
        )

    def fit(
        profile: ScoringProfileId, strategy: Strategy, algorithm: str, fitting: StudyMatrix,
        early: StudyMatrix, prediction: StudyMatrix, *, collect_industry: IndustryFitCollector, **kwargs: object,
    ) -> NDArray[np.float64]:
        candidate, split = jobs[len(predictions)]
        assert algorithm == candidate.algorithm
        assert tuple(_CALENDAR[i] for i in fitting.dates[::8]) == split.fitting
        assert tuple(_CALENDAR[i] for i in early.dates[::8]) == reference.early
        assert tuple(_CALENDAR[i] for i in np.unique(prediction.dates)) == reference.calibration + reference.evaluation
        for matrix in (fitting, early, prediction):
            assert not matrix.features.flags.writeable and matrix.sequences is not None
            assert not matrix.sequences.steps.flags.writeable and not matrix.sequences.offsets.flags.writeable
            values = matrix.sequences.batch(matrix.features, slice(0, 8))
            assert values.shape == (8, 365) and np.all(values == np.arange(8)[:, None])
        assert np.all(prediction.labels == -1) and np.isnan(prediction.returns_pct).all()
        assert prediction.sequences is not None
        start = 8 * len(reference.calibration) + 7
        extra = prediction.sequences.batch(prediction.features, slice(start, start + 8))
        assert np.all(extra[:, :5] == np.arange(1, 9)[:, None])
        assert np.all(extra[:, 5:] == np.arange(8)[:, None])
        predictions.append(prediction)
        if candidate.window == 61:
            raise StudyAlgorithmUnavailableError("study_industry_models_unavailable")
        collect_industry(0, np.arange(len(fitting.labels), dtype=np.intp), None)
        return np.asarray(prediction.features[:, 0] % 2, dtype=np.float64)

    def consume(candidate: StudyCandidate, split: StudySplit, run: StudyRun, control: StudyRun | None) -> None:
        assert (candidate, split) == jobs[len(results)]
        assert control is (results[0] if results else None)
        results.append(run)

    def observe(item: StudyDay, _population: StudyPopulation) -> None:
        reads.append(item.trade_date)

    monkeypatch.setattr(study_fit, "BuildStudyPopulation", population)
    monkeypatch.setattr(study_fit, "BuildV5RankingRows", ranking_rows)
    source.days.side_effect = days
    options = TrainingMemoryBudget(512 * 1024**2)
    runner = StudyFitRunner(source, options, monotonic=lambda: 0.0, cpu_time=lambda: 0.0, fit=fit, observe_population=observe)
    altered = replace(reference, calibration=reference.calibration[1:])
    with pytest.raises(ValueError, match="study_v5_window_plan_mismatch"):
        runner.run_v5_windows(((base, altered), *jobs[1:]), Mock(), consume)
    limited = StudyFitRunner(source, TrainingMemoryBudget(1024), monotonic=Mock(), cpu_time=Mock())
    with pytest.raises(TrainingMemoryRequestExceedsBudget):
        limited.run_v5_windows(jobs, Mock(), consume)
    source.days.assert_not_called()
    runner.run_v5_windows(jobs, Mock(), consume)
    source.days.assert_called_once_with(jobs[2][1].dates, lookback=61)
    assert tuple(reads) == jobs[2][1].dates
    assert len(predictions) == 4 and all(item is predictions[0] for item in predictions)
    assert results[1].unavailable == "study_industry_models_unavailable"
    assert results[0].forecasts == results[2].forecasts == results[3].forecasts
    first_day, second_day = results[0].forecasts[:2]
    assert len(first_day.signals) == 7 and first_day.pre_filter_signals and len(first_day.pre_filter_signals) == 8
    assert first_day.signals[0].raw == 0 and first_day.pre_filter_signals[0].raw == 1
    assert len(second_day.signals) == 8 and second_day.pre_filter_signals is None
    assert results[3].receipts[0].training_rows == 120 * 8

    # Exercise the report with the real date, fitting and selection paths. Only observations and logits are synthetic.
    predictions.clear()
    source.industry_receipt = StudyIndustryReceipt("a" * 64, "b" * 64, None, 8, 0, None)
    source.snapshot_hash = "d" * 64
    monkeypatch.setattr(study, "StudyHistory", Mock(return_value=source))
    monkeypatch.setattr(study, "StudyFitRunner", partial(StudyFitRunner, fit=fit))
    monkeypatch.setattr(study, "FittingMemoryCapacity", Mock(return_value=options.capacity_bytes))
    monkeypatch.setattr(study, "_require_network", Mock())
    monkeypatch.setattr(study, "RequireHistoryRepackIdle", Mock())
    monkeypatch.setattr(study, "version", Mock(return_value="fixture"))
    summary = study._study(_CONFIG / "runtime.json", RuntimeSettingsFixture(), float("inf"), Mock())
    report = json.loads(json.dumps(summary, allow_nan=False))
    assert report["production_authority"] is report["terminal_holdout_opened"] is False
    assert report["sample_days"] == 320 and len(report["evaluation"]) == 30
    assert report["unavailable"] == {jobs[1][0].identifier: "study_industry_models_unavailable"}
    assert report["industries"][base.identifier][0]["eligible"] == 240
    assert report["industries"][jobs[2][0].identifier][0]["entrants"] == 0
    assert report["comparison"]["arms"][base.identifier]["selected"]["rows"] == 180
    assert report["comparison"]["paired"][jobs[3][0].identifier]["overall"]["excess_days"] == 30
    assert report["target"] == base.target.identity and report["d25_industry_grouping"]["point_in_time"] is False
    assert report["windows"][base.identifier]["fitting"][-1] == 120
    assert report["seats"][base.identifier]["ranking_days"] == 30
    pair = report["seats"][jobs[3][0].identifier]
    assert "industry_changes" not in report["seats"][base.identifier]
    assert pair["industry_changes"]["slots"] == 180 and pair["industry_changes"]["industries"] == []
    assert all(cost["delta_net_pct"] == 0 for cost in pair["industry_changes"]["overall"]["costs"])
    assert pair["full_population_net_return_ndcg_at_6"]["improved"] is False
    assert pair["common_coverage"]["candidate"]["selected"] == 180
    assert all(not day["incoming"] and not day["outgoing"] for day in pair["daily"])
    source.check_industry_publication.assert_called()

    monkeypatch.setattr(study, "_implementation", Mock(side_effect=("original", "changed")))
    with pytest.raises(ValueError, match="d25_window_implementation_changed"):
        study._study(_CONFIG / "runtime.json", RuntimeSettingsFixture(), float("inf"), Mock())
    assert len(predictions) == 4


def test_missing_network_is_rejected_before_history_scan(monkeypatch: pytest.MonkeyPatch) -> None:
    source = Mock()
    monkeypatch.setattr(study, "StudyHistory", source)
    monkeypatch.setitem(sys.modules, "trader.training.infra.research.study_networks", None)
    with pytest.raises(ValueError, match="d25_window_network_import_failed") as failure:
        study._study(_CONFIG / "runtime.json", RuntimeSettingsFixture(), float("inf"), Mock())
    assert isinstance(failure.value.__cause__, ImportError)
    source.assert_not_called()


def test_window_progress_cannot_replace_other_outputs_and_failure_is_visible(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    action = ["training", "models", "d25-window-study"]
    path = tmp_path / "progress.log"
    options = ["--config", str(tmp_path / "product" / "runtime.json"), "--progress-file", str(path)]
    definition, args = ParseArguments([*action, "--", *options])
    assert definition.worker == study.__name__ and args.command_timeout_seconds == 10_860
    with pytest.raises(SystemExit):
        ParseArguments([*action, "--report", str(path), "--", *options])
    capsys.readouterr()
    monkeypatch.setattr(sys, "argv", ["worker", *args.native_arguments])
    assert study.Main() == 1
    assert json.loads(capsys.readouterr().out)["summary"]["reason"] == "V5 仅允许单独显式执行 train v5"
    assert not path.exists()
    monkeypatch.setattr(study, "ParseTrainingProfiles", Mock(return_value=("v5",)))
    runtime = Mock(project_root=tmp_path / "product")
    runtime.data_paths.root = tmp_path / "data"
    runtime.data_paths.history = runtime.data_paths.root / "history"
    monkeypatch.setattr(study, "LoadRuntimeSettings", Mock(return_value=runtime))
    run = Mock(return_value={"unavailable": {"trial": "study_fit_failed"}})
    monkeypatch.setattr(study, "_study", run)
    assert study.Main() == 1
    assert json.loads(capsys.readouterr().out)["summary"]["unavailable"]["trial"] == "study_fit_failed"
    observed = path.read_text(encoding="utf-8")
    assert study.Main() == 1
    assert json.loads(capsys.readouterr().out)["summary"]["reason"] == "FileExistsError"
    assert path.read_text(encoding="utf-8") == observed
    run.assert_called_once()
    monkeypatch.setattr(sys, "argv", ["worker", *options[:2]])
    for failure, reason in (
        (RuntimeError("company_publication_unreadable"), "company_publication_unreadable"),
        (StudyAlgorithmUnavailableError("study_sequence_evidence_changed"), "study_sequence_evidence_changed"),
        (RuntimeError("private path"), "RuntimeError"),
    ):
        run.side_effect = failure
        assert study.Main() == 1
        assert json.loads(capsys.readouterr().out)["summary"] == {"reason": reason}
