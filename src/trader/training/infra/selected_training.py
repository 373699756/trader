"""Pinned history and per-profile adapters for the shared streaming use case."""

from __future__ import annotations

import logging
import time
from collections.abc import Callable, Generator, Iterator
from contextlib import ExitStack, closing, contextmanager
from dataclasses import dataclass, field, replace
from datetime import date, datetime
from functools import cache, partial
from pathlib import Path
from threading import Event, Lock
from typing import Literal

from threadpoolctl import ThreadpoolController

from trader.download.domain.current_industry import CurrentIndustrySnapshot
from trader.download.domain.history_revision import HistoryTrainingRow
from trader.download.infra.history_control_index import HistoryMaintenanceLock
from trader.download.infra.history_partition_repack import RequireHistoryRepackIdle
from trader.download.infra.history_snapshot_inspection import LoadPublishedHistorySnapshot, PublishedHistoryLoaderPort
from trader.infra.clock.utc import UtcNow
from trader.infra.future_cleanup import CloseAfterFutures
from trader.infra.settings import RuntimeSettings
from trader.infra.settings.data_paths import DataPaths
from trader.infra.shutdown import ShutdownDeadline
from trader.infra.sqlite_policy import SQLiteIoPolicy
from trader.recommendation.domain.outcomes.prediction_target import PredictionTargets
from trader.recommendation.domain.publication.models import Strategy
from trader.recommendation.domain.scoring.profile_identity import ScoringProfileId
from trader.training.application.error_diagnostics import CaptureTrainingError
from trader.training.application.learned_rank_training import V1TrainingResult
from trader.training.application.profile_training import TrainingRunResult
from trader.training.application.resources import (
    TrainingExecutionObserverPort,
    TrainingFanoutSettings,
    TrainingMemoryAdmissionPort,
    TrainingSampleSettings,
)
from trader.training.application.selected_training import (
    SelectedD25IndustryUnavailable,
    SelectedProfileResult,
    SelectedTrainingDrainError,
    SelectedTrainingOutcome,
    SelectedTrainingPreparationError,
    SelectedTrainingRun,
    SelectedTrainingSessionPort,
    SelectedTrainingTask,
    TrainingLocations,
)
from trader.training.application.training_progress import (
    CancellableTrainingProgress,
    TrainingProgress,
    TrainingProgressPort,
)
from trader.training.domain.model_publication import TrainingAttempt
from trader.training.domain.tomorrow_probability import TomorrowProbabilityProfileResult
from trader.training.domain.v1.training_plan import BuildLearnedRankReadDates
from trader.training.infra.cpu_admission import TrainingCpuBudget
from trader.training.infra.d25.contracts import StandardD25Profile
from trader.training.infra.d25.v1.training import InspectV1Training, InspectV1TrainingDates, RunV1Training
from trader.training.infra.engine import FitSelectedProfile, InspectSelectedProfile, ProfileTrainingRequest
from trader.training.infra.execution_options import TrainingExecutionOptions
from trader.training.infra.execution_timing import TrainingExecutionMeasurements
from trader.training.infra.history.aligned_training_rows import AlignmentReadDates, AlignTrainingRows
from trader.training.infra.history.history_training_input import SQLiteHistoryTrainingInputSnapshot
from trader.training.infra.implementation_identity import PrepareLaneTrainingImplementation
from trader.training.infra.learned_rank_settings import LoadV1TrainingSettings
from trader.training.infra.model_bundles.delivery import DeliverTrainingModels
from trader.training.infra.sample_progress import TrainingSampleProgressTracker
from trader.training.infra.tomorrow.training import OpenTomorrowHistoryInput, TomorrowHistoryReads, TomorrowTrainerPort
from trader.training.infra.tra.settings import TraFittingParameters
from trader.training.infra.training_attempts import WriteTrainingAttempt
from trader.training.infra.training_settings import LoadD25TrainingSettings


def ResolveTrainingLocations(
    paths: DataPaths, history_root: Path | None, training_root: Path | None,
) -> TrainingLocations:
    """Project configured paths and explicit CLI overrides into the training plan."""
    return TrainingLocations(
        history_root or paths.history,
        training_root or paths.models,
        training_root / "samples" if training_root else paths.samples,
        training_root / "maintenance.sqlite3" if training_root else paths.training_maintenance,
    )


def _run_v1(execute: Callable[..., V1TrainingResult], rows: Iterator[HistoryTrainingRow]) -> V1TrainingResult:
    return execute(aligned_rows=rows)


def _reused(result: SelectedProfileResult, _rows: Iterator[HistoryTrainingRow]) -> SelectedProfileResult:
    return result


def _run_with_native_limits(
    execute: Callable[[Iterator[HistoryTrainingRow]], SelectedProfileResult],
    controller: ThreadpoolController,
    threads: int,
    rows: Iterator[HistoryTrainingRow],
) -> SelectedProfileResult:
    # BLAS belongs to the job scope; each worker owns and restores its OpenMP state.
    with controller.limit(limits=threads, user_api="openmp"):
        return execute(rows)


@dataclass(frozen=True)
class SelectedTrainingRequest:
    runtime: RuntimeSettings
    profiles: tuple[ScoringProfileId, ...]
    progresses: tuple[TrainingProgressPort, ...]
    cancelled: Callable[[], bool]
    memory_admission: TrainingMemoryAdmissionPort
    paths: TrainingLocations
    cpu_budget: TrainingCpuBudget = field(kw_only=True)
    fanout_settings: TrainingFanoutSettings = field(kw_only=True)
    sample_settings: TrainingSampleSettings = field(kw_only=True)
    on_outcome: Callable[[SelectedTrainingOutcome[SelectedProfileResult]], None] | None = None
    measurements: TrainingExecutionMeasurements | None = field(default=None, kw_only=True)
    execution_options: TrainingExecutionOptions = field(default_factory=TrainingExecutionOptions, kw_only=True)
    memory_capacity_bytes: int | None = field(default=None, kw_only=True)
    begin_shutdown: Callable[[], ShutdownDeadline] | None = field(default=None, kw_only=True)
    strategy: Strategy | None = field(default=None, kw_only=True)


@dataclass
class _SelectedAttempts:
    root: Path
    clock: Callable[[], datetime]
    source_cutoff: date | None = None
    finished: dict[tuple[ScoringProfileId, Strategy], TrainingAttempt] = field(default_factory=dict)
    lock: Lock = field(default_factory=Lock)

    def record(
        self, profile: ScoringProfileId, strategy: Strategy,
        status: Literal["trained", "reused", "failed", "cancelled"], reason: str | None = None,
        *, observed_cutoff: date | None = None, pending_only: bool = False,
    ) -> None:
        with self.lock:
            key = (profile, strategy)
            previous = self.finished.get(key)
            if previous and (
                pending_only or previous.status in ("trained", "reused")
                or previous.status == status and (previous.reason == reason or reason is None)
            ):
                return
            # A final result can supply the reason missing from a failure progress event.
            at = previous.finished_at if previous and previous.status == status else self.clock()
            attempt = TrainingAttempt(at, observed_cutoff or self.source_cutoff, status, reason)
            self.finished[key] = attempt
            try:
                WriteTrainingAttempt(self.root, profile, strategy, attempt)
            except OSError as exc:
                logging.getLogger(__name__).warning(
                    "%s %s 训练回执写入失败（%s）", profile.upper(), strategy.value, type(exc).__name__,
                )


@dataclass(frozen=True)
class SelectedTrainingAdapter:
    request: SelectedTrainingRequest
    sqlite_policy: SQLiteIoPolicy = field(kw_only=True)
    load_industry_snapshot: Callable[[datetime], CurrentIndustrySnapshot] = field(kw_only=True)
    clock: Callable[[], datetime] = field(kw_only=True)
    train_tomorrow: TomorrowTrainerPort | None = field(default=None, kw_only=True)
    prefetch_history: Callable[[Callable[[], bool], Path], None] | None = field(default=None, kw_only=True)
    prediction_targets: PredictionTargets = field(kw_only=True)
    share_root: Path | None = field(default=None, kw_only=True)
    _measurements: TrainingExecutionMeasurements = field(init=False)
    _attempts: _SelectedAttempts = field(init=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "_attempts", _SelectedAttempts(self.request.paths.models, self.clock))
        if self.request.strategy is Strategy.LONG:
            raise ValueError("long has no training")
        if self.request.strategy is not Strategy.D25 and self.train_tomorrow is None:
            raise ValueError("tomorrow training requires its own trainer")
        object.__setattr__(
            self, "_measurements",
            self.request.measurements if self.request.measurements is not None
            else TrainingExecutionMeasurements(self.request.profiles, time.monotonic),
        )

    @property
    def profiles(self) -> tuple[ScoringProfileId, ...]:
        return self.request.profiles

    @property
    def strategy(self) -> Strategy | None:
        return self.request.strategy

    @property
    def progresses(self) -> tuple[TrainingProgressPort, ...]:
        return self.request.progresses

    @property
    def cancelled(self) -> Callable[[], bool]:
        return self.request.cancelled

    @property
    def settings(self) -> TrainingFanoutSettings:
        return self.request.fanout_settings

    @property
    def observer(self) -> TrainingExecutionObserverPort:
        return self._measurements

    @property
    def on_outcome(self) -> Callable[[SelectedTrainingOutcome[SelectedProfileResult]], None] | None:
        return self._report_d25

    def _report_d25(self, outcome: SelectedTrainingOutcome[SelectedProfileResult]) -> None:
        result = outcome.result
        reasons: tuple[str, ...] = ()
        cutoff = None
        if isinstance(result, TrainingRunResult):
            reasons = tuple(reason for head in result.heads for reason in head.failure_reasons)
            cutoff = next((item.source_cutoff for head in result.heads for item in head.date_coverage), None)
        elif result is not None:
            reasons = result.failure_reasons
            cutoff = next((item.source_cutoff for item in result.date_coverage), None)
        self._attempts.record(
            outcome.profile, Strategy.D25, "cancelled" if outcome.cancelled else
            "failed" if result is None or result.status != "engineering_ready" else "reused" if result.reused else "trained",
            next(iter(reasons), outcome.failure), observed_cutoff=cutoff,
        )
        if self.request.on_outcome is not None:
            self.request.on_outcome(outcome)

    def _hold_inputs(self, scope: ExitStack) -> None:
        paths = self.request.paths
        scope.enter_context(HistoryMaintenanceLock(paths.history.with_name(".history.lock")))
        for profile in sorted(self.request.profiles):
            scope.enter_context(HistoryMaintenanceLock(paths.models / f".{profile}.training.lock"))
        scope.enter_context(self._record_attempts())
        # Pin both strategies before a lengthy Tomorrow fit. Later D25 preparation
        # must use the same process's cached identities even if sources move.
        for profile, strategy in self._selected_heads():
            if self.cancelled():
                raise InterruptedError("selected_training_cancelled")
            try:
                PrepareLaneTrainingImplementation(strategy, profile)
            except InterruptedError:
                raise
            except OSError as exc:
                reason = "missing" if isinstance(exc, FileNotFoundError) else "unreadable"
                raise RuntimeError(f"{strategy.value}_{profile}_implementation_source_{reason}") from exc

    def _selected_heads(self) -> Iterator[tuple[ScoringProfileId, Strategy]]:
        strategies = (self.strategy,) if self.strategy else (Strategy.TOMORROW, Strategy.D25)
        for profile in self.profiles:
            for strategy in strategies:
                yield profile, strategy

    @contextmanager
    def _record_attempts(self) -> Iterator[None]:
        # Admitted runs hold the profile locks until failure receipts and cleanup finish.
        self._attempts.finished.clear()
        self._attempts.source_cutoff = None
        try:
            RequireHistoryRepackIdle(self.request.paths.history)
            yield
        except (OSError, RuntimeError, ValueError) as exc:
            cause = CaptureTrainingError(exc).causes[0]
            reason = cause.error_type if cause.code == "training_operation_failed" else cause.code
            status: Literal["failed", "cancelled"] = "cancelled" if isinstance(exc, InterruptedError) else "failed"
            for profile, strategy in self._selected_heads():
                self._attempts.record(profile, strategy, status, reason, pending_only=True)
            raise

    def _fit_tomorrow(
        self, request: SelectedTrainingRequest, load_snapshot: PublishedHistoryLoaderPort,
    ) -> tuple[tuple[TomorrowProbabilityProfileResult, ...], TomorrowHistoryReads]:
        if request.strategy is Strategy.D25:
            return (), TomorrowHistoryReads()
        train = self.train_tomorrow
        assert train is not None
        progresses = {
            profile: CancellableTrainingProgress(progress, request.cancelled)
            for profile, progress in zip(request.profiles, request.progresses, strict=True)
        }

        def report(profile: ScoringProfileId, event: TrainingProgress) -> None:
            if event.state == "completed" and event.stage in ("artifact_publish", "model_reuse"):
                self._attempts.record(profile, Strategy.TOMORROW, "reused" if event.stage == "model_reuse" else "trained")
            elif event.state == "failed":
                self._attempts.record(profile, Strategy.TOMORROW, "failed")
            progresses[profile].publish(event)

        opening = TrainingProgress("input_read", "started", 0, 1, strategy=Strategy.TOMORROW)
        for progress in progresses.values():
            progress.publish(opening)
        history = OpenTomorrowHistoryInput(
            request.paths.history, sqlite_policy=self.sqlite_policy, load_snapshot=load_snapshot,
            prefetch_training_file=partial(self.prefetch_history, request.cancelled) if self.prefetch_history else None,
        )
        self._attempts.source_cutoff = history.source_cutoff
        opened = TrainingProgress("input_read", "completed", 1, 1, strategy=Strategy.TOMORROW)
        for progress in progresses.values():
            progress.publish(opened)
        result = train(
            history, request.paths.models, profiles=request.profiles, prediction_targets=self.prediction_targets,
            project_root=request.runtime.project_root, cancelled=request.cancelled,
            cpu_budget=request.cpu_budget, memory=request.memory_admission, progress=report, clock=self.clock,
        )
        for head in result:
            fitted = head.result
            self._attempts.record(
                head.profile, Strategy.TOMORROW, "failed" if not fitted.ready else "reused" if fitted.reused else "trained",
                fitted.failure,
            )
        return result, history.reads

    def run_tomorrow_only(self) -> SelectedTrainingRun[SelectedProfileResult]:
        with ExitStack() as scope:
            self._hold_inputs(scope)
            tomorrow, reads = self._fit_tomorrow(self.request, LoadPublishedHistorySnapshot)
            self._deliver(tomorrow)
        return SelectedTrainingRun(
            (), reads.scans, reads.rows, tomorrow_scan_passes=reads.scans, tomorrow_rows_read=reads.rows,
            timing=self._measurements.snapshot(), tomorrow_probability=tomorrow,
        )

    def _deliver(
        self, tomorrow: tuple[TomorrowProbabilityProfileResult, ...],
        outcomes: tuple[SelectedTrainingOutcome[SelectedProfileResult], ...] = (),
    ) -> None:
        if self.share_root is not None:
            DeliverTrainingModels(
                self.share_root, self.request.paths.models, self.request.runtime.project_root, self.prediction_targets,
                cancelled=self.cancelled, tomorrow=tomorrow, d25=outcomes,
            )

    @contextmanager
    def open(self) -> Iterator[SelectedTrainingSessionPort[SelectedProfileResult]]:
        request, paths = self.request, self.request.paths
        stopped = Event()

        def cancelled() -> bool:
            return stopped.is_set() or self.request.cancelled()

        request = replace(request, cancelled=cancelled)
        with ExitStack() as scope:
            self._hold_inputs(scope)
            load_snapshot = cache(LoadPublishedHistorySnapshot)
            tomorrow, reads = self._fit_tomorrow(request, load_snapshot)
            try:
                industry = self.load_industry_snapshot(self.clock())
            except InterruptedError:
                raise
            except (OSError, ValueError, RuntimeError) as exc:
                if tomorrow:
                    self._deliver(tomorrow)
                    raise SelectedD25IndustryUnavailable(tomorrow, reads.scans, reads.rows) from exc
                raise
            history = SQLiteHistoryTrainingInputSnapshot.open(
                paths.history, industry_snapshot=industry, sqlite_policy=self.sqlite_policy, load_snapshot=load_snapshot,
            )
            self._attempts.source_cutoff = history.snapshot.source_cutoff
            factory = _TrainingTaskFactory(
                request, history, scope, self._measurements, sqlite_policy=self.sqlite_policy,
                prediction_targets=self.prediction_targets, clock=self.clock,
            )
            try:
                yield _SelectedTrainingSession(
                    request, history, factory, self._measurements, stopped, tomorrow, reads, self._deliver,
                )
            except SelectedTrainingDrainError as exc:
                held = scope.pop_all()

                def finish_drain(failure: SelectedTrainingDrainError = exc) -> None:
                    held.__exit__(type(failure), failure, failure.__traceback__)

                cleanup = CloseAfterFutures(finish_drain, exc.pending)
                exc.pending = (cleanup,)
                raise


@dataclass
class _SelectedTrainingSession:
    request: SelectedTrainingRequest
    history: SQLiteHistoryTrainingInputSnapshot
    factory: _TrainingTaskFactory
    measurements: TrainingExecutionMeasurements
    stopped: Event
    tomorrow: tuple[TomorrowProbabilityProfileResult, ...]
    tomorrow_reads: TomorrowHistoryReads
    deliver: Callable[
        [tuple[TomorrowProbabilityProfileResult, ...], tuple[SelectedTrainingOutcome[SelectedProfileResult], ...]], None
    ]
    physical_rows: int = 0

    def abort(self) -> ShutdownDeadline:
        self.stopped.set()
        return (
            self.request.begin_shutdown() if self.request.begin_shutdown is not None
            else ShutdownDeadline.start(self.request.runtime.pipeline.shutdown_timeout_seconds)
        )

    def prepare_task(
        self, profile: ScoringProfileId, progress: TrainingProgressPort,
    ) -> SelectedTrainingTask[SelectedProfileResult]:
        return self.factory.prepare(profile, CancellableTrainingProgress(progress, self.request.cancelled))

    @contextmanager
    def read_rows(self, dates: frozenset[date]) -> Iterator[Iterator[HistoryTrainingRow]]:
        readable = AlignmentReadDates(self.history.snapshot.calendar.open_dates, dates)
        start = min(dates) if self.request.sample_settings.reuse_window_state else None
        tracker = TrainingSampleProgressTracker(readable, min(readable), None)

        def report(*, finished: bool = False) -> None:
            value = tracker.snapshot(finished=finished)
            event = TrainingProgress(
                "input_read", "running", value.completed_days, value.total_days, input_progress=value,
            )
            for progress in self.request.progresses:
                progress.publish(event)

        def observe_prefix(day: date, rows: int) -> None:
            if self.request.cancelled():
                raise InterruptedError("selected_training_cancelled")
            if tracker.observe(day, rows=rows):
                report()

        def observed(rows: Iterator[HistoryTrainingRow]) -> Generator[HistoryTrainingRow, None, None]:
            report()
            for row in rows:
                if tracker.observe(row.trade_date):
                    report()
                yield row
            report(finished=True)

        with closing(self._source_rows(readable)) as source, closing(AlignTrainingRows(
            source, tuple(sorted(readable)), self.history.snapshot.listing_intervals,
            start=start, on_prefix_day=observe_prefix,
        )) as rows, closing(observed(rows)) as stream:
            yield stream

    def _source_rows(self, dates: frozenset[date]) -> Generator[HistoryTrainingRow, None, None]:
        with closing(self.history.iter_training_rows(dates)) as rows:
            for row in rows:
                self.physical_rows += 1
                yield row

    @contextmanager
    def native_runtime(
        self, tasks: tuple[SelectedTrainingTask[SelectedProfileResult], ...],
    ) -> Iterator[tuple[SelectedTrainingTask[SelectedProfileResult], ...]]:
        scope = ExitStack()
        controller = scope.enter_context(self.request.cpu_budget.native_runtime())
        try:
            yield tuple(replace(task, execute=partial(
                _run_with_native_limits, task.execute, controller, self.request.cpu_budget.native_threads,
            )) for task in tasks)
        except SelectedTrainingDrainError as exc:
            cleanup = CloseAfterFutures(scope.pop_all().close, exc.pending)
            exc.pending = (cleanup,)
            raise
        finally:
            scope.close()

    def completed(
        self, run: SelectedTrainingRun[SelectedProfileResult],
    ) -> SelectedTrainingRun[SelectedProfileResult]:
        self.deliver(self.tomorrow, run.outcomes)
        return replace(
            run, history_rows_read=self.physical_rows + self.tomorrow_reads.rows,
            history_scan_passes=run.history_scan_passes + self.tomorrow_reads.scans, timing=self.measurements.snapshot(),
            tomorrow_scan_passes=self.tomorrow_reads.scans, tomorrow_rows_read=self.tomorrow_reads.rows,
            industry_snapshot=self.history.snapshot.industry_snapshot,
            tomorrow_probability=self.tomorrow,
            d25_targets=tuple(
                (profile, self.factory.prediction_targets.for_profile(profile, Strategy.D25))
                for profile in self.request.profiles
            ),
        )


@dataclass(frozen=True)
class _TrainingTaskFactory:
    selection: SelectedTrainingRequest
    history: SQLiteHistoryTrainingInputSnapshot
    resources: ExitStack
    measurements: TrainingExecutionMeasurements

    sqlite_policy: SQLiteIoPolicy = field(kw_only=True)
    prediction_targets: PredictionTargets = field(kw_only=True)
    clock: Callable[[], datetime] = field(default=UtcNow, kw_only=True)

    def prepare(
        self, profile: ScoringProfileId, progress: TrainingProgressPort
    ) -> SelectedTrainingTask[SelectedProfileResult]:
        try:
            return self._v1(progress) if profile == "v1" else self._standard(profile, progress)
        except InterruptedError:
            raise
        except (OSError, RuntimeError, ValueError, ImportError) as exc:
            reason = str(exc) if isinstance(exc, ValueError) else type(exc).__name__
            raise SelectedTrainingPreparationError(reason or type(exc).__name__) from exc

    def _v1(self, progress: TrainingProgressPort) -> SelectedTrainingTask[SelectedProfileResult]:
        selection = self.selection
        paths = selection.paths
        calendar = self.history.snapshot.calendar.open_dates
        settings = LoadV1TrainingSettings(selection.runtime.project_root)
        d25_target = self.prediction_targets.for_profile("v1", Strategy.D25)
        strategies = (Strategy.D25,)
        reused = InspectV1Training(
            self.history, paths.models, settings, cancel_requested=selection.cancelled,
            compute_threads=selection.cpu_budget.profile_threads.v1,
            strategies=strategies,
            d25_target=d25_target,
        )
        if reused is not None:
            return SelectedTrainingTask("v1", frozenset(), partial(_reused, reused))
        blocked = InspectV1TrainingDates(
            self.history, settings, compute_threads=selection.cpu_budget.profile_threads.v1, strategies=strategies,
            d25_target=d25_target,
        )
        if blocked is not None:
            return SelectedTrainingTask("v1", frozenset(), partial(_reused, blocked))
        dates = BuildLearnedRankReadDates(
            calendar, self.history.snapshot.source_cutoff, settings, strategies=strategies,
        )
        # The shared reader seeds earlier valuations before dispatching the requested days.
        if not selection.sample_settings.reuse_window_state:
            dates = AlignmentReadDates(calendar, dates)
        execute = partial(
            RunV1Training,
            lambda: self.history,
            paths.models,
            aligned_dates=dates,
            sample_root=paths.samples,
            history_root=paths.history,
            settings=settings,
            sample_settings=selection.sample_settings,
            progress=progress,
            cancel_requested=selection.cancelled,
            memory_admission=self.measurements.memory_admission("v1", selection.memory_admission),
            cpu_admission=self.measurements.cpu_admission("v1", selection.cpu_budget),
            compute_threads=selection.cpu_budget.profile_threads.v1,
            execution_options=selection.execution_options,
            execution_observer=self.measurements,
            sqlite_policy=self.sqlite_policy,
            strategies=strategies,
            d25_target=d25_target,
            clock=self.clock,
        )
        return SelectedTrainingTask("v1", dates, partial(_run_v1, execute))

    def _standard(
        self, profile: ScoringProfileId, progress: TrainingProgressPort
    ) -> SelectedTrainingTask[SelectedProfileResult]:
        selection = self.selection
        paths = selection.paths
        d25_target = self.prediction_targets.for_profile(profile, Strategy.D25)
        settings = LoadD25TrainingSettings(selection.runtime.project_root, profile)
        contract = StandardD25Profile(profile, history_sessions=settings.history_sessions)
        if isinstance(settings.fitting, TraFittingParameters):
            # Load the optional native library before capturing job-wide thread limits.
            from trader.training.infra.tra.network import PreserveTraRuntime

            self.resources.enter_context(PreserveTraRuntime())
            logging.getLogger(__name__).warning(
                "V5训练配置 | 拟合日 %s | 隐藏通道 %s | 精度 %s | 线程 %s | 轮数 %s",
                settings.fit_dates,
                settings.fitting.hidden_channels,
                settings.fitting.compute_dtype,
                settings.fitting.compute_threads,
                settings.fitting.epochs,
            )
        request, cache, dates, reused = InspectSelectedProfile(
            self.history,
            ProfileTrainingRequest(
                paths.history,
                paths.models,
                contract,
                contract.heads,
                settings,
                progress,
                sample_root=paths.samples,
                sample_settings=selection.sample_settings,
                industry_snapshot=self.history.snapshot.industry_snapshot,
                memory_admission=self.measurements.memory_admission(profile, selection.memory_admission),
                cpu_admission=self.measurements.cpu_admission(profile, selection.cpu_budget),
                compute_threads=settings.fitting.compute_threads if isinstance(settings.fitting, TraFittingParameters)
                else selection.cpu_budget.profile_threads.for_profile(profile),
                execution_options=selection.execution_options,
                memory_capacity_bytes=selection.memory_capacity_bytes,
                execution_observer=self.measurements,
                d25_target=d25_target,
                cancel_requested=selection.cancelled,
                clock=self.clock,
            ), sqlite_policy=self.sqlite_policy,
        )
        if reused is not None:
            return SelectedTrainingTask(profile, dates, partial(_reused, reused))
        return SelectedTrainingTask(profile, dates, partial(FitSelectedProfile, self.history, request, cache, sqlite_policy=self.sqlite_policy))
