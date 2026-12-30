"""Pinned V1 input, disposable samples and native fitting resource adapters."""

from __future__ import annotations

import platform
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager, nullcontext
from dataclasses import dataclass, field
from datetime import date, datetime
from importlib.metadata import version
from pathlib import Path

import numpy as np

from trader.download.domain.history_revision import HistoryTrainingRow
from trader.download.infra.history_control_index import HistoryMaintenanceLock
from trader.download.infra.history_partition_repack import RequireHistoryRepackIdle
from trader.infra.clock.utc import UtcNow
from trader.infra.serialization.canonical import ContentHash
from trader.infra.sqlite_policy import SQLiteIoPolicy
from trader.recommendation.domain.outcomes.prediction_target import PredictionTarget
from trader.recommendation.domain.publication.models import Strategy
from trader.training.application import learned_rank_training
from trader.training.application.resources import (
    TrainingCpuAdmissionPort,
    TrainingExecutionObserverPort,
    TrainingMemoryAdmissionPort,
    TrainingSampleSettings,
)
from trader.training.application.tomorrow_training import TOMORROW_TRAINING_COMPUTE_THREADS
from trader.training.application.training_progress import TrainingProgressPort
from trader.training.domain.d25_assessment import D25ProbabilityReceipt
from trader.training.domain.training_date_coverage import TrainingDateCoverage
from trader.training.domain.v1.learned_rank import (
    LEARNED_RANK_CONTRACT,
    LearnedRankDateSplit,
    V1TrainingSettings,
)
from trader.training.domain.v1.training_plan import (
    BuildLearnedRankTrainingPlan,
    LearnedRankTrainingDateRequirements,
    LearnedRankTrainingPlan,
    LearnedRankTrainingSource,
)
from trader.training.infra.d25.probability_model import (
    D25ProbabilityBinding,
    D25ProbabilityModel,
    PublishD25Probability,
    ReadD25ProbabilityReceipt,
    RecoverD25ProbabilityModel,
)
from trader.training.infra.d25.v1.probability import FitV1D25Probability
from trader.training.infra.d25.v1.samples import (
    BuildLearnedRankSamples,
    CheckV1Cancellation,
    LearnedRankInputPort,
    LearnedRankSampleIndex,
    LearnedRankSampleStream,
)
from trader.training.infra.execution_options import BASELINE_EXECUTION_OPTIONS, TrainingExecutionOptions
from trader.training.infra.fitting_resources import ReserveTrainingFittingResources
from trader.training.infra.history.history_training_input import HistoryTrainingInputSnapshot
from trader.training.infra.implementation_identity import LaneTrainingImplementationIdentity
from trader.training.infra.model_bundles.profile_publication import RequireStrategyPublicationReady
from trader.training.infra.sample_cache import TemporaryTrainingSamples


def _training_identity(
    snapshot: HistoryTrainingInputSnapshot,
    settings: V1TrainingSettings,
    compute_threads: int = TOMORROW_TRAINING_COMPUTE_THREADS,
    *,
    d25_target: PredictionTarget,
) -> str:
    return ContentHash((
        snapshot.training_input_hash, snapshot.source_identity_hash, snapshot.calendar_hash,
        snapshot.source_cutoff, snapshot.label_cutoff, snapshot.training_codes,
        snapshot.input_scope, snapshot.input_descriptor_hash, snapshot.listing_intervals,
        settings,
        compute_threads,
        d25_target.identity,
        LEARNED_RANK_CONTRACT,
        LaneTrainingImplementationIdentity(Strategy.D25, "v1"),
        (platform.python_version(), version("numpy")),
    ))


def _training_source(
    source: LearnedRankInputPort, settings: V1TrainingSettings, compute_threads: int,
    strategies: tuple[Strategy, ...], d25_target: PredictionTarget,
) -> LearnedRankTrainingSource:
    snapshot = source.snapshot
    return LearnedRankTrainingSource(
        snapshot.snapshot_hash, snapshot.source_identity_hash, snapshot.calendar_hash, snapshot.source_cutoff,
        snapshot.calendar.open_dates, _training_identity(snapshot, settings, compute_threads, d25_target=d25_target),
        industry_snapshot=snapshot.industry_snapshot, strategies=strategies,
    )


@contextmanager
def _operation_boundary() -> Iterator[None]:
    try:
        yield
    except (InterruptedError, learned_rank_training.LearnedRankTrainingOperationError):
        raise
    except (OSError, RuntimeError, ValueError, sqlite3.Error, np.linalg.LinAlgError) as exc:
        known_reasons = {
            "learned_rank_calendar_insufficient",
            "learned_rank_sample_partition_empty",
            "learned_rank_training_rows_insufficient",
            "d25_probability_training_rows_insufficient",
            "d25_probability_v1_dates_incomplete",
            "d25_probability_v1_labels_insufficient",
            "d25_probability_dates_invalid",
            "d25_probability_evidence_dates_invalid",
            "d25_probability_assessment_metric_invalid",
            "invalid_probability_model_quality",
            "baseline_training_constant_brier_invalid",
            "d25_probability_calibration_labels_insufficient",
            "d25_probability_unresolved_profile_backup",
            "d25_probability_unresolved_strategy_backup",
            "probability_partition_requires_both_labels",
        }
        reason = str(exc)
        failure = reason if reason in known_reasons else type(exc).__name__
        raise learned_rank_training.LearnedRankTrainingOperationError(failure) from exc


@dataclass(frozen=True)
class _LearnedRankInspection:
    source: LearnedRankTrainingSource
    settings: V1TrainingSettings
    model_root: Path
    cancel_requested: Callable[[], bool] | None
    d25_target: PredictionTarget = field(kw_only=True)

    def check_cancelled(self) -> None:
        CheckV1Cancellation(self.cancel_requested)

    def binding(self, split: LearnedRankDateSplit) -> D25ProbabilityBinding:
        source = self.source
        return D25ProbabilityBinding(
            target=self.d25_target, input_hash=source.training_input_hash,
            training_contract_hash=ContentHash((LEARNED_RANK_CONTRACT, self.settings)),
            source_cutoff=source.source_cutoff, label_cutoff=split.label_cutoff,
            price_snapshot_hash=source.snapshot_hash, industry_content_hash=source.industry_snapshot.content_hash,
            training_run_hash=source.identity_hash, industry_snapshot=source.industry_snapshot,
            training_calendar=source.calendar, date_settings=self.settings,
        )

    def read_probability(self, split: LearnedRankDateSplit) -> D25ProbabilityReceipt | None:
        RecoverD25ProbabilityModel(self.model_root, "v1")
        try:
            receipt = ReadD25ProbabilityReceipt(self.model_root, "v1", self.binding(split))
        except InterruptedError:
            raise
        except (OSError, ValueError):
            receipt = None
        if receipt is None:
            RequireStrategyPublicationReady(self.model_root / "v1", Strategy.D25)
        return receipt


@dataclass(frozen=True)
class LearnedRankTrainingAdapter:
    input_factory: Callable[[], LearnedRankInputPort]
    model_root: Path
    sample_root: Path
    sample_settings: TrainingSampleSettings
    history_root: Path
    settings: V1TrainingSettings
    stream: LearnedRankSampleStream
    memory_admission: TrainingMemoryAdmissionPort | None
    sqlite_policy: SQLiteIoPolicy
    cpu_admission: TrainingCpuAdmissionPort | None
    compute_threads: int
    execution_options: TrainingExecutionOptions
    execution_observer: TrainingExecutionObserverPort | None
    strategies: tuple[Strategy, ...]
    d25_target: PredictionTarget
    clock: Callable[[], datetime] = UtcNow

    @contextmanager
    def open(self) -> Iterator[learned_rank_training.LearnedRankTrainingSessionPort]:
        with (
            _operation_boundary(),
            HistoryMaintenanceLock(self.history_root.with_name(".history.lock"))
            if self.stream.aligned_rows is None else nullcontext(),
            HistoryMaintenanceLock(self.model_root / ".v1.training.lock")
            if self.stream.aligned_rows is None else nullcontext(),
        ):
            CheckV1Cancellation(self.stream.cancel_requested)
            RequireHistoryRepackIdle(self.history_root)
            input_source = self.input_factory()
            yield _PinnedLearnedRankSession(
                _training_source(input_source, self.settings, self.compute_threads, self.strategies, self.d25_target),
                self.settings,
                self.model_root, self.stream.cancel_requested, self, input_source, d25_target=self.d25_target,
            )


@dataclass
class _LearnedRankFittedModels:
    d25_probability: D25ProbabilityModel | None = None


@dataclass(frozen=True)
class _PinnedLearnedRankSession(_LearnedRankInspection):
    adapter: LearnedRankTrainingAdapter
    input_source: LearnedRankInputPort
    fitted_models: _LearnedRankFittedModels = field(default_factory=_LearnedRankFittedModels, init=False)

    @property
    def progress(self) -> TrainingProgressPort | None:
        return self.adapter.stream.progress

    def date_upper_bounds(self, plan: LearnedRankTrainingPlan) -> tuple[TrainingDateCoverage, ...]:
        return self.input_source.snapshot.date_upper_bounds(
            LearnedRankTrainingDateRequirements(plan), history_sessions=plan.settings.history_sessions,
            history_excludes_signal=True,
        )

    @contextmanager
    def samples(self) -> Iterator[learned_rank_training.LearnedRankSamplesPort]:
        with TemporaryTrainingSamples(self.adapter.sample_root, "v1") as directory:
            yield _LearnedRankSamples(self, directory)

    def publish_probability(self) -> D25ProbabilityReceipt:
        model = self.fitted_models.d25_probability
        if model is None:
            raise ValueError("d25_probability_not_fitted")
        return model.receipt(PublishD25Probability(self.model_root, model))


@dataclass(frozen=True)
class _LearnedRankSamples:
    session: _PinnedLearnedRankSession
    directory: Path

    def build(self, plan: LearnedRankTrainingPlan) -> learned_rank_training.PreparedLearnedRankSamples:
        adapter = self.session.adapter
        sample_path = self.directory / "samples.sqlite3"
        with closing(LearnedRankSampleIndex(
            sample_path, sample_settings=adapter.sample_settings, sqlite_policy=adapter.sqlite_policy,
        )) as index:
            with adapter.execution_observer.sample_build("v1") if adapter.execution_observer is not None else nullcontext():
                counts = BuildLearnedRankSamples(
                    self.session.input_source,
                    plan.splits,
                    index,
                    history_sessions=plan.settings.history_sessions,
                    stream=adapter.stream,
                    d25_target=adapter.d25_target,
                )
            coverage = index.coverage(plan.splits)
            dates = tuple(
                requirement.observe(tuple(day for day in requirement.required_dates if day not in next(
                    item.missing_dates for item in coverage
                    if item.strategy is requirement.strategy and item.partition == requirement.partition
                )), "sample_index")
                for requirement in LearnedRankTrainingDateRequirements(plan)
            )
            return learned_rank_training.PreparedLearnedRankSamples(
                counts, coverage, sample_path.stat().st_size, date_coverage=dates,
            )

    @contextmanager
    def fitting(self, required_bytes: int) -> Iterator[learned_rank_training.LearnedRankFittingPort]:
        adapter = self.session.adapter
        with (
            closing(LearnedRankSampleIndex(
                self.directory / "samples.sqlite3", sample_settings=adapter.sample_settings,
                read_only=True, sqlite_policy=adapter.sqlite_policy,
            )) as index,
            ReserveTrainingFittingResources(
                adapter.cpu_admission,
                adapter.memory_admission,
                adapter.compute_threads,
                lambda: required_bytes,
                self.session.check_cancelled,
                memory_first=adapter.execution_options.memory_first,
            ),
        ):
            yield _LearnedRankFitter(index, self.directory, self.session)


@dataclass(frozen=True)
class _LearnedRankFitter:
    index: LearnedRankSampleIndex
    directory: Path
    session: _PinnedLearnedRankSession

    def fit_probability(self, split: LearnedRankDateSplit) -> None:
        adapter = self.session.adapter
        self.session.fitted_models.d25_probability = FitV1D25Probability(
            self.index, self.directory / "d25-probability", split, adapter.settings, self.session.binding(split),
            cancel_requested=self.session.cancel_requested, clock=adapter.clock,
        )


def InspectV1Training(
    source: LearnedRankInputPort,
    model_root: Path,
    settings: V1TrainingSettings,
    *,
    cancel_requested: Callable[[], bool] | None = None,
    compute_threads: int = TOMORROW_TRAINING_COMPUTE_THREADS,
    strategies: tuple[Strategy, ...] = (Strategy.D25,),
    d25_target: PredictionTarget,
) -> learned_rank_training.V1TrainingResult | None:
    """Validate the stored Logistic model against a pinned source and implementation."""
    if type(compute_threads) is not int or compute_threads < 1:
        raise ValueError("training_cpu_request_invalid")
    CheckV1Cancellation(cancel_requested)
    return learned_rank_training.InspectLearnedRankTraining(_LearnedRankInspection(
        _training_source(source, settings, compute_threads, strategies, d25_target), settings, model_root, cancel_requested,
        d25_target=d25_target,
    ))


def InspectV1TrainingDates(
    source: LearnedRankInputPort, settings: V1TrainingSettings, *, d25_target: PredictionTarget,
    compute_threads: int = TOMORROW_TRAINING_COMPUTE_THREADS,
    strategies: tuple[Strategy, ...] = (Strategy.D25,),
) -> learned_rank_training.V1TrainingResult | None:
    identity = _training_source(source, settings, compute_threads, strategies, d25_target)
    try:
        plan = BuildLearnedRankTrainingPlan(identity, settings)
    except ValueError as exc:
        if str(exc) != "learned_rank_calendar_insufficient":
            raise
        return learned_rank_training.V1TrainingResult(
            "blocked", identity.identity_hash, identity.training_input_hash, 0, failure_reasons=(str(exc),),
        )
    bounds = source.snapshot.date_upper_bounds(
        LearnedRankTrainingDateRequirements(plan), history_sessions=settings.history_sessions, history_excludes_signal=True,
    )
    return learned_rank_training.InspectLearnedRankDateAdmission(plan, bounds, basis="metadata_upper_bound")


def RunV1Training(
    input_factory: Callable[[], LearnedRankInputPort],
    model_root: Path,
    *,
    sample_root: Path,
    sample_settings: TrainingSampleSettings,
    history_root: Path,
    settings: V1TrainingSettings,
    progress: TrainingProgressPort | None = None,
    cancel_requested: Callable[[], bool] | None = None,
    aligned_rows: Iterator[HistoryTrainingRow] | None = None,
    aligned_dates: frozenset[date] | None = None,
    memory_admission: TrainingMemoryAdmissionPort | None = None,
    sqlite_policy: SQLiteIoPolicy,
    cpu_admission: TrainingCpuAdmissionPort | None = None,
    compute_threads: int = TOMORROW_TRAINING_COMPUTE_THREADS,
    execution_options: TrainingExecutionOptions = BASELINE_EXECUTION_OPTIONS,
    execution_observer: TrainingExecutionObserverPort | None = None,
    strategies: tuple[Strategy, ...] = (Strategy.D25,),
    d25_target: PredictionTarget,
    clock: Callable[[], datetime] = UtcNow,
) -> learned_rank_training.V1TrainingResult:
    """Hold the pinned source and all disposable resources for the application run."""
    if type(compute_threads) is not int or compute_threads < 1:
        raise ValueError("training_cpu_request_invalid")
    if d25_target.strategy is not Strategy.D25 or strategies != (Strategy.D25,):
        raise ValueError("d25_probability_requires_d25_head")
    return learned_rank_training.TrainLearnedRank(LearnedRankTrainingAdapter(
        input_factory, model_root, sample_root, sample_settings, history_root, settings,
        LearnedRankSampleStream(progress, cancel_requested, aligned_rows, aligned_dates),
        memory_admission, sqlite_policy, cpu_admission,
        compute_threads, execution_options, execution_observer, strategies, d25_target, clock,
    ))


__all__ = [
    "LearnedRankTrainingAdapter",
    "InspectV1Training",
    "InspectV1TrainingDates",
    "RunV1Training",
]
