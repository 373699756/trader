"""Deterministic one-scan training engine shared by trained scoring profiles."""

from __future__ import annotations

import sqlite3
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager, nullcontext
from dataclasses import dataclass, field, replace
from datetime import date, datetime
from pathlib import Path
from typing import Protocol

from lightgbm.basic import LightGBMError

from trader.download.domain.current_industry import CurrentIndustrySnapshot
from trader.download.domain.history_control import HistorySnapshot
from trader.download.domain.history_revision import HistoryTrainingRow
from trader.download.infra.history_control_index import (
    HistoryMaintenanceAlreadyRunningError,
    HistoryMaintenanceLock,
)
from trader.download.infra.history_partition_repack import (
    HistoryPartitionRepackFenceError,
    RequireHistoryRepackIdle,
)
from trader.infra.clock.utc import UtcNow
from trader.infra.serialization.canonical import ContentHash
from trader.infra.sqlite_policy import SQLiteIoPolicy
from trader.recommendation.domain.market.history_alignment import HISTORY_ALIGNMENT_CONTRACT
from trader.recommendation.domain.outcomes.prediction_target import PredictionTarget
from trader.recommendation.domain.publication.models import Strategy
from trader.recommendation.domain.scoring.residualization import TRAINED_HEAD_EXPOSURE_CONTRACT
from trader.training.application.error_diagnostics import CaptureTrainingError
from trader.training.application.profile_training import (
    HeadTrainingResult,
    InspectProfileDateAdmission,
    InspectProfileReuse,
    PreparedTrainingHead,
    PreparedTrainingSamples,
    ProfileFittingPort,
    ProfileTrainingOperationError,
    PublishedTrainingHead,
    TrainingRunResult,
    TrainingStatus,
    TrainProfile,
)
from trader.training.application.resources import (
    TrainingCpuAdmissionPort,
    TrainingExecutionObserverPort,
    TrainingMemoryAdmissionPort,
    TrainingSampleSettings,
)
from trader.training.application.tomorrow_training import TOMORROW_TRAINING_COMPUTE_THREADS, ProductionTrainingWindow
from trader.training.application.training_progress import TrainingProgress, TrainingProgressPort
from trader.training.domain.d25_assessment import D25ProbabilityReceipt
from trader.training.domain.daily_training_input import FrozenDailyInputDescriptor
from trader.training.domain.production_diagnostic_dates import (
    PRODUCTION_DIAGNOSTIC_CONTRACT,
    ProductionDiagnosticDatePlan,
)
from trader.training.domain.profile_training import (
    BuildProfileDiagnosticPlan,
    BuildProfileTrainingPlan,
    PlannedTrainingHead,
    ProfileTrainingDateRequirements,
    ProfileTrainingHead,
    ProfileTrainingPlan,
    ProfileTrainingSource,
)
from trader.training.domain.tra_checkpoints import TraCheckpointEpochs
from trader.training.domain.training_date_coverage import TrainingDateCoverage
from trader.training.infra.d25.calibration import D25ProbabilityCalibrationError
from trader.training.infra.d25.probability_model import (
    D25ProbabilityBinding,
    D25ProbabilityModel,
    PublishD25Probability,
    ReadD25ProbabilityReceipt,
    RecoverD25ProbabilityModel,
)
from trader.training.infra.d25.training import D25EventFitRequest, FitD25Probability
from trader.training.infra.execution_options import TrainingExecutionOptions
from trader.training.infra.fitting_resources import ReserveTrainingFittingResources, TrainingFittingReservation
from trader.training.infra.fitting_settings import LightGBMFittingParameters
from trader.training.infra.history.history_training_input import (
    HistoryTrainingInputError,
    HistoryTrainingInputSnapshot,
    SQLiteHistoryTrainingInputSnapshot,
)
from trader.training.infra.implementation_identity import LaneTrainingImplementationIdentity
from trader.training.infra.model_bundles.contracts import TrainedHeadContract, TrainedProfileContract
from trader.training.infra.model_bundles.profile_publication import RequireStrategyPublicationReady
from trader.training.infra.sample_builder import (
    BuildTrainingSamples,
    TrainingHistorySourcePort,
    TrainingSampleBuildRequest,
)
from trader.training.infra.sample_cache import PruneEmptySampleDirectories, SampleCacheBytes, TrainingSampleCache
from trader.training.infra.sample_index import SQLiteTrainingSampleIndex
from trader.training.infra.sample_schema import TrainingFeatureNames
from trader.training.infra.sample_sequences import SEQUENCE_FORMAT, SampleSequenceLayout
from trader.training.infra.tra.settings import TraFittingParameters
from trader.training.infra.training_contract import BuildTrainingContractHash
from trader.training.infra.training_settings import ProfileTrainingSettings


class _TrainingInputSnapshotPort(TrainingHistorySourcePort, Protocol):
    snapshot: HistoryTrainingInputSnapshot

    def industry_sample_upper_bounds(
        self, allowed_dates: frozenset[date], required_sessions: int, anchors: frozenset[date]
    ) -> tuple[tuple[str, int], ...]: ...

    @property
    def history_root(self) -> Path: ...

    @property
    def published_snapshot(self) -> HistorySnapshot: ...

    def describe_frozen_daily_input(self) -> FrozenDailyInputDescriptor: ...


@dataclass(frozen=True)
class ProfileTrainingRequest:
    history_root: Path
    train_root: Path
    profile: TrainedProfileContract
    contracts: tuple[TrainedHeadContract, ...]
    settings: ProfileTrainingSettings
    sample_root: Path = field(kw_only=True)
    sample_settings: TrainingSampleSettings = field(kw_only=True)
    industry_snapshot: CurrentIndustrySnapshot = field(kw_only=True)
    progress: TrainingProgressPort | None = None
    expected_history_snapshot_hash: str | None = None
    memory_admission: TrainingMemoryAdmissionPort | None = None
    cpu_admission: TrainingCpuAdmissionPort | None = None
    compute_threads: int = field(default=TOMORROW_TRAINING_COMPUTE_THREADS, kw_only=True)
    execution_options: TrainingExecutionOptions = field(default_factory=TrainingExecutionOptions, kw_only=True)
    memory_capacity_bytes: int | None = field(default=None, kw_only=True)
    execution_observer: TrainingExecutionObserverPort | None = field(default=None, kw_only=True)
    d25_target: PredictionTarget = field(kw_only=True)
    clock: Callable[[], datetime] = field(default=UtcNow, kw_only=True)
    cancel_requested: Callable[[], bool] | None = field(default=None, kw_only=True)

    def __post_init__(self) -> None:
        strategies = tuple(contract.strategy for contract in self.contracts)
        self.settings.require_profile(self.profile)
        if type(self.compute_threads) is not int or self.compute_threads < 1:
            raise ValueError("training_cpu_request_invalid")
        if self.memory_capacity_bytes is not None and (
            type(self.memory_capacity_bytes) is not int or self.memory_capacity_bytes < 1
        ):
            raise ValueError("training_memory_capacity_invalid")
        if (
            self.contracts != self.profile.heads
            or len(set(strategies)) != len(strategies)
            or any(contract != self.profile.head_for_strategy(contract.strategy) for contract in self.contracts)
            or (self.profile.algorithm in {"lightgbm", "lambdarank"}) != isinstance(self.settings.fitting, LightGBMFittingParameters)
            or (self.profile.algorithm == "tra") != isinstance(self.settings.fitting, TraFittingParameters)
            or (
                self.d25_target.strategy is not Strategy.D25 or strategies != (Strategy.D25,)
            )
        ):
            raise ValueError("profile training request contains a foreign or duplicate head contract")


def RunProfileTraining(request: ProfileTrainingRequest, *, sqlite_policy: SQLiteIoPolicy) -> TrainingRunResult:
    return _run_training(
        replace(
            request,
            train_root=request.train_root / request.profile.output_directory,
            sample_root=request.sample_root / request.profile.output_directory,
        ), sqlite_policy=sqlite_policy
    )


def RunRepackProfileTraining(request: ProfileTrainingRequest, *, sqlite_policy: SQLiteIoPolicy) -> TrainingRunResult:
    if request.expected_history_snapshot_hash is None:
        raise ValueError("repack training requires an expected history snapshot hash")
    return RunProfileTraining(request, sqlite_policy=sqlite_policy)


def _run_training(request: ProfileTrainingRequest, *, sqlite_policy: SQLiteIoPolicy) -> TrainingRunResult:
    _publish(request.progress, TrainingProgress("resource_preflight", "completed", 1, 1))
    _publish(request.progress, TrainingProgress("input_read", "started", 0, 1))
    try:
        history = SQLiteHistoryTrainingInputSnapshot.open(
            request.history_root, industry_snapshot=request.industry_snapshot, sqlite_policy=sqlite_policy,
        )
    except (HistoryTrainingInputError, OSError, ValueError) as exc:
        heads = tuple(_unavailable_result(item, _reason(exc)) for item in request.contracts)
        return TrainingRunResult(None, "", 0, heads)
    _publish(request.progress, TrainingProgress("input_read", "completed", 1, 1))
    _publish(request.progress, TrainingProgress("training_preparation", "started", 0, 1))
    try:
        # Full-history maintenance and either training profile are deliberately
        # serialized: concurrent multi-gigabyte scans make a rotating disk seek
        # bound even though the published snapshot itself is immutable.
        training_lock = request.train_root.parent / f".{request.profile.profile_id}.training.lock"
        with (
            HistoryMaintenanceLock(history.history_root.with_name(".history.lock")),
            HistoryMaintenanceLock(training_lock),
        ):
            history = SQLiteHistoryTrainingInputSnapshot.open(
                request.history_root, industry_snapshot=request.industry_snapshot, sqlite_policy=sqlite_policy,
            )
            try:
                RequireHistoryRepackIdle(history.history_root)
            except HistoryPartitionRepackFenceError:
                if request.expected_history_snapshot_hash != history.snapshot.snapshot_hash:
                    raise
            return _run_profile_training(history, request, sqlite_policy=sqlite_policy)
    except HistoryMaintenanceAlreadyRunningError:
        heads = tuple(
            _blocked_from_snapshot(item, history.snapshot, "history_maintenance_running") for item in request.contracts
        )
        return TrainingRunResult(None, history.snapshot.training_input_hash, 0, heads)
    except HistoryPartitionRepackFenceError:
        heads = tuple(
            _blocked_from_snapshot(item, history.snapshot, "history_archive_repack_activation_pending")
            for item in request.contracts
        )
        return TrainingRunResult(None, history.snapshot.training_input_hash, 0, heads)


def FitSelectedProfile(
    history: _TrainingInputSnapshotPort,
    request: ProfileTrainingRequest,
    cache: TrainingSampleCache,
    aligned_rows: Iterator[HistoryTrainingRow], *, sqlite_policy: SQLiteIoPolicy,
) -> TrainingRunResult:
    """Caller owns history/profile locks; connections belong exclusively to this worker."""
    return _run_profile_training(history, request, prepared_cache=cache, aligned_rows=aligned_rows, sqlite_policy=sqlite_policy)


def InspectSelectedProfile(
    history: _TrainingInputSnapshotPort,
    request: ProfileTrainingRequest, *, sqlite_policy: SQLiteIoPolicy,
) -> tuple[ProfileTrainingRequest, TrainingSampleCache, frozenset[date], TrainingRunResult | None]:
    request = replace(
        request,
        train_root=request.train_root / request.profile.output_directory,
        sample_root=request.sample_root / request.profile.output_directory,
    )
    split, reason = _prepare_locked_split(history.snapshot, request.profile, request.settings)
    if split is None:
        raise ValueError(reason)
    cache = _sample_cache_for(history.snapshot, split, request, sqlite_policy=sqlite_policy)
    reused = _reuse_profile(history, request)
    if reused is None:
        plan = BuildProfileTrainingPlan(_read_profile_source(history, request))
        bounds = history.snapshot.date_upper_bounds(
            ProfileTrainingDateRequirements(plan), history_sessions=request.profile.history_sessions,
            history_excludes_signal=True,
        )
        blocked = InspectProfileDateAdmission(plan, bounds, basis="metadata_upper_bound")
        if blocked is not None:
            return request, cache, frozenset(), blocked
        RequireStrategyPublicationReady(request.train_root, Strategy.D25)
    dates = frozenset() if reused is not None or cache.inspect() else _production_window(history.snapshot, split).readable_dates
    return request, cache, dates, reused


def _run_profile_training(
    history: _TrainingInputSnapshotPort,
    request: ProfileTrainingRequest,
    *,
    prepared_cache: TrainingSampleCache | None = None,
    aligned_rows: Iterator[HistoryTrainingRow] | None = None,
    sqlite_policy: SQLiteIoPolicy,
) -> TrainingRunResult:
    return TrainProfile(
        _ProfileTrainingAdapter(history, request, sqlite_policy, prepared_cache, aligned_rows),
        progress=request.progress,
    )


@contextmanager
def _training_errors() -> Iterator[None]:
    try:
        yield
    except (InterruptedError, ProfileTrainingOperationError):
        raise
    except (HistoryTrainingInputError, LightGBMError, OSError, ValueError, RuntimeError, sqlite3.Error) as exc:
        raise ProfileTrainingOperationError(_reason(exc)) from exc


@dataclass
class _ProfileTrainingAdapter:
    history: _TrainingInputSnapshotPort
    request: ProfileTrainingRequest
    sqlite_policy: SQLiteIoPolicy
    cache: TrainingSampleCache | None
    aligned_rows: Iterator[HistoryTrainingRow] | None

    def read_source(self) -> ProfileTrainingSource:
        with _training_errors():
            self.history, target_matches = _reopen_expected_snapshot(
                self.history, self.request.expected_history_snapshot_hash, sqlite_policy=self.sqlite_policy,
            )
            if target_matches and self.cache is None:
                # Direct runs have no selected-profile preflight to restore the last publication.
                RecoverD25ProbabilityModel(self.request.train_root.parent, self.request.profile.profile_id)
            return _read_profile_source(self.history, self.request, target_matches=target_matches)

    def date_upper_bounds(self, plan: ProfileTrainingPlan) -> tuple[TrainingDateCoverage, ...]:
        return self.history.snapshot.date_upper_bounds(
            ProfileTrainingDateRequirements(plan), history_sessions=self.request.profile.history_sessions,
            history_excludes_signal=True,
        )

    def has_industry_window(
        self, readable_dates: frozenset[date], anchors: frozenset[date] | None = None,
    ) -> bool:
        with _training_errors():
            if anchors is None:
                return self.history.has_industry_window(readable_dates, 1)
            return self.history.has_industry_window(readable_dates, 1, anchor_dates=anchors)

    def industry_sample_upper_bounds(
        self, readable_dates: frozenset[date], anchors: frozenset[date],
    ) -> tuple[tuple[str, int], ...]:
        with _training_errors():
            return self.history.industry_sample_upper_bounds(readable_dates, 1, anchors)

    def prepare_samples(
        self, plan: ProfileTrainingPlan, window: ProductionTrainingWindow,
    ) -> PreparedTrainingSamples:
        with _training_errors():
            request, snapshot = self.request, self.history.snapshot
            inspected = self.cache is not None
            if self.cache is None:
                # Direct runs always replace the model and do not go through InspectSelectedProfile.
                RequireStrategyPublicationReady(request.train_root, Strategy.D25)
                self.cache = _sample_cache_for(snapshot, plan.split, request, sqlite_policy=self.sqlite_policy)
            request.train_root.mkdir(parents=True, exist_ok=True)
            cache = self.cache
            _publish(request.progress, TrainingProgress("sample_cache", "started", 0, 1))
            with cache.open(inspected=inspected) as samples:
                _publish(request.progress, TrainingProgress("sample_cache", "completed", 1, 1, int(cache.reused)))
                _prepare_samples(
                    TrainingSampleBuildRequest(
                        self.history, snapshot.training_codes, window, samples, request.profile, request.progress,
                        d25_target=request.d25_target,
                    ),
                    cache, aligned_rows=self.aligned_rows, observer=request.execution_observer,
                )
                coverage = tuple(item for contract in request.contracts for item in samples.coverage(contract))
                dates = []
                for requirement in ProfileTrainingDateRequirements(plan):
                    contract = next(item for item in request.contracts if item.strategy is requirement.strategy)
                    partition = "training" if requirement.partition == "fitting" else requirement.partition
                    gaps = next(item.missing for item in coverage if (
                        item.target == contract.target_column and item.partition == partition
                    ))
                    missing = frozenset(item.trade_date for item in gaps)
                    available = tuple(day for day in requirement.required_dates if day not in missing)
                    dates.append(requirement.observe(available, "sample_index"))
                return PreparedTrainingSamples(coverage, samples.database_size_bytes, date_coverage=tuple(dates))

    def _require_cache(self) -> TrainingSampleCache:
        if self.cache is None:
            raise RuntimeError("profile_training_samples_not_prepared")
        return self.cache

    def _memory_requirement(self, samples: SQLiteTrainingSampleIndex) -> int:
        request = self.request
        counts = samples.industry_counts(request.contracts[0])
        width = len(request.contracts[0].feature_positions)
        event_rows = (
            sum(item.training + item.early_stopping for item in counts)
            if request.profile.has_event_ranker
            else max((item.training for item in counts), default=0)
        )
        event_matrix_bytes = event_rows * (width + 1) * 8
        score_bytes = sum(item.calibration + item.validation for item in counts) * 64
        if isinstance(request.settings.fitting, TraFittingParameters):
            # Retain one float64 logits triplet per checkpoint, plus row identity and daily ranking evidence.
            logits_bytes = len(TraCheckpointEpochs(request.settings.fitting.epochs)) * 3 * 8
            score_bytes = sum(
                item.calibration * (56 + logits_bytes) + item.validation * (440 + logits_bytes) for item in counts
            )
            batch_arrays = request.settings.fitting.batch_size * (width + 1) * 24
            estimate = 512 * 1024**2 + event_matrix_bytes + batch_arrays + score_bytes
        else:
            estimate = 256 * 1024**2 + event_matrix_bytes * 4 + score_bytes
        return estimate

    @contextmanager
    def fitting(self, plan: ProfileTrainingPlan) -> Iterator[ProfileFittingPort]:
        with _training_errors():
            request, cache = self.request, self._require_cache()
            with (
                cache.open_prepared(plan.split.content_hash) as samples,
                ExitStack() as resources,
            ):
                requested_threads = (
                    request.settings.fitting.compute_threads
                    if isinstance(request.settings.fitting, TraFittingParameters) else request.compute_threads
                )
                reservation = resources.enter_context(ReserveTrainingFittingResources(
                    request.cpu_admission, request.memory_admission, requested_threads,
                    lambda: self._memory_requirement(samples),
                    lambda: _publish(request.progress, TrainingProgress("event_model_fit", "running", 0, 1)),
                    memory_first=request.execution_options.memory_first,
                ))
                yield _ProfileFittingAdapter(self, plan, samples, reservation)

    def clear_samples(self) -> None:
        with _training_errors():
            self._require_cache().clear()
            PruneEmptySampleDirectories(self.request.sample_root, self.request.sample_root.parent)

    def sample_peak_bytes(self) -> int:
        return SampleCacheBytes(self.cache)


@dataclass
class _ProfileFittingAdapter:
    owner: _ProfileTrainingAdapter
    plan: ProfileTrainingPlan
    samples: SQLiteTrainingSampleIndex
    reservation: TrainingFittingReservation
    fitted: D25ProbabilityModel | None = None

    def prepare_head(self, head: PlannedTrainingHead) -> PreparedTrainingHead:
        request = self.owner.request
        snapshot = self.owner.history.snapshot
        binding = _probability_binding(request, self.plan, snapshot)
        result = replace(
            _base_result(request.contracts[0], "engineering_ready", snapshot),
            run_id=self.plan.run_id, label_cutoff=head.label_cutoff, source_cutoff=snapshot.source_cutoff,
            diagnostic_plan=self.plan.split, sample_database_peak_bytes=self.owner.sample_peak_bytes(),
        )

        def checkpoint() -> None:
            if request.cancel_requested is not None and request.cancel_requested():
                raise InterruptedError("d25_probability_training_cancelled")

        with _training_errors():
            checkpoint()
            try:
                self.fitted = FitD25Probability(
                    self.samples,
                    D25EventFitRequest(
                        request.profile.profile_id, request.contracts[0], self.plan.split,
                        request.settings.fitting, self.reservation.compute_threads, binding,
                    ),
                    checkpoint, progress=request.progress.publish if request.progress is not None else None,
                    clock=request.clock,
                )
            except D25ProbabilityCalibrationError as exc:
                return PreparedTrainingHead(replace(
                    result, status="blocked", failure_reasons=(str(exc),),
                    diagnostic=CaptureTrainingError(exc), probability_calibration_failed=True,
                ), False)
            checkpoint()
            assessment = self.fitted.assessment
            return PreparedTrainingHead(replace(
                result, report_hash=ContentHash(assessment), industry_count=len(self.fitted.industry_models),
                training_rows=assessment.training_rows, validation_rows=assessment.scored_rows,
            ), True)

    def publish_probability(self) -> D25ProbabilityReceipt:
        request = self.owner.request
        if self.fitted is None:
            raise ProfileTrainingOperationError("d25_probability_not_fitted")
        with _training_errors():
            if request.execution_options.release_cpu_before_publish:
                self.reservation.release_cpu()
            if request.cancel_requested is not None and request.cancel_requested():
                raise InterruptedError("d25_probability_training_cancelled")
            self.owner._require_cache().require_unchanged()
            return self.fitted.receipt(PublishD25Probability(request.train_root.parent, self.fitted))


def _sample_cache_for(
    snapshot: HistoryTrainingInputSnapshot,
    split: ProductionDiagnosticDatePlan,
    request: ProfileTrainingRequest, *, sqlite_policy: SQLiteIoPolicy,
) -> TrainingSampleCache:
    feature_names = TrainingFeatureNames(request.profile.heads)
    feature_count = len(feature_names)
    sequence_layout = SampleSequenceLayout(feature_count - 60 * 6, 60, 6) if request.profile.algorithm == "tra" else None
    cache_identity = ContentHash(
        (
            LaneTrainingImplementationIdentity(Strategy.D25, request.profile.profile_id),
            snapshot.training_input_hash,
            snapshot.input_descriptor_hash,
            request.profile.profile_id,
            request.d25_target.identity,
            split.content_hash,
            feature_count,
            SEQUENCE_FORMAT if sequence_layout else "monthly_samples",
            HISTORY_ALIGNMENT_CONTRACT,
            PRODUCTION_DIAGNOSTIC_CONTRACT,
            ("completed_sessions_before_signal", request.profile.history_sessions),
            request.profile.momentum_horizons,
            request.profile.market_state_momentum_horizons,
            request.profile.raw_feature_manifest.content_hash,
            TRAINED_HEAD_EXPOSURE_CONTRACT,
            tuple(
                (contract.feature_manifest.content_hash, contract.label_target, contract.maturity_sessions)
                for contract in request.contracts
            ),
        )
    )
    return TrainingSampleCache(
        request.sample_root,
        cache_identity,
        feature_names,
        split.content_hash,
        sequence_layout=sequence_layout,
        sample_settings=request.sample_settings,
        progress=lambda phase, state, done, total: _publish(
            request.progress,
            TrainingProgress(
                "sample_cache_check" if phase == "checking" else "sample_cache_seal", state, done, total
            ),
        ), sqlite_policy=sqlite_policy,
    )


def _prepare_samples(
    request: TrainingSampleBuildRequest,
    cache: TrainingSampleCache,
    *,
    aligned_rows: Iterator[HistoryTrainingRow] | None = None,
    observer: TrainingExecutionObserverPort | None = None,
) -> None:
    if not cache.reused:
        with observer.sample_build(request.profile.profile_id) if observer is not None else nullcontext():
            BuildTrainingSamples(request, aligned_rows=aligned_rows,
                                 aligned_dates=request.window.readable_dates if aligned_rows is not None else None)
    if request.index.count() == 0:
        raise ValueError("profile_training_rows_empty")
    if not cache.reused:
        cache.seal(request.index)


def _production_window(snapshot: HistoryTrainingInputSnapshot, split: ProductionDiagnosticDatePlan) -> ProductionTrainingWindow:
    return ProductionTrainingWindow(
        split, tuple(day for day in snapshot.calendar.open_dates if day <= snapshot.source_cutoff),
    )


def _reopen_expected_snapshot(
    history: _TrainingInputSnapshotPort,
    expected_snapshot_hash: str | None, *, sqlite_policy: SQLiteIoPolicy,
) -> tuple[_TrainingInputSnapshotPort, bool]:
    if expected_snapshot_hash is None:
        return history, True
    reopened = SQLiteHistoryTrainingInputSnapshot.open(
        history.history_root, industry_snapshot=history.snapshot.industry_snapshot, sqlite_policy=sqlite_policy,
    )
    return reopened, reopened.snapshot.snapshot_hash == expected_snapshot_hash


def _prepare_locked_split(
    snapshot: HistoryTrainingInputSnapshot,
    profile: TrainedProfileContract,
    settings: ProfileTrainingSettings,
) -> tuple[ProductionDiagnosticDatePlan | None, str]:
    try:
        split = BuildProfileDiagnosticPlan(
            snapshot.calendar.open_dates,
            source_cutoff=snapshot.source_cutoff,
            fit_sessions=settings.fit_dates,
            history_sessions=profile.history_sessions,
            algorithm=profile.algorithm,
            v2_window=settings.v2_window,
        )
    except ValueError as exc:
        return None, _reason(exc)
    return split, ""


def _read_profile_source(
    history: _TrainingInputSnapshotPort, request: ProfileTrainingRequest, *, target_matches: bool = True,
) -> ProfileTrainingSource:
    snapshot = history.snapshot
    return ProfileTrainingSource(
        request.profile.profile_id, request.profile.algorithm, snapshot.calendar.open_dates,
        snapshot.source_cutoff, snapshot.snapshot_hash, snapshot.input_scope,
        len(snapshot.training_codes), snapshot.universe_count, request.settings.fit_dates,
        request.profile.history_sessions, request.settings.fitting.minimum_industry_training_rows,
        tuple(ProfileTrainingHead(
            contract.strategy, contract.maturity_sessions,
            BuildTrainingContractHash(request.profile, contract, request.settings, compute_threads=request.compute_threads),
        ) for contract in request.contracts),
        history.describe_frozen_daily_input(), target_matches, target=request.d25_target,
        industry_content_hash=snapshot.industry_snapshot.content_hash,
        v2_window=request.settings.v2_window,
    )


def _probability_binding(
    request: ProfileTrainingRequest, plan: ProfileTrainingPlan, snapshot: HistoryTrainingInputSnapshot,
) -> D25ProbabilityBinding:
    head, = plan.heads
    return D25ProbabilityBinding(
        target=request.d25_target, input_hash=snapshot.training_input_hash,
        training_contract_hash=head.training_contract_hash,
        source_cutoff=snapshot.source_cutoff, label_cutoff=head.label_cutoff,
        price_snapshot_hash=snapshot.snapshot_hash, industry_content_hash=snapshot.industry_snapshot.content_hash,
        training_run_hash=plan.run_id, industry_snapshot=snapshot.industry_snapshot,
        training_calendar=plan.source.calendar, date_settings=plan.source.fit_sessions,
        v2_window=plan.source.v2_window,
    )


def _reuse_profile(history: _TrainingInputSnapshotPort, request: ProfileTrainingRequest) -> TrainingRunResult | None:
    root = request.train_root.parent
    profile = request.profile.profile_id
    RecoverD25ProbabilityModel(root, profile)
    source = _read_profile_source(history, request)
    plan = BuildProfileTrainingPlan(source)
    binding = _probability_binding(request, plan, history.snapshot)
    try:
        receipt = ReadD25ProbabilityReceipt(root, profile, binding)
    except InterruptedError:
        raise
    except (OSError, ValueError):
        return None
    if receipt is None:
        return None
    assessment = receipt.assessment
    result = replace(
        _base_result(request.contracts[0], "engineering_ready", history.snapshot),
        run_id=plan.run_id, model_hash=receipt.probability_hash, report_hash=ContentHash(assessment),
        training_rows=assessment.training_rows, validation_rows=assessment.scored_rows,
        industry_count=receipt.model_count, label_cutoff=binding.label_cutoff, source_cutoff=binding.source_cutoff,
        diagnostic_plan=plan.split, probability=receipt,
    )
    return InspectProfileReuse(source, (PublishedTrainingHead(result, binding.training_contract_hash),))


def _base_result(
    contract: TrainedHeadContract,
    status: TrainingStatus,
    snapshot: HistoryTrainingInputSnapshot,
) -> HeadTrainingResult:
    return HeadTrainingResult(
        contract.strategy,
        status,
        snapshot.input_scope,
        None,
        snapshot.training_input_hash,
        len(snapshot.training_codes),
        snapshot.universe_count,
        "",
        "",
        0,
        0,
        0,
        (),
    )


def _blocked_from_snapshot(
    contract: TrainedHeadContract,
    snapshot: HistoryTrainingInputSnapshot,
    reason: str,
) -> HeadTrainingResult:
    return replace(_base_result(contract, "blocked", snapshot), failure_reasons=(reason,))


def _unavailable_result(contract: TrainedHeadContract, reason: str) -> HeadTrainingResult:
    return HeadTrainingResult(contract.strategy, "blocked", "unavailable", None, "", 0, 0, "", "", 0, 0, 0, (reason,))


def _publish(progress: TrainingProgressPort | None, update: TrainingProgress) -> None:
    if progress is not None:
        progress.publish(update)


def _reason(exc: BaseException) -> str:
    if str(exc).startswith("training_memory_request_exceeds_budget:"):
        return str(exc)
    if isinstance(exc, sqlite3.Error):
        return "training_database_failed"
    value = str(exc).lower()
    if value.startswith("d25_probability_"):
        return value
    if value in {
        "history_manifest_unavailable",
        "history_manifest_parent_unavailable",
        "profile_training_rows_empty",
        "profile_training_effective_dates_insufficient",
        "history_alignment_calendar_mismatch",
        "history_alignment_source_day_missing",
        "history_alignment_duplicate_row",
        "history_alignment_row_outside_calendar",
        "history_industry_coverage_insufficient",
        "history_industry_split_coverage_insufficient",
        "history_industry_training_rows_insufficient",
        "history_training_data_incomplete",
        "training_sample_cache_changed_after_inspection",
        "training_sample_cache_changed_during_seal",
        "training_sample_cache_not_prepared",
        "training_split_unavailable",
        "production_diagnostic_calendar_insufficient",
        "production_diagnostic_calendar_or_settings_invalid",
        "production_diagnostic_date_plan_invalid",
        "invalid_probability_model_quality",
        "baseline_training_constant_brier_invalid",
    }:
        return value
    return (
        "history_manifest_unavailable" if "manifest" in value or "no such file" in value else "profile_training_failed"
    )


__all__ = [
    "FitSelectedProfile",
    "InspectSelectedProfile",
    "ProfileTrainingRequest",
    "RunProfileTraining",
    "RunRepackProfileTraining",
]
