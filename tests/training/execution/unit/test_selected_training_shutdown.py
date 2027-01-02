"""Selected training reports cleanup separately from committed profile results."""

import signal
import threading
from contextlib import contextmanager
from dataclasses import replace
from datetime import date, timedelta

import pytest

from scripts.core.reporting import ReadJsonReports
from tests.helpers.shared.configuration import RuntimeSettingsFixture, SQLitePolicyFixture
from tests.helpers.training.current_industry import CurrentIndustrySnapshotFixture
from tests.helpers.training.history_training_due import HistoryTrainingExpectationFixture
from tests.helpers.training.training_resources import TrainingResourceSettingsFixture, TrainingSampleSettingsFixture
from trader.infra import signal_cancellation
from trader.infra.progress_format import DisplayWidth
from trader.infra.progress_heartbeat import ProgressHeartbeat
from trader.infra.shutdown import ShutdownDeadline
from trader.infra.workers import BoundedExecutor
from trader.recommendation.domain.outcomes.prediction_target import PredictionTarget
from trader.recommendation.domain.publication.models import Strategy
from trader.recommendation.infra.settings.loading import LoadPredictionTargets
from trader.training.application.learned_rank_training import V1TrainingResult
from trader.training.application.profile_training import HeadTrainingResult, TrainingRunResult
from trader.training.application.selected_training import (
    RunSelectedTrainingTasks,
    SelectedD25IndustryUnavailable,
    SelectedTrainingOutcome,
    SelectedTrainingRun,
    SelectedTrainingTask,
    TrainingLocations,
)
from trader.training.domain.tomorrow_probability import (
    TomorrowProbabilityProfileResult,
    TomorrowProbabilityTrainingResult,
)
from trader.training.domain.training_date_coverage import TrainingDateCoverage
from trader.training.entrypoints import selected_training
from trader.training.entrypoints.report_output import TrainingReportOutput
from trader.training.entrypoints.training_progress import TrainingProgressLayout
from trader.training.infra.cpu_admission import TrainingCpuBudget
from trader.training.infra.memory_admission import TrainingMemoryBudget
from trader.training.infra.selected_training import SelectedTrainingAdapter

_CURRENT_INDUSTRY = CurrentIndustrySnapshotFixture(("000001", *(f"60000{number}" for number in range(6))))


@pytest.mark.parametrize(
    "profiles, strategy, reason, hint",
    (
        (("v1", "v2", "v3"), None, "current_industry_publication_expired", "./run.sh train v1,v2,v3 d25"),
        (("v1", "v3"), None, "current_industry_not_published", "./run.sh train v1,v3 d25"),
        (("v3",), Strategy.D25, "current_industry_publication_expired", "./run.sh train v3 d25"),
        (("v5",), Strategy.D25, "share_download_missing", "./run.sh train v5 d25"),
        (("v1",), None, "current_industry_snapshot_invalid", None),
    ),
)
def test_industry_failure_reports_separate_strategy_outcomes(
    tmp_path, monkeypatch, capsys, profiles, strategy, reason, hint,
):
    resources = TrainingResourceSettingsFixture()
    pool = BoundedExecutor(worker_count=len(profiles), queue_capacity=0, thread_name_prefix="selected-industry-fixture")
    target = PredictionTarget(Strategy.TOMORROW, 500)

    def train(operations, _executor):
        assert operations.request.strategy is strategy
        try:
            raise ValueError(reason)
        except ValueError as exc:
            if strategy is Strategy.D25:
                raise
            heads = tuple(
                TomorrowProbabilityProfileResult(
                    target, profile, TomorrowProbabilityTrainingResult(
                        "history", None if profile == "v5" else "model", "fixture",
                        reused=profile == "v2", failure="fit_failed" if profile == "v5" else None,
                    ),
                )
                for profile in profiles
            )
            raise SelectedD25IndustryUnavailable(heads, 1, 152) from exc

    monkeypatch.setattr(selected_training, "TrainSelectedProfiles", train)
    try:
        code = selected_training.RunSelectedTraining(
            RuntimeSettingsFixture(), profiles, executor=pool, memory_admission=TrainingMemoryBudget(1024),
            report_output=TrainingReportOutput(json_output=True),
            cpu_budget=TrainingCpuBudget(2, settings=resources.cpu), fanout_settings=resources.fanout,
            sample_settings=TrainingSampleSettingsFixture(),
            paths=TrainingLocations(tmp_path / "history", tmp_path / "models", tmp_path / "samples", tmp_path / "db"),
            sqlite_policy=SQLitePolicyFixture(), terminal_columns=180, strategy=strategy,
            load_expectation=HistoryTrainingExpectationFixture,
            prepare_training=lambda request: SelectedTrainingAdapter(
                request, sqlite_policy=SQLitePolicyFixture(), load_industry_snapshot=lambda _at: _CURRENT_INDUSTRY,
                clock=lambda: _CURRENT_INDUSTRY.observed_at,
                prediction_targets=LoadPredictionTargets(request.runtime.strategy_config_path),
                train_tomorrow=lambda *args, **kwargs: pytest.fail("fixture should not start fitting"),
            ),
        )
        captured = capsys.readouterr()
        summary, = ReadJsonReports(captured.out)
        text = "".join(line.strip() for line in captured.err.splitlines())
        assert code == 1 and summary["training_status"] == summary["status"] == "failed"
        assert summary["shutdown"]["completed"] and not pool.status().running
        assert summary["diagnostic"]["causes"][-1]["code"] == reason
        assert "D25 未开始" in text
        if hint:
            assert "./run.sh sync，" in text and "share/meta/" in text and hint in text
            assert "SelectedD25IndustryUnavailable" not in text
            assert ("已过期" if reason.endswith("expired") else "尚未发布") in text
        else:
            assert "./run.sh" not in text and reason in text
        if strategy is Strategy.D25:
            assert "明日结果" not in text and "tomorrow_probability" not in summary
        else:
            assert "明日结果" in text and "已训练 v1" in text
            assert summary["not_started"] == list(profiles)
            assert summary["history_reads_by_strategy"] == {
                "tomorrow": {"scans": 1, "rows": 152}, "d25": {"scans": 0, "rows": 0},
            }
            assert [head["profile"] for head in summary["tomorrow_probability"]] == list(profiles)
            if "v5" in profiles:
                assert "已训练 v1,v3" in text and "已复用 v2" in text and "失败 v5" in text
                assert summary["tomorrow_probability"][-1]["failure"] == "fit_failed"
    finally:
        pool.stop(wait=True, cancel_futures=True, deadline=ShutdownDeadline.start(2))


@pytest.mark.parametrize("terminal_columns", (None, 92))
@pytest.mark.parametrize("maintenance_failure", (False, True))
def test_selected_profiles_share_one_layout_and_report_brief_date_gaps_with_complete_json(
    tmp_path, monkeypatch, capsys, terminal_columns, maintenance_failure,
):
    resources = TrainingResourceSettingsFixture()
    width_reads = []
    layouts = []
    scopes = []
    reporter = selected_training.TrainingProgressPrinter
    report_notice = reporter.report_notice
    emit = TrainingReportOutput.emit

    def layout():
        width_reads.append(True)
        return TrainingProgressLayout(96)

    def output(**options):
        layouts.append(options["layout"])
        if options.get("start_heartbeat"):
            scopes.append(options["cancellation"])
        return reporter(**options)

    required = tuple(date(2026, 10, 1) + timedelta(days=index) for index in range(10))
    coverage = TrainingDateCoverage(
        Strategy.D25, "fitting", "sample_index", date(2026, 11, 6), date(2026, 11, 5),
        required, required[:1],
    )
    v1 = V1TrainingResult(
        "blocked", "fixture", "a" * 64, 0, failure_reasons=("coverage_insufficient",), date_coverage=(coverage,),
    )
    head = HeadTrainingResult(
        Strategy.D25, "blocked", "complete_manifest", "fixture", "a" * 64,
        1, 1, "", "", 0, 0, 0, ("coverage_insufficient",), date_coverage=(coverage,),
    )
    standard = TrainingRunResult("fixture", "a" * 64, 0, (head,))
    target = PredictionTarget(Strategy.D25, 200)

    def train(operations, _executor):
        outcomes = (SelectedTrainingOutcome("v1", v1), SelectedTrainingOutcome("v3", standard))
        for outcome in outcomes:
            operations.request.on_outcome(outcome)
        return SelectedTrainingRun(outcomes, 0, 0, d25_targets=(("v3", target),))

    def maintenance(*_args, selected_profile, selected_target, **_options):
        assert not scopes[0].watchdog_started
        assert selected_profile.profile_id == "v3" and selected_target == target
        if maintenance_failure:
            raise ValueError("fixture_maintenance_failed")
        return ()

    def notice(printer, stage, details, **options):
        if stage == "训练维护":
            assert scopes[0].watchdog_started
        return report_notice(printer, stage, details, **options)

    def write_report(reports, payload):
        assert scopes[0].watchdog_started
        return emit(reports, payload)

    monkeypatch.setattr(reporter, "report_notice", notice)
    monkeypatch.setattr(TrainingReportOutput, "emit", write_report)
    monkeypatch.setattr(selected_training, "ReadTrainingProgressLayout", layout)
    monkeypatch.setattr(selected_training, "TrainingProgressPrinter", output)
    monkeypatch.setattr(selected_training, "TrainSelectedProfiles", train)
    monkeypatch.setattr(selected_training, "EvaluateAllHistoryTrainingDue", maintenance)
    pool = BoundedExecutor(worker_count=2, queue_capacity=0, thread_name_prefix="selected-layout-fixture")
    try:
        code = selected_training.RunSelectedTraining(
            RuntimeSettingsFixture(), ("v1", "v3"), executor=pool,
            report_output=TrainingReportOutput(json_output=True),
            memory_admission=TrainingMemoryBudget(1024), cpu_budget=TrainingCpuBudget(2, settings=resources.cpu),
            fanout_settings=resources.fanout, sample_settings=TrainingSampleSettingsFixture(),
            paths=TrainingLocations(tmp_path / "history", tmp_path / "models", tmp_path / "samples", tmp_path / "maintenance.sqlite3"),
            sqlite_policy=SQLitePolicyFixture(), terminal_columns=terminal_columns,
            strategy=Strategy.D25, load_expectation=HistoryTrainingExpectationFixture,
            prepare_training=lambda request: SelectedTrainingAdapter(
                request, sqlite_policy=SQLitePolicyFixture(), load_industry_snapshot=lambda _at: _CURRENT_INDUSTRY,
                clock=lambda: _CURRENT_INDUSTRY.observed_at, prediction_targets=LoadPredictionTargets(request.runtime.strategy_config_path),
            ),
        )
        captured = capsys.readouterr()
        assert code == 1 and len(width_reads) == int(terminal_columns is None)
        assert len(layouts) == 3 and all(value is layouts[0] for value in layouts)
        assert all(DisplayWidth(line) <= (terminal_columns or 96) for line in captured.err.splitlines())
        text = "".join(line.strip() for line in captured.err.splitlines())
        assert text.count("D25·诊断拟合 有效1/10日") == 2
        assert "拟合2026-10-01至2026-10-10" in text
        assert "2026-10-08" not in text
        reports = ReadJsonReports(captured.out)
        assert reports[0]["date_coverage"][0]["missing_dates"] == [day.isoformat() for day in required[1:]]
        assert reports[1]["heads"][0]["date_coverage"] == reports[0]["date_coverage"]
        assert reports[1]["d25_target"]["identity"] == target.identity
        if maintenance_failure:
            assert "训练维护" in text and reports[1]["maintenance_failure"] == "ValueError"
            assert reports[1]["maintenance_diagnostic"]["causes"][0]["code"] == "fixture_maintenance_failed"
        else:
            assert reports[1]["maintenance"] == []
    finally:
        pool.stop(wait=True, cancel_futures=True, deadline=ShutdownDeadline.start(2))


@pytest.mark.parametrize(("execution", "cleanup", "watchdog_fails"), (
    *((execution, cleanup, False) for execution in ("ready", "failure", "cancelled")
      for cleanup in ("complete", "incomplete", "exception")),
    ("ready", "complete", True),
    ("ready", "incomplete", True),
    ("ready", "exception", True),
    ("notification_scope_failure", "exception", False),
))
def test_final_result_follows_shutdown_and_preserves_training_outcome(tmp_path, monkeypatch, capsys, execution, cleanup, watchdog_fails):
    runtime = RuntimeSettingsFixture()
    resources = TrainingResourceSettingsFixture()
    pool = BoundedExecutor(worker_count=1, queue_capacity=0, thread_name_prefix="selected-shutdown-fixture")
    stop_workers = pool.stop
    controllers = []
    forced = []
    previous_controller = signal_cancellation.ShutdownSignalController
    previous_cancellation = signal_cancellation.ManualCancellation
    start_thread = threading.Thread.start
    publish_result = selected_training.TrainingProgressPrinter.publish_result
    before_shutdown = []
    stop_deadlines = []
    published = tmp_path / "committed-model.json"
    published.write_bytes(b"committed model fixture")

    def controller(**options):
        created = previous_controller(**options)
        controllers.append(created)
        return created

    @contextmanager
    def cancellation(**options):
        with previous_cancellation(**options, force_exit=forced.append) as scope:
            yield scope

    def start(thread):
        if watchdog_fails and thread.name == "trader-shutdown-watchdog":
            raise RuntimeError("private watchdog startup detail")
        return start_thread(thread)

    def notify(progress, *args):
        if execution == "notification_scope_failure":
            raise BrokenPipeError("private notification detail")
        return publish_result(progress, *args)

    def train(operations, executor):
        result = V1TrainingResult("engineering_ready", "committed-run", "a" * 64, 0)
        outcome = SelectedTrainingOutcome("v1", result)
        if execution == "notification_scope_failure":
            @contextmanager
            def broken_scope():
                yield
                raise OSError("private source scope detail")

            with broken_scope():
                return RunSelectedTrainingTasks(
                    (SelectedTrainingTask("v1", frozenset(), lambda _rows: result),),
                    lambda _dates: pytest.fail("committed result must not open history"),
                    executor, lambda: False, settings=resources.fanout,
                    on_outcome=operations.request.on_outcome,
                )
        operations.request.on_outcome(outcome)
        if execution == "cancelled":
            signal.raise_signal(signal.SIGTERM)
            raise RuntimeError("private cancelled work detail")
        if execution == "failure":
            raise ValueError("fixture_training_failed")
        return SelectedTrainingRun((outcome,), 1, 123)

    def stop(**options):
        before_shutdown.append(capsys.readouterr().out)
        assert '"training_status"' not in before_shutdown[-1]
        deadline = options["deadline"]
        stop_deadlines.append(deadline)
        assert deadline is controllers[0].deadline
        assert options["wait"] and options["cancel_futures"]
        report = stop_workers(**options)
        assert report.completed
        if cleanup == "exception":
            raise OSError("private shutdown detail")
        return report if cleanup == "complete" else replace(report, completed=False, timed_out=True, detail="private pending resource detail")

    monkeypatch.setattr(signal_cancellation, "ShutdownSignalController", controller)
    monkeypatch.setattr(selected_training, "ManualCancellation", cancellation)
    monkeypatch.setattr(selected_training, "TrainSelectedProfiles", train)
    monkeypatch.setattr(threading.Thread, "start", start)
    monkeypatch.setattr(selected_training.TrainingProgressPrinter, "publish_result", notify)
    monkeypatch.setattr(pool, "stop", stop)
    try:
        code = selected_training.RunSelectedTraining(
            runtime, ("v1",), executor=pool, memory_admission=TrainingMemoryBudget(1024),
            report_output=TrainingReportOutput(json_output=True),
            cpu_budget=TrainingCpuBudget(2, settings=resources.cpu), fanout_settings=resources.fanout,
            sample_settings=TrainingSampleSettingsFixture(), paths=TrainingLocations(tmp_path / "history", tmp_path / "models", tmp_path / "samples", tmp_path / "maintenance.sqlite3"),
            sqlite_policy=SQLitePolicyFixture(),
            strategy=Strategy.D25, load_expectation=HistoryTrainingExpectationFixture,
            prepare_training=lambda request: SelectedTrainingAdapter(request, prediction_targets=LoadPredictionTargets(request.runtime.strategy_config_path), sqlite_policy=SQLitePolicyFixture(), load_industry_snapshot=lambda _observed: _CURRENT_INDUSTRY, clock=lambda: _CURRENT_INDUSTRY.observed_at),
        )
        reports = ReadJsonReports("".join(before_shutdown) + capsys.readouterr().out)
        summary = reports[-1]
        assert "schema_version" not in summary
        assert sum("profiles" in item and "training_status" in item for item in reports) == 1
        assert code == (130 if execution == "cancelled" else int(execution != "ready" or cleanup != "complete" or watchdog_fails))
        assert summary["status"] == ("cancelled" if execution == "cancelled" else "failed" if code else "completed")
        assert summary["training_status"] == ("completed" if execution == "ready" else "cancelled" if execution == "cancelled" else "failed")
        assert summary["shutdown"]["completed"] is (cleanup == "complete")
        assert set(summary["shutdown"]) == {"name", "completed", "timed_out", "cancelled_count", "failure", "watchdog_started", "watchdog_failure"}
        assert summary["shutdown"]["watchdog_started"] is not watchdog_fails
        assert summary["shutdown"]["watchdog_failure"] == ("ShutdownWatchdogStartError" if watchdog_fails else None)
        if cleanup == "exception":
            assert summary["shutdown"]["failure"] == "OSError"
        assert reports[0]["status"] == "engineering_ready"
        assert reports[0]["run_id"] == "committed-run"
        assert summary["results"][0]["exit_code"] == 0
        if execution == "notification_scope_failure":
            assert summary["failure"] == "OSError"
            expected_issue = {"stage": "outcome_notification", "error_type": "BrokenPipeError", "cause_type": None}
            for issue in (reports[0]["delivery_issues"][0], summary["results"][0]["delivery_issues"][0]):
                assert issue.pop("diagnostic")["causes"][0]["error_type"] == "BrokenPipeError"
                assert issue == expected_issue
        elif execution != "ready":
            assert summary["failure"] == ("RuntimeError" if execution == "cancelled" else "fixture_training_failed")
        assert published.read_bytes() == b"committed model fixture"
        assert len(stop_deadlines) == 1 and not pool.status().running
        assert forced == ([2] if watchdog_fails and cleanup != "complete" else [])
        assert "private" not in str(reports)
    finally:
        for current in controllers:
            current.mark_completed()
        stop_workers(cancel_futures=True, deadline=ShutdownDeadline.start(2))


@pytest.mark.parametrize(("progress_failure", "run_status"), (
    ("io", "ready"), ("incomplete", "ready"), ("cancelled", "ready"),
    ("io", "failed"), ("io", "cancelled"),
))
def test_returned_run_keeps_training_status_when_progress_cleanup_fails(tmp_path, monkeypatch, capsys, progress_failure, run_status):
    runtime = RuntimeSettingsFixture()
    resources = TrainingResourceSettingsFixture()
    pool = BoundedExecutor(worker_count=1, queue_capacity=0, thread_name_prefix="selected-progress-shutdown-fixture")
    previous_cancellation = signal_cancellation.ManualCancellation
    stop_progress = ProgressHeartbeat.stop
    scopes = []

    @contextmanager
    def cancellation(**options):
        with previous_cancellation(**options, force_exit=lambda _code: None) as scope:
            scopes.append(scope)
            yield scope

    def train(operations, _executor):
        result = V1TrainingResult("engineering_ready" if run_status == "ready" else "failed", "retained-run", "a" * 64, 0)
        outcome = SelectedTrainingOutcome("v1", None, "cancelled", True) if run_status == "cancelled" else SelectedTrainingOutcome("v1", result)
        operations.request.on_outcome(outcome)
        return SelectedTrainingRun((outcome,), 1, 123)

    def stop(heartbeat, deadline):
        report = stop_progress(heartbeat, deadline)
        assert report.completed
        if progress_failure == "io":
            heartbeat._error = BrokenPipeError("private progress detail")
            return report
        if progress_failure == "cancelled":
            signal.raise_signal(signal.SIGTERM)
        # The real thread has closed; the fixture separately exercises an incomplete close report.
        return replace(report, completed=False, timed_out=True, detail="fixture progress remains pending")

    monkeypatch.setattr(selected_training, "ManualCancellation", cancellation)
    monkeypatch.setattr(selected_training, "TrainSelectedProfiles", train)
    monkeypatch.setattr(ProgressHeartbeat, "stop", stop)
    try:
        code = selected_training.RunSelectedTraining(
            runtime, ("v1",), executor=pool, memory_admission=TrainingMemoryBudget(1024),
            report_output=TrainingReportOutput(json_output=True),
            cpu_budget=TrainingCpuBudget(2, settings=resources.cpu), fanout_settings=resources.fanout,
            sample_settings=TrainingSampleSettingsFixture(), paths=TrainingLocations(tmp_path / "history", tmp_path / "models", tmp_path / "samples", tmp_path / "maintenance.sqlite3"),
            sqlite_policy=SQLitePolicyFixture(),
            strategy=Strategy.D25, load_expectation=HistoryTrainingExpectationFixture,
            prepare_training=lambda request: SelectedTrainingAdapter(request, prediction_targets=LoadPredictionTargets(request.runtime.strategy_config_path), sqlite_policy=SQLitePolicyFixture(), load_industry_snapshot=lambda _observed: _CURRENT_INDUSTRY, clock=lambda: _CURRENT_INDUSTRY.observed_at),
        )
        reports = ReadJsonReports(capsys.readouterr().out)
        summary = reports[-1]
        assert summary["training_status"] == ("completed" if run_status == "ready" else run_status)
        assert code == (130 if progress_failure == "cancelled" or run_status == "cancelled" else 1)
        assert summary["status"] == ("cancelled" if code == 130 else "failed")
        assert summary["failure"] == ("BrokenPipeError" if progress_failure == "io" else "training_progress_shutdown_incomplete")
        assert summary["progress_shutdown"][0]["completed"] is (progress_failure == "io")
        assert summary["progress_shutdown"][0]["timed_out"] is (progress_failure != "io")
        assert summary["results"][0]["exit_code"] == (130 if run_status == "cancelled" else int(run_status != "ready"))
        assert reports[0]["status"] == ("engineering_ready" if run_status == "ready" else run_status)
        if run_status != "cancelled":
            assert reports[0]["run_id"] == "retained-run"
        assert summary["shutdown"]["completed"] and not pool.status().running
        assert "private" not in str(reports)
    finally:
        for scope in scopes:
            scope._controller.mark_completed()
        pool.stop(cancel_futures=True, deadline=ShutdownDeadline.start(2))
