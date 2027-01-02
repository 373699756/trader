"""Main-thread cancellation and independent selected-profile result projection."""

from __future__ import annotations

import time
from collections.abc import Callable
from concurrent.futures import CancelledError
from contextlib import ExitStack
from dataclasses import asdict, replace
from datetime import datetime
from threading import Lock
from zoneinfo import ZoneInfo

from trader.infra.process_memory import ReadProcessPeakRssBytes
from trader.infra.settings import RuntimeSettings
from trader.infra.shutdown import ShutdownStep
from trader.infra.signal_cancellation import ManualCancellation, ManualCancellationScope
from trader.infra.sqlite_policy import SQLiteIoPolicy
from trader.infra.workers import ManagedWorkerExecutor, WorkerFutureExecutor
from trader.recommendation.domain.publication.models import Strategy
from trader.recommendation.domain.scoring.profile_identity import (
    TOMORROW_PROBABILITY_SCORE_SCALE,
    RankingSource,
    ScoringProfileId,
    TomorrowScoreScale,
)
from trader.training.application.error_diagnostics import CaptureTrainingError, TrainingErrorDiagnostic
from trader.training.application.profile_training import TrainingRunResult
from trader.training.application.resources import (
    TrainingFanoutSettings,
    TrainingMemoryAdmissionPort,
    TrainingSampleSettings,
)
from trader.training.application.selected_training import (
    SelectedD25IndustryUnavailable,
    SelectedProfileResult,
    SelectedTrainingOutcome,
    SelectedTrainingPort,
    SelectedTrainingRun,
    TrainingLocations,
    TrainSelectedProfiles,
)
from trader.training.application.training_diagnostics import BuildTrainingOperationIssue
from trader.training.application.training_progress import CancellableTrainingProgress
from trader.training.domain.model_publication import HeadTrainingStatus
from trader.training.domain.tomorrow_probability import TomorrowProbabilityProfileResult
from trader.training.entrypoints.profile_training import (
    ProjectLearnedRankTrainingResult,
    ProjectProfileTrainingResult,
    ProjectTrainingIndustryCoverage,
    ProjectTrainingOperationIssues,
    TrainingDateCoverageSummary,
    TrainingDateRangeSummary,
)
from trader.training.entrypoints.report_output import ProjectTrainingError, TrainingErrorSummary, TrainingReportOutput
from trader.training.entrypoints.training_progress import (
    ReadTrainingProgressLayout,
    TrainingProgressLayout,
    TrainingProgressPrinter,
)
from trader.training.entrypoints.training_timing_projection import ProjectTrainingExecutionTiming
from trader.training.infra.cpu_admission import TrainingCpuBudget
from trader.training.infra.d25.contracts import StandardD25Profile
from trader.training.infra.execution_timing import TrainingExecutionMeasurements
from trader.training.infra.history.history_training_due import EvaluateAllHistoryTrainingDue
from trader.training.infra.history.history_training_expectation import HistoryTrainingExpectation
from trader.training.infra.history.history_training_projection import ProjectHeadTrainingStatus
from trader.training.infra.model_bundles.contracts import TrainedProfileContract
from trader.training.infra.probability_calibration import EncodeProbabilityCalibration
from trader.training.infra.selected_training import (
    SelectedTrainingRequest,
)
from trader.training.infra.training_settings import LoadD25TrainingSettings


def RunSelectedTraining(
    runtime: RuntimeSettings,
    profiles: tuple[ScoringProfileId, ...],
    *,
    executor: ManagedWorkerExecutor,
    memory_admission: TrainingMemoryAdmissionPort,
    cpu_budget: TrainingCpuBudget,
    fanout_settings: TrainingFanoutSettings,
    sample_settings: TrainingSampleSettings,
    paths: TrainingLocations,
    sqlite_policy: SQLiteIoPolicy,
    prepare_training: Callable[[SelectedTrainingRequest], SelectedTrainingPort[SelectedProfileResult]],
    load_expectation: Callable[[TrainedProfileContract, datetime], HistoryTrainingExpectation],
    memory_capacity_bytes: int | None = None,
    started_at: float | None = None,
    terminal_columns: int | None = None,
    report_output: TrainingReportOutput | None = None,
    strategy: Strategy | None = None,
) -> int:
    started = time.monotonic()
    layout = ReadTrainingProgressLayout() if terminal_columns is None else TrainingProgressLayout(terminal_columns)
    command = TrainingProgressPrinter(command_label="train", started_at=started_at, layout=layout)
    reports = TrainingReportOutput() if report_output is None else report_output
    progress = _ProfileProgress(profiles, reports)
    measurements: TrainingExecutionMeasurements | None = None
    run: SelectedTrainingRun[SelectedProfileResult] | None = None
    training_code: int | None = None
    interrupted = True
    with ManualCancellation(timeout_seconds=runtime.pipeline.shutdown_timeout_seconds) as cancelled:
        try:
            _report_resources(command, profiles, cpu_budget, memory_capacity_bytes, fanout_settings)
            measurements = TrainingExecutionMeasurements(profiles, time.monotonic)
            if strategy is not Strategy.TOMORROW:
                executor.start()
            with ExitStack() as scope:
                progress.open(scope, command, cancelled)
                request = SelectedTrainingRequest(
                    runtime, profiles, progress.channels(cancelled), cancelled.is_set, memory_admission, paths,
                    progress.report_outcome, cpu_budget=cpu_budget, fanout_settings=fanout_settings,
                    sample_settings=sample_settings, measurements=measurements,
                    memory_capacity_bytes=memory_capacity_bytes, begin_shutdown=cancelled.shutdown_deadline,
                    strategy=strategy,
                )
                run = TrainSelectedProfiles(prepare_training(request), WorkerFutureExecutor(executor))
                _report_tomorrow(command, run.tomorrow_probability)
                if run.timing is not None:
                    for timing in run.timing.profiles:
                        progress.output_for(timing.profile).report_d25_timing(timing)
                # Closing the first heartbeat starts the shared shutdown deadline.
                # Finish maintenance reads first, but keep report writes under that deadline.
                maintenance = _check_maintenance(run, request, sqlite_policy, load_expectation)
                # Preserve the actual training result if a heartbeat fails on context exit.
                training_code = _training_code(run, cancelled)
            training_code = None
            codes = _emit_profiles(progress, run, maintenance)
            code = 130 if cancelled.is_set() or 130 in codes else int(
                any(not head.result.ready for head in run.tomorrow_probability) or any(codes)
            )
            summary = _project_run(run, request, codes)
            interrupted = False
        except (KeyboardInterrupt, InterruptedError, CancelledError) as exc:
            cancelled.set()
            code = 130
            summary = _interrupted_summary(profiles, measurements, type(exc).__name__)
        except (OSError, RuntimeError, ValueError) as exc:
            code = 130 if cancelled.is_set() else 1
            summary = _failure_summary(profiles, measurements, exc, command, strategy, cancelled.is_set())
        finally:
            shutdown, shutdown_error = _stop_executor(executor, cancelled)
        if interrupted:
            progress.complete_partial_reports(run, summary)
        return _finish_command(
            summary, code, training_code, started, progress, command, cancelled, shutdown, shutdown_error,
        )


def _report_resources(
    command: TrainingProgressPrinter,
    profiles: tuple[ScoringProfileId, ...],
    cpu_budget: TrainingCpuBudget,
    memory_capacity_bytes: int | None,
    fanout_settings: TrainingFanoutSettings,
) -> None:
    command.report_notice("资源预检", (
        f"可用CPU {cpu_budget.available_cpus} | 拟合总线程预算 {cpu_budget.capacity} "
        f"| 原生库基线线程 {cpu_budget.native_threads} | 档位 {','.join(profiles)} "
        f"| 拟合内存预算 {memory_capacity_bytes if memory_capacity_bytes is not None else '未提供'}字节 "
        f"| 扫描批次 {fanout_settings.batch_rows}行 | 每档队列 {fanout_settings.queue_batches}批"
    ), state="完成")


class _ProfileProgress:
    """Keep worker notifications until the command can emit each profile's report once."""

    def __init__(self, profiles: tuple[ScoringProfileId, ...], reports: TrainingReportOutput) -> None:
        self.profiles = profiles
        self.reports = reports
        self.outputs: list[TrainingProgressPrinter] = []
        self._observed: list[SelectedTrainingOutcome[SelectedProfileResult]] = []
        self._reported: set[ScoringProfileId] = set()
        self._lock = Lock()

    def open(self, scope: ExitStack, command: TrainingProgressPrinter, cancelled: ManualCancellationScope) -> None:
        for profile in self.profiles:
            output = TrainingProgressPrinter(
                command_label=f"train·{profile.upper()}", started_at=command.started_at,
                start_heartbeat=True, cancellation=cancelled, layout=command.layout,
            )
            self.outputs.append(scope.enter_context(output))

    def channels(self, cancelled: ManualCancellationScope) -> tuple[CancellableTrainingProgress, ...]:
        return tuple(CancellableTrainingProgress(output, cancelled.is_set) for output in self.outputs)

    def output_for(self, profile: ScoringProfileId) -> TrainingProgressPrinter:
        return self.outputs[self.profiles.index(profile)]

    def report_outcome(self, outcome: SelectedTrainingOutcome[SelectedProfileResult]) -> None:
        observed = outcome
        try:
            _notify_outcome(self.output_for(outcome.profile), outcome)
        except (OSError, RuntimeError, TypeError, ValueError) as exc:
            issue = BuildTrainingOperationIssue("outcome_notification", exc)
            observed = replace(outcome, delivery_issues=(*outcome.delivery_issues, issue))
            raise
        finally:
            with self._lock:
                self._observed.append(observed)

    def emit(self, outcome: SelectedTrainingOutcome[SelectedProfileResult], payload: dict[str, object]) -> None:
        output = self.output_for(outcome.profile)
        payload["stage_seconds"] = dict(output.stage_durations)
        _report_issues(outcome, output)
        self.reports.emit(payload)
        self._reported.add(outcome.profile)

    def complete_partial_reports(
        self, run: SelectedTrainingRun[SelectedProfileResult] | None, summary: dict[str, object],
    ) -> None:
        with self._lock:
            outcomes = run.outcomes if run is not None else tuple(self._observed)
        summary["results"] = [_outcome_summary(outcome, _outcome_code(outcome)) for outcome in outcomes]
        for outcome in outcomes:
            if outcome.profile not in self._reported:
                self.emit(outcome, _project_outcome(outcome))


def _notify_outcome(
    output: TrainingProgressPrinter, outcome: SelectedTrainingOutcome[SelectedProfileResult],
) -> None:
    result = outcome.result
    if outcome.cancelled:
        output.publish_cancelled()
        return
    if result is None:
        reason = TrainingErrorSummary(outcome.diagnostic) if outcome.diagnostic is not None else outcome.failure
        output.publish_result("failed", reason)
        return
    if isinstance(result, TrainingRunResult):
        reasons = tuple(reason for head in result.heads for reason in head.failure_reasons)
        coverage = tuple(item for head in result.heads for item in head.date_coverage)
        diagnostics = tuple((head.strategy.value, head.diagnostic) for head in result.heads)
    else:
        reasons = result.failure_reasons
        coverage = result.date_coverage
        diagnostics = (("全局", result.diagnostic),)
    coverage_summary = TrainingDateCoverageSummary(coverage)
    range_summary = TrainingDateRangeSummary(coverage)
    if range_summary:
        output.report_notice("日期范围", range_summary, state="完成")
    details = (*dict.fromkeys(reasons), *((coverage_summary,) if coverage_summary else ()))
    output.publish_result(result.status, "; ".join(details) or None)
    for head_name, diagnostic in diagnostics:
        if diagnostic is not None:
            output.report_notice("错误定位", f"{head_name}；{TrainingErrorSummary(diagnostic)}", state="失败")


def _report_tomorrow(command: TrainingProgressPrinter, heads: tuple[TomorrowProbabilityProfileResult, ...]) -> None:
    for head in heads:
        target = head.target.threshold_bps / 100
        result = head.result
        shortfall = result.window_shortfall
        window = "" if shortfall is None else f" | 可用/所需日 {shortfall.available_days}/{shortfall.required_days}"
        command.report_notice(
            f"Tomorrow ≥{target:g}%模型",
            f"{head.profile} | {result.failure or result.algorithm or '模型未就绪'}{window}",
            state="完成" if result.ready else "失败",
        )


def _outcome_code(outcome: SelectedTrainingOutcome[SelectedProfileResult]) -> int:
    if outcome.cancelled:
        return 130
    return int(outcome.result is None or outcome.result.status != "engineering_ready")


def _training_code(run: SelectedTrainingRun[SelectedProfileResult], cancelled: ManualCancellationScope) -> int:
    if cancelled.is_set() or any(outcome.cancelled for outcome in run.outcomes):
        return 130
    return int(any(not head.result.ready for head in run.tomorrow_probability) or any(map(_outcome_code, run.outcomes)))


_MaintenanceResult = tuple[HeadTrainingStatus, ...] | TrainingErrorDiagnostic | None


def _check_maintenance(
    run: SelectedTrainingRun[SelectedProfileResult],
    request: SelectedTrainingRequest,
    sqlite_policy: SQLiteIoPolicy,
    load_expectation: Callable[[TrainedProfileContract, datetime], HistoryTrainingExpectation],
) -> tuple[_MaintenanceResult, ...]:
    checks: list[_MaintenanceResult] = []
    d25_targets = dict(run.d25_targets)
    for outcome in run.outcomes:
        if not isinstance(outcome.result, TrainingRunResult) or request.cancelled():
            checks.append(None)
            continue
        try:
            settings = LoadD25TrainingSettings(request.runtime.project_root, outcome.profile)
            contract = StandardD25Profile(outcome.profile, history_sessions=settings.history_sessions)
            checks.append(EvaluateAllHistoryTrainingDue(
                request.paths.history, request.paths.models, datetime.now(ZoneInfo("Asia/Shanghai")),
                load_expectation=load_expectation, maintenance_path=request.paths.training_maintenance,
                selected_profile=contract, selected_target=d25_targets.get(outcome.profile), sqlite_policy=sqlite_policy,
            ))
        except (OSError, RuntimeError, ValueError) as exc:
            checks.append(CaptureTrainingError(exc))
    return tuple(checks)


def _emit_profiles(
    progress: _ProfileProgress,
    run: SelectedTrainingRun[SelectedProfileResult],
    maintenance: tuple[_MaintenanceResult, ...],
) -> list[int]:
    codes: list[int] = []
    d25_targets = dict(run.d25_targets)
    for outcome, check in zip(run.outcomes, maintenance, strict=True):
        payload = _project_outcome(outcome)
        target = d25_targets.get(outcome.profile)
        if target is not None:
            payload["d25_target"] = {"identity": target.identity, "threshold_bps": target.threshold_bps}
        code = _outcome_code(outcome)
        if isinstance(check, TrainingErrorDiagnostic):
            code = code or 1
            payload["maintenance_failure"] = check.causes[0].error_type
            payload["maintenance_diagnostic"] = ProjectTrainingError(check)
            progress.output_for(outcome.profile).report_notice(
                "训练维护", "模型结果已返回；维护失败 " + TrainingErrorSummary(check), state="失败",
            )
        elif check is not None:
            payload["maintenance"] = [ProjectHeadTrainingStatus(head) for head in check]
        progress.emit(outcome, payload)
        codes.append(code)
    return codes


def _outcome_summary(outcome: SelectedTrainingOutcome[SelectedProfileResult], code: int) -> dict[str, object]:
    return {
        "profile": outcome.profile,
        "exit_code": code,
        "post_commit_issues": ProjectTrainingOperationIssues(
            outcome.result.post_commit_issues if outcome.result is not None else (),
        ),
        "delivery_issues": ProjectTrainingOperationIssues(outcome.delivery_issues),
    }


def _project_run(
    run: SelectedTrainingRun[SelectedProfileResult], request: SelectedTrainingRequest, codes: list[int],
) -> dict[str, object]:
    profiles = request.profiles
    strategy = request.strategy
    cpu_budget = request.cpu_budget
    fanout_settings = request.fanout_settings
    sample_settings = request.sample_settings
    summary: dict[str, object] = {
        "industry": ProjectTrainingIndustryCoverage(run.industry_snapshot) if run.industry_snapshot is not None else None,
        "strategy": strategy.value if strategy is not None else None,
        "profiles": profiles,
        "worker_capacity": 0 if strategy is Strategy.TOMORROW else len(profiles),
        "available_cpus": cpu_budget.available_cpus,
        "fitting_cpu_capacity": cpu_budget.capacity,
        "native_threads": cpu_budget.native_threads,
        "profile_threads": {
            "v1": cpu_budget.profile_threads.v1,
            "v2": cpu_budget.profile_threads.v2,
            "v3": cpu_budget.profile_threads.v3,
        },
        "memory_capacity_bytes": request.memory_capacity_bytes,
        "fanout": {
            "batch_rows": fanout_settings.batch_rows,
            "queue_batches": fanout_settings.queue_batches,
        },
        "sample_resources": {
            "sqlite_cache_bytes": sample_settings.sqlite_cache_bytes,
            "sqlite_mmap_bytes": sample_settings.sqlite_mmap_bytes,
            "matrix_memory_bytes": sample_settings.matrix_memory_bytes,
            "sequence_cache_bytes": sample_settings.sequence_cache_bytes,
            "sequence_writer_codes": sample_settings.sequence_writer_codes,
            "v1_sqlite_cache_bytes": sample_settings.v1_sqlite_cache_bytes,
            "v1_batch_rows": sample_settings.v1_batch_rows,
            "reuse_window_state": sample_settings.reuse_window_state,
        },
        "peak_reserved_cpu_threads": cpu_budget.peak_reserved_threads,
        "history_scan_passes": run.history_scan_passes,
        "history_rows_read": run.history_rows_read,
        "history_reads_by_strategy": {
            **({"tomorrow": {"scans": run.tomorrow_scan_passes, "rows": run.tomorrow_rows_read}}
               if strategy is not Strategy.D25 else {}),
            **({"d25": {"scans": run.history_scan_passes - run.tomorrow_scan_passes,
                        "rows": run.history_rows_read - run.tomorrow_rows_read}} if strategy is not Strategy.TOMORROW else {}),
        },
        "timing": ProjectTrainingExecutionTiming(run.timing) if run.timing is not None else None,
        "results": [_outcome_summary(outcome, value) for outcome, value in zip(run.outcomes, codes, strict=True)],
        "not_started": [],
    }
    if run.tomorrow_probability:
        summary["tomorrow_probability"] = [_project_tomorrow(head) for head in run.tomorrow_probability]
    return summary


def _interrupted_summary(
    profiles: tuple[ScoringProfileId, ...], measurements: TrainingExecutionMeasurements | None, reason: str,
) -> dict[str, object]:
    return {
        "profiles": profiles,
        "failure": reason,
        "timing": ProjectTrainingExecutionTiming(measurements.snapshot()) if measurements is not None else None,
    }


def _failure_summary(
    profiles: tuple[ScoringProfileId, ...],
    measurements: TrainingExecutionMeasurements | None,
    exc: Exception,
    command: TrainingProgressPrinter,
    strategy: Strategy | None,
    cancelled: bool,
) -> dict[str, object]:
    diagnostic = CaptureTrainingError(exc)
    reason = diagnostic.causes[0].code
    summary = _interrupted_summary(
        profiles, measurements, type(exc).__name__ if reason == "training_operation_failed" else reason,
    )
    summary["diagnostic"] = ProjectTrainingError(diagnostic)
    if isinstance(exc, SelectedD25IndustryUnavailable):
        summary["tomorrow_probability"] = [_project_tomorrow(head) for head in exc.tomorrow_probability]
        summary["history_scan_passes"] = exc.history_scan_passes
        summary["history_rows_read"] = exc.history_rows_read
        summary["history_reads_by_strategy"] = {
            "tomorrow": {"scans": exc.history_scan_passes, "rows": exc.history_rows_read},
            "d25": {"scans": 0, "rows": 0},
        }
        summary["not_started"] = profiles
        _report_tomorrow_progress(command, exc.tomorrow_probability)
    if not cancelled and (isinstance(exc, SelectedD25IndustryUnavailable) or strategy is Strategy.D25):
        causes = {cause.code for cause in diagnostic.causes}
        if causes.intersection({"current_industry_publication_expired", "current_industry_not_published", "share_download_missing"}):
            detail = "已过期" if "current_industry_publication_expired" in causes else "尚未发布"
            scope = f" {','.join(profiles)}"
            command.report_notice(
                "D25 未开始",
                f"行业资料{detail}。请沿用原配置执行 ./run.sh sync，确认 share/meta/ 已更新后执行 ./run.sh train{scope} d25",
                state="失败",
            )
            return summary
    stage = "D25 未开始" if isinstance(exc, SelectedD25IndustryUnavailable) else "执行错误"
    command.report_notice(stage, TrainingErrorSummary(diagnostic), state="取消" if cancelled else "失败")
    return summary


def _report_tomorrow_progress(
    command: TrainingProgressPrinter, heads: tuple[TomorrowProbabilityProfileResult, ...],
) -> None:
    trained = [head.profile for head in heads if head.result.ready and not head.result.reused]
    reused = [head.profile for head in heads if head.result.ready and head.result.reused]
    failed = [head.profile for head in heads if not head.result.ready]
    groups = (("已训练", trained), ("已复用", reused), ("失败", failed))
    details = " | ".join(f"{label} {','.join(profiles)}" for label, profiles in groups if profiles)
    command.report_notice("明日结果", details, state="失败" if failed else "完成")


def _stop_executor(
    executor: ManagedWorkerExecutor, cancelled: ManualCancellationScope,
) -> tuple[ShutdownStep, TrainingErrorDiagnostic | None]:
    deadline = cancelled.shutdown_deadline()
    diagnostic = None
    try:
        shutdown = executor.stop(wait=True, cancel_futures=True, deadline=deadline)
        if not isinstance(shutdown, ShutdownStep):
            raise TypeError("training executor shutdown requires ShutdownStep")
    except (KeyboardInterrupt, InterruptedError, CancelledError, OSError, RuntimeError, TypeError, ValueError) as exc:
        interrupted = isinstance(exc, (KeyboardInterrupt, InterruptedError, CancelledError))
        if interrupted:
            cancelled.set()
        diagnostic = CaptureTrainingError(exc)
        status = "cancelled" if interrupted else "failed"
        shutdown = ShutdownStep(
            "training_executor", False, deadline.expired, detail=f"executor shutdown {status}:{type(exc).__name__}",
        )
    cancelled.record_shutdown(shutdown)
    return shutdown, diagnostic


def _status(code: int) -> str:
    return "cancelled" if code == 130 else "failed" if code else "completed"


def _finish_command(
    summary: dict[str, object],
    code: int,
    training_code: int | None,
    started: float,
    progress: _ProfileProgress,
    command: TrainingProgressPrinter,
    cancelled: ManualCancellationScope,
    shutdown: ShutdownStep,
    shutdown_error: TrainingErrorDiagnostic | None,
) -> int:
    summary["training_status"] = _status(code if training_code is None else training_code)
    if cancelled.is_set() or training_code == 130:
        code = 130
    elif not cancelled.shutdown_completed or cancelled.watchdog_failure is not None:
        code = code or 1
    summary["status"] = _status(code)
    summary["elapsed_seconds"] = round(time.monotonic() - started, 3)
    summary["shutdown"] = {
        "name": "training_executor",
        "completed": shutdown.completed,
        "timed_out": shutdown.timed_out,
        "cancelled_count": shutdown.cancelled_count,
        "failure": shutdown_error.causes[0].error_type if shutdown_error is not None else None,
        "watchdog_started": cancelled.watchdog_started,
        "watchdog_failure": type(cancelled.watchdog_failure).__name__ if cancelled.watchdog_failure is not None else None,
    }
    summary["progress_shutdown"] = [
        {"profile": progress.profiles[index], "name": step.name, "completed": step.completed,
         "timed_out": step.timed_out, "cancelled_count": step.cancelled_count, "detail": step.detail}
        for index, output in enumerate(progress.outputs) if (step := output.shutdown_step) is not None
    ]
    if not cancelled.shutdown_completed or shutdown_error is not None:
        details = TrainingErrorSummary(shutdown_error) if shutdown_error is not None else "shutdown_incomplete"
        command.report_notice("资源关闭", f"关闭未完成或失败 {details}", state="失败")
    if shutdown_error is not None:
        summary["shutdown_diagnostic"] = ProjectTrainingError(shutdown_error)
    progress.reports.emit(summary)
    peak = ReadProcessPeakRssBytes()
    peak_label = "不可用" if peak is None else f"{peak / 1024**2:.1f} MiB"
    command.report_notice(
        "结果汇总", f"档位 {','.join(progress.profiles)} | 退出码 {code} | 整批进程峰值 RSS {peak_label}",
        state="取消" if code == 130 else "失败" if code else "完成",
    )
    return code


def _project_tomorrow(head: TomorrowProbabilityProfileResult) -> dict[str, object]:
    result = head.result
    diagnostic = result.diagnostic
    scale = TomorrowScoreScale(head.profile)
    probability_ranking = scale == TOMORROW_PROBABILITY_SCORE_SCALE
    return {
        "target": head.target.identity,
        "threshold_bps": head.target.threshold_bps,
        "profile": head.profile,
        "ready": result.ready,
        "reused": result.reused,
        "history_snapshot_hash": result.history_snapshot_hash,
        "model_identity": result.model_identity,
        "trained_at": result.trained_at.isoformat() if result.trained_at is not None else None,
        "source_cutoff": result.source_cutoff.isoformat() if result.source_cutoff is not None else None,
        "calibration_evidence": (
            EncodeProbabilityCalibration(result.calibration_evidence) if result.calibration_evidence is not None else None
        ),
        "algorithm": result.algorithm,
        "ranking_source": RankingSource(scale),
        "failure": result.failure,
        "window_shortfall": None if result.window_shortfall is None else {
            "partition": result.window_shortfall.partition, "required_days": result.window_shortfall.required_days,
            "available_days": result.window_shortfall.available_days,
        },
        "historical_universe_proven": False,
        "point_in_time_parity": False,
        "fitting_dates": [day.isoformat() for day in result.fitting_dates],
        "early_stopping_dates": [day.isoformat() for day in result.early_stopping_dates],
        "calibration_dates": [day.isoformat() for day in result.calibration_dates],
        "diagnostic": None if diagnostic is None else {
            "model_identity": diagnostic.model_identity,
            "fitting_dates": [day.isoformat() for day in diagnostic.fitting_dates],
            "early_stopping_dates": [day.isoformat() for day in diagnostic.early_stopping_dates],
            "calibration_dates": [day.isoformat() for day in diagnostic.calibration_dates],
            "assessment_dates": [day.isoformat() for day in diagnostic.assessment_dates],
            "rows": diagnostic.rows, "positive_rows": diagnostic.positive_rows, "brier": diagnostic.brier,
            "baseline_brier": diagnostic.baseline_brier,
            "calibration_evidence": EncodeProbabilityCalibration(diagnostic.calibration_evidence),
            "downside_brier": diagnostic.downside_brier, "neutral_brier": diagnostic.neutral_brier,
            "log_loss": diagnostic.log_loss, "checkpoints": [asdict(point) for point in diagnostic.checkpoints],
            "seat_assessment_unavailable_reason": None if probability_ranking else "local_score_unavailable",
            "daily_close_proxy": {"hits": diagnostic.hits, "seats": diagnostic.seats, "unsettled": diagnostic.unsettled},
        },
        "assessment_rows": result.assessment_rows,
        "assessment_positive_rows": result.assessment_positive_rows,
        "assessment_brier": result.assessment_brier,
        "assessment_daily_close_proxy": {
            "hits": result.assessment_hits, "seats": result.assessment_seats, "unsettled": result.assessment_unsettled,
        },
        "pending_labels": result.pending_labels,
        "missing_features": result.missing_features,
    }


def _project_outcome(outcome: SelectedTrainingOutcome[SelectedProfileResult]) -> dict[str, object]:
    result = outcome.result
    if isinstance(result, TrainingRunResult):
        payload = ProjectProfileTrainingResult(outcome.profile, result)
    elif result is not None:
        payload = ProjectLearnedRankTrainingResult(result)
    else:
        payload = {
            "profile": outcome.profile,
            "status": "cancelled" if outcome.cancelled else "failed",
            "failure": outcome.failure,
        }
    payload["delivery_issues"] = ProjectTrainingOperationIssues(outcome.delivery_issues)
    if outcome.diagnostic is not None:
        payload["diagnostic"] = ProjectTrainingError(outcome.diagnostic)
    return payload


def _report_issues(outcome: SelectedTrainingOutcome[SelectedProfileResult], output: TrainingProgressPrinter) -> None:
    issues = (*outcome.delivery_issues, *(outcome.result.post_commit_issues if outcome.result is not None else ()))
    for issue in issues:
        details = TrainingErrorSummary(issue.diagnostic) if issue.diagnostic is not None else issue.error_type
        output.report_notice("结果交付", f"{issue.stage}；训练结果单独保留；{details}", state="失败")
