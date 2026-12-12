"""Resolve the training cadence from the published history and bundle identities."""

from __future__ import annotations

from trader.infra.sqlite_policy import SQLiteIoPolicy
from trader.infra.cache_contracts import BoundedCache

import calendar as month_calendar
import threading
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import date, datetime
from functools import partial
from pathlib import Path

from trader.download.domain.history_control import HistoryPublishedControlState, HistorySnapshot
from trader.download.domain.current_industry import CurrentIndustrySnapshot
from trader.download.infra.history_control_index import (
    HistoryControlError,
    HistoryControlIndex,
)
from trader.download.infra.history_snapshot_reader import (
    HistoryPartitionRevisionComparison,
    HistorySnapshotReader,
    HistorySnapshotReadError,
    RouteHistoryMonths,
)
from trader.recommendation.domain.outcomes.prediction_target import PredictionTarget, PredictionTargets
from trader.recommendation.domain.publication.models import Strategy
from trader.recommendation.domain.scoring.profile_identity import ScoringProfileId
from trader.training.domain.evaluation.research_identity import CanonicalResearchHash
from trader.training.domain.training_input_identity import BuildTrainingInputHash
from trader.training.infra.history.history_training_expectation import HistoryTrainingExpectation
from trader.training.infra.history.profile_inspection import StartupProfileInspections
from trader.training.domain.model_publication import D25_PROBABILITY_TARGET_MISMATCH, HeadTrainingStatus, ModelPublicationIdentity
from trader.training.infra.training_attempts import ReadTrainingAttempt
from trader.training.domain.training_due import (
    CalculateTrainingCacheInvalidationDates,
    CalculateTrainingDue,
    TrainingDueRequest,
    TrainingDueState,
)
from trader.training.infra.d25.contracts import StandardD25Profile
from trader.training.infra.d25.model_document import ReadD25MetadataDocument
from trader.training.infra.history.training_maintenance_index import TrainingMaintenanceError, TrainingMaintenanceIndex
from trader.training.infra.model_bundles.bundle_codec import ModelBundleContractError, ModelBundleIntegrityError
from trader.training.infra.model_bundles.bundle_snapshot import (
    PublishedHeadBundle,
)
from trader.training.infra.model_bundles.contracts import TrainedProfileContract
from trader.training.infra.model_bundles.profile_publication import (
    InspectPublishedProfileBundles,
    ProfilePublicationBusyError,
    ProfilePublicationLock,
    ReadPublishedProfileIdentities,
)
from trader.training.infra.research.close_return.selection import ResearchCloseReturnProfile
from trader.training.infra.tomorrow.artifact import ReadTomorrowPublicationIdentity, TomorrowTrainingContract, TomorrowTrainingContractMismatch
from trader.training.infra.tomorrow.settings import TomorrowFitSettings


@dataclass(frozen=True)
class HistoryTrainingDueEvaluation:
    history_root: Path
    published_snapshot: HistorySnapshot
    state: TrainingDueState
    bundle: PublishedHeadBundle | None
    revised_dates: tuple[date, ...]
    invalidated_cache_dates: tuple[date, ...]


@dataclass(frozen=True)
class HistoryTrainingDueQuery:
    history_root: Path
    training_root: Path
    observed_at: datetime
    profile: TrainedProfileContract
    strategy: Strategy = Strategy.TOMORROW
    maintenance_path: Path = field(kw_only=True)
    industry_snapshot: CurrentIndustrySnapshot = field(kw_only=True)
    expected_training_contract_hash: str = field(kw_only=True)
    persist: bool = True
    inspected: tuple[PublishedHeadBundle, ...] | None = None
    inspected_invalid: bool = False

    def __post_init__(self) -> None:
        value = self.expected_training_contract_hash
        if len(value) != 64 or any(character not in "0123456789abcdef" for character in value):
            raise ValueError("training_maintenance_contract_hash_invalid")


def EvaluateHistoryTrainingDue(query: HistoryTrainingDueQuery, *, sqlite_policy: SQLiteIoPolicy) -> HistoryTrainingDueEvaluation | None:
    """Read and persist one immutable due observation.

    A missing published snapshot is intentionally returned as ``None``: callers
    project that condition as ``history_manifest_unavailable`` instead of
    fabricating a cadence baseline.
    """

    history_root = query.history_root
    profile = query.profile
    strategy = query.strategy
    expected_training_contract_hash = query.expected_training_contract_hash
    control = HistoryControlIndex(history_root / "catalog.sqlite3", sqlite_policy=sqlite_policy)
    maintenance = TrainingMaintenanceIndex(query.maintenance_path, sqlite_policy=sqlite_policy)
    try:
        state = control.load_state()
    except HistoryControlError:
        return None
    current_snapshot = state.published_snapshot
    if current_snapshot is None:
        return None
    calendar = next((item for item in state.calendars if item.content_hash == current_snapshot.calendar_hash), None)
    universe = next((item for item in state.universes if item.content_hash == current_snapshot.universe_hash), None)
    if calendar is None or universe is None:
        return None
    industry = query.industry_snapshot.project(tuple(item.code for item in universe.securities))
    training_input_hash = BuildTrainingInputHash(current_snapshot.content_hash, industry.content_hash)

    bundle, bundle_invalid = (
        (next((item for item in query.inspected if item.strategy is strategy), None), query.inspected_invalid)
        if query.inspected is not None
        else _current_bundle(query.training_root, profile, strategy)
    )
    current_label_cutoff = _mature_label_cutoff(calendar.open_dates, current_snapshot.data_cutoff, profile, strategy)
    if bundle_invalid:
        due_identity = _due_identity(query, training_input_hash, None, invalid=True)
        due = CalculateTrainingDue(
            TrainingDueRequest(
                due_identity=due_identity,
                baseline_label_cutoff=None,
                current_label_cutoff=current_label_cutoff,
                calendar_dates=calendar.open_dates,
                input_revision=False,
                observed_at=query.observed_at,
                data_complete=current_label_cutoff is not None,
                training_contract_changed=True,
            )
        )
        if query.persist:
            due = _persist_due_observation(maintenance, due)
        return HistoryTrainingDueEvaluation(history_root, current_snapshot, due, None, (), ())
    baseline_cutoff = bundle.label_cutoff if bundle is not None else None
    baseline = (
        next((item for item in state.snapshots if item.content_hash == bundle.price_snapshot_hash), None)
        if bundle is not None
        else None
    )
    data_complete = bundle is None or baseline is not None
    revised_dates: tuple[date, ...] = ()
    if bundle is not None and baseline is not None and baseline.content_hash != current_snapshot.content_hash:
        try:
            revised_dates = _revised_dates_since_bundle(
                history_root,
                baseline,
                current_snapshot,
                calendar.open_dates,
                bundle.label_cutoff, sqlite_policy=sqlite_policy,
            )
        except (HistorySnapshotReadError, OSError, ValueError):
            data_complete = False
    industry_revision = False
    baseline_industry_hash = None
    if bundle is not None and baseline is not None:
        baseline_universe = next((item for item in state.universes if item.content_hash == baseline.universe_hash), None)
        if baseline_universe is None:
            data_complete = False
        else:
            baseline_industry = query.industry_snapshot.project(tuple(item.code for item in baseline_universe.securities))
            baseline_industry_hash = baseline_industry.content_hash
            industry_revision = (
                BuildTrainingInputHash(bundle.price_snapshot_hash, baseline_industry.content_hash) != bundle.training_input_hash
            )
    input_revision = bool(revised_dates) or industry_revision
    training_contract_changed = bundle is not None and bundle.training_contract_hash != expected_training_contract_hash
    invalidated_dates = CalculateTrainingCacheInvalidationDates(
        calendar.open_dates,
        revised_dates,
        dependency_sessions=(
            profile.history_sessions if profile.algorithm == "tcn" else profile.history_sessions - 1
        ),
    )
    due_identity = _due_identity(
        query, training_input_hash, bundle.metadata_hash if bundle else None,
        baseline_industry_hash=baseline_industry_hash,
    )
    due_identity += ":" + CanonicalResearchHash((data_complete, revised_dates, current_label_cutoff))[:16]
    due = CalculateTrainingDue(
        TrainingDueRequest(
            due_identity=due_identity,
            baseline_label_cutoff=baseline_cutoff,
            current_label_cutoff=current_label_cutoff,
            calendar_dates=calendar.open_dates,
            input_revision=input_revision,
            observed_at=query.observed_at,
            data_complete=data_complete,
            training_contract_changed=training_contract_changed,
        )
    )
    previous = maintenance.read_due_state(due.due_identity)
    if previous is None and query.persist:
        maintenance.save_due_state(due)
    elif previous is not None:
        due = previous
    return HistoryTrainingDueEvaluation(
        history_root,
        current_snapshot,
        due,
        bundle,
        revised_dates,
        invalidated_dates,
    )


def _persist_due_observation(control: TrainingMaintenanceIndex, due: TrainingDueState) -> TrainingDueState:
    previous = control.read_due_state(due.due_identity)
    if previous is not None:
        return previous
    control.save_due_state(due)
    return due


def _due_identity(
    query: HistoryTrainingDueQuery, training_input_hash: str, metadata_hash: str | None,
    *, invalid: bool = False, baseline_industry_hash: str | None = None,
) -> str:
    return (
        "due-"
        + CanonicalResearchHash(
            (
                query.profile.profile_id,
                query.strategy.value,
                training_input_hash,
                baseline_industry_hash,
                metadata_hash,
                query.expected_training_contract_hash,
                invalid,
            )
        )[:32]
    )


def _revised_dates_since_bundle(
    history_root: Path,
    baseline: HistorySnapshot,
    current_snapshot: HistorySnapshot,
    calendar_dates: tuple[date, ...],
    baseline_label_cutoff: date, *, sqlite_policy: SQLiteIoPolicy,
) -> tuple[date, ...]:
    start = calendar_dates[0]
    end = min(baseline_label_cutoff, baseline.data_cutoff, current_snapshot.data_cutoff)
    if start > end:
        return ()
    baseline_months = {(item.calendar_year, item.calendar_month): item for item in baseline.partitions}
    current_months = {(item.calendar_year, item.calendar_month): item for item in current_snapshot.partitions}
    history = HistorySnapshotReader(history_root, sqlite_policy=sqlite_policy)
    revisions: set[date] = set()
    for year, month in RouteHistoryMonths(start, end):
        if (year, month) not in baseline_months or (year, month) not in current_months:
            raise HistorySnapshotReadError("history snapshot comparison month is missing")
        month_start = max(start, date(year, month, 1))
        month_end = min(end, date(year, month, month_calendar.monthrange(year, month)[1]))
        baseline_reference = baseline_months[(year, month)]
        physical_reference = current_months[(year, month)]
        if month_start > month_end or baseline_reference == physical_reference:
            continue
        revisions.update(
            history.revised_dates(
                month_start,
                month_end,
                HistoryPartitionRevisionComparison(
                    physical_reference,
                    baseline.sequence,
                    current_snapshot.sequence,
                ),
            )
        )
    return tuple(sorted(revisions))


def _current_bundle(
    training_root: Path,
    profile: TrainedProfileContract,
    strategy: Strategy,
) -> tuple[PublishedHeadBundle | None, bool]:
    try:
        return next(
            item for item in InspectPublishedProfileBundles(training_root, profile) if item.strategy is strategy
        ), False
    except FileNotFoundError:
        return None, False
    except (OSError, ProfilePublicationBusyError, TypeError, ValueError):
        return None, True


def _mature_label_cutoff(
    calendar_dates: tuple[date, ...],
    data_cutoff: date,
    profile: TrainedProfileContract,
    strategy: Strategy,
) -> date | None:
    contract = profile.head_for_strategy(strategy)
    positions = {day: position for position, day in enumerate(calendar_dates)}
    position = positions.get(data_cutoff)
    if position is None or position < contract.maturity_sessions:
        return None
    return calendar_dates[position - contract.maturity_sessions]


def _baseline_industry_hash(
    query: HistoryTrainingDueQuery,
    history: HistoryPublishedControlState,
    bundle: PublishedHeadBundle | None,
    control: HistoryControlIndex,
) -> str | None:
    if bundle is None:
        return None
    baseline_universe = history.universe if bundle.price_snapshot_hash == history.snapshot.content_hash else None
    if baseline_universe is None:
        try:
            state = control.load_state()
        except HistoryControlError:
            return None
        baseline = next((item for item in state.snapshots if item.content_hash == bundle.price_snapshot_hash), None)
        if baseline is not None:
            baseline_universe = next((item for item in state.universes if item.content_hash == baseline.universe_hash), None)
    if baseline_universe is None:
        return None
    return query.industry_snapshot.project(tuple(item.code for item in baseline_universe.securities)).content_hash


def _metadata_due(
    query: HistoryTrainingDueQuery,
    history: HistoryPublishedControlState,
    bundle: PublishedHeadBundle | None,
    *,
    baseline_industry_hash: str | None,
    invalid: bool,
) -> TrainingDueState | None:
    """Resolve known changes without comparing any price partition rows."""
    industry = query.industry_snapshot.project(tuple(item.code for item in history.universe.securities))
    same_price = bundle is None or bundle.price_snapshot_hash == history.snapshot.content_hash
    if bundle is not None and baseline_industry_hash is None:
        return None
    industry_revision = bundle is not None and baseline_industry_hash is not None and (
        BuildTrainingInputHash(bundle.price_snapshot_hash, baseline_industry_hash) != bundle.training_input_hash
    )
    contract_changed = bundle is not None and bundle.training_contract_hash != query.expected_training_contract_hash
    if not same_price and not industry_revision and not contract_changed:
        return None
    current_cutoff = _mature_label_cutoff(history.calendar.open_dates, history.snapshot.data_cutoff, query.profile, query.strategy)
    identity = _due_identity(
        query,
        BuildTrainingInputHash(history.snapshot.content_hash, industry.content_hash),
        bundle.metadata_hash if bundle else None,
        invalid=invalid,
        baseline_industry_hash=baseline_industry_hash,
    )
    if not invalid:
        identity += ":" + CanonicalResearchHash((True, (), current_cutoff))[:16]
    return CalculateTrainingDue(TrainingDueRequest(
        due_identity=identity,
        baseline_label_cutoff=bundle.label_cutoff if bundle else None,
        current_label_cutoff=current_cutoff,
        calendar_dates=history.calendar.open_dates,
        input_revision=industry_revision,
        observed_at=query.observed_at,
        data_complete=current_cutoff is not None,
        training_contract_changed=contract_changed or invalid,
    ))


def EvaluateAllHistoryTrainingDue(
    history_root: Path,
    training_root: Path,
    observed_at: datetime,
    *,
    maintenance_path: Path,
    load_expectation: Callable[[TrainedProfileContract, datetime], HistoryTrainingExpectation],
    selected_profile: TrainedProfileContract | None = None, sqlite_policy: SQLiteIoPolicy,
    persist: bool = True,
) -> tuple[HeadTrainingStatus, ...]:
    results: list[HeadTrainingStatus] = []
    profiles = (selected_profile,) if selected_profile is not None else (
        ResearchCloseReturnProfile("v2"), ResearchCloseReturnProfile("v3"),
    )
    for profile in profiles:
        heads, failure = _inspect_profile(training_root, profile)
        try:
            expectation = load_expectation(profile, observed_at)
        except (OSError, RuntimeError, TypeError, ValueError, ImportError):
            expectation = None
        for strategy in (head.strategy for head in profile.heads):
            bundle = next((item for item in heads if item.strategy is strategy), None)
            due = (
                EvaluateHistoryTrainingDue(
                    HistoryTrainingDueQuery(
                        history_root,
                        training_root / profile.output_directory,
                        observed_at,
                        profile,
                        strategy,
                        maintenance_path=maintenance_path,
                        industry_snapshot=expectation.industry_snapshot,
                        expected_training_contract_hash=expectation.contract_hash(strategy),
                        persist=persist,
                        inspected=heads,
                        inspected_invalid=failure not in (None, "missing"),
                    ), sqlite_policy=sqlite_policy
                )
                if failure != "publication_busy" and expectation is not None
                else None
            )
            results.append(
                HeadTrainingStatus(
                    profile.profile_id,
                    strategy,
                    _publication_identity(profile, bundle) if bundle else None,
                    due.state if due else None,
                    failure if failure == "publication_busy"
                    else "training_inputs_unavailable" if expectation is None else failure,
                )
            )
    return tuple(results)


class PublishedTrainingState:
    """In-memory maintenance observations; explicit refresh never replaces loaded models."""

    def __init__(
        self,
        history_root: Path,
        training_root: Path,
        loaded: tuple[ModelPublicationIdentity, ...],
        *,
        maintenance_path: Path,
        owned_profile: ScoringProfileId,
        load_expectation: Callable[[TrainedProfileContract, datetime], HistoryTrainingExpectation],
        wall_clock: Callable[[], datetime], sqlite_policy: SQLiteIoPolicy,
        metadata_cache: BoundedCache[object] | None = None,
        d25_only: bool = False,
        prediction_targets: PredictionTargets | None = None,
        tomorrow_settings: TomorrowFitSettings | None = None,
        startup_inspections: StartupProfileInspections | None = None,
    ) -> None:
        if prediction_targets is not None and not d25_only:
            raise ValueError("training_publication_requires_current_scoring_targets")
        if (prediction_targets is None) != (tomorrow_settings is None) or (
            tomorrow_settings is not None and tomorrow_settings.profile != owned_profile
        ):
            raise ValueError("training_publication_tomorrow_settings_mismatch")
        self._sqlite_policy = sqlite_policy
        self._metadata_cache = metadata_cache
        self._history_root = history_root
        self._training_root = training_root
        self._maintenance_path = maintenance_path
        self._loaded = loaded
        self._owned_profile = owned_profile
        self._strategies = (Strategy.D25,) if d25_only else (Strategy.TOMORROW, Strategy.D25)
        self._targets = prediction_targets
        self._tomorrow_contract = TomorrowTrainingContract.from_settings(tomorrow_settings) if tomorrow_settings is not None else None
        self._inspect = _inspect_profile if startup_inspections is None else partial(
            _inspect_profile, startup_inspections=startup_inspections,
        )
        self._observed_d25_targets: dict[ScoringProfileId, tuple[str, PredictionTarget]] = {}
        self._tomorrow_target = prediction_targets.for_profile(owned_profile, Strategy.TOMORROW) if prediction_targets else None
        self._load_expectation = load_expectation
        self._clock = wall_clock
        self._lock = threading.Lock()
        self._initialization_lock = threading.Lock()
        self._initialized = False
        profile_ids: tuple[ScoringProfileId, ...] = (
            "v2", "v3", *(("v5",) if owned_profile == "v5" else ()), *(("v1",) if owned_profile == "v1" else ())
        )
        self._status = tuple(
            HeadTrainingStatus(
                profile_id,
                strategy,
                None,
                None,
                "training_not_initialized",
                next((item for item in loaded if item.profile_id == profile_id and item.strategy is strategy), None),
                profile_id == owned_profile,
                "publication_not_observed",
            )
            for profile_id in profile_ids
            for strategy in self._strategies
        ) + ((self._tomorrow_status(None, "publication_not_observed"),) if self._tomorrow_target is not None else ())

    def initialize(self, cancel_requested: Callable[[], bool] | None = None) -> None:
        cancelled = cancel_requested if cancel_requested is not None else lambda: False
        if cancelled():
            return
        with self._initialization_lock:
            if self._initialized or cancelled():
                return
            self._initialize(cancelled)
            if not cancelled():
                self._initialized = True

    def refresh(self) -> None:
        """Refresh outside status reads and scoring; keep startup-loaded model identities."""
        with self._initialization_lock:
            self._initialize(lambda: False)
            self._initialized = True

    def _initialize(self, cancelled: Callable[[], bool]) -> None:
        if cancelled():
            return
        control = HistoryControlIndex(self._history_root / "catalog.sqlite3", sqlite_policy=self._sqlite_policy)
        try:
            history = control.load_published_state()
        except HistoryControlError:
            history = None
        observed_at = self._clock()
        results: list[HeadTrainingStatus] = []
        for profile in self._profiles():
            if cancelled():
                return
            heads, failure = self._inspect(self._training_root, profile)
            declared: tuple[ModelPublicationIdentity, ...] | None = None
            publication_failure = None
            if self._targets is not None and failure is None:
                declared, publication_failure = self._read_publications(profile, cancelled)
            if cancelled():
                return
            try:
                expectation = self._load_expectation(profile, observed_at)
            except (OSError, RuntimeError, TypeError, ValueError, ImportError):
                expectation = None
            for strategy in self._strategies:
                if cancelled():
                    return
                bundle = next((item for item in heads if item.strategy is strategy), None)
                due = None
                if history is not None and failure != "publication_busy" and expectation is not None:
                    query = HistoryTrainingDueQuery(
                        self._history_root,
                        self._training_root / profile.output_directory,
                        observed_at,
                        profile,
                        strategy,
                        maintenance_path=self._maintenance_path,
                        industry_snapshot=expectation.industry_snapshot,
                        expected_training_contract_hash=expectation.contract_hash(strategy),
                        persist=False,
                        inspected=heads,
                        inspected_invalid=failure not in (None, "missing"),
                    )
                    industry = expectation.industry_snapshot.project(tuple(item.code for item in history.universe.securities))
                    baseline_industry_hash = _baseline_industry_hash(query, history, bundle, control)
                    if cancelled():
                        return
                    identity = _due_identity(
                        query,
                        BuildTrainingInputHash(history.snapshot.content_hash, industry.content_hash),
                        bundle.metadata_hash if bundle else None,
                        invalid=failure not in (None, "missing"),
                        baseline_industry_hash=baseline_industry_hash,
                    )
                    if cancelled():
                        return
                    try:
                        due = TrainingMaintenanceIndex(self._maintenance_path, sqlite_policy=self._sqlite_policy).read_due_state(
                            identity, latest=True
                        )
                    except TrainingMaintenanceError:
                        due = None
                    if due is None:
                        try:
                            due = _metadata_due(
                                query, history, bundle, baseline_industry_hash=baseline_industry_hash,
                                invalid=failure not in (None, "missing"),
                            )
                        except (OSError, ValueError):
                            due = None
                loaded = next(
                    (
                        item
                        for item in self._loaded
                        if item.profile_id == profile.profile_id and item.strategy is strategy
                    ),
                    None,
                )
                disk = (
                    next((item for item in declared if item.strategy is strategy and item.probability_ready), None)
                    if declared is not None else _publication_identity(profile, bundle) if bundle else None
                )
                results.append(
                    HeadTrainingStatus(
                        profile.profile_id,
                        strategy,
                        disk,
                        due,
                        failure if failure == "publication_busy"
                        else "training_inputs_unavailable" if expectation is None
                        else failure or ("training_due_unavailable" if due is None else None),
                        loaded,
                        profile.profile_id == self._owned_profile,
                        publication_failure,
                    )
                )
        if self._owned_profile == "v1":
            identities, failure = self._v1_publications(cancelled)
            results.extend(
                HeadTrainingStatus(
                    "v1",
                    strategy,
                    next((item for item in identities if item.strategy is strategy and (
                        self._tomorrow_target is None or item.probability_ready
                    )), None),
                    None,
                    "training_cadence_unsupported",
                    next((item for item in self._loaded if item.profile_id == "v1" and item.strategy is strategy), None),
                    True,
                    failure,
                )
                for strategy in self._strategies
            )
        if self._tomorrow_target is not None and not cancelled():
            tomorrow_identity, failure = self._read_tomorrow(cancelled)
            results.append(self._tomorrow_status(tomorrow_identity, failure))
        if not cancelled():
            results = [self._with_attempt(item) for item in results]
            with self._lock:
                self._status = tuple(results)

    def _with_attempt(self, item: HeadTrainingStatus) -> HeadTrainingStatus:
        if not item.owned:
            return item
        try:
            attempt = ReadTrainingAttempt(self._training_root, item.profile_id, item.strategy)
        except (ValueError, OSError):
            attempt = None
        return replace(item, latest_attempt=attempt)

    def _profiles(self) -> tuple[TrainedProfileContract, ...]:
        profiles: tuple[ScoringProfileId, ...] = ("v2", "v3", "v5") if self._owned_profile == "v5" else ("v2", "v3")
        contract = StandardD25Profile if self._strategies == (Strategy.D25,) else ResearchCloseReturnProfile
        return tuple(contract(profile) for profile in profiles)

    def _v1_publications(
        self, cancelled: Callable[[], bool]
    ) -> tuple[tuple[ModelPublicationIdentity, ...], str | None]:
        from trader.training.infra.d25.v1.models import ReadV1PublicationIdentities

        try:
            identities = ReadV1PublicationIdentities(
                self._training_root, cancel_requested=cancelled, strategies=self._strategies,
            )
        except FileNotFoundError as exc:
            return (), None if self._targets is not None else f"model_observation:{type(exc).__name__}"
        except (OSError, RuntimeError, TypeError, ValueError) as exc:
            return (), f"model_observation:{type(exc).__name__}"
        return self._check_d25_target("v1", identities, cancelled)

    def observe_publication(self, cancelled: Callable[[], bool]) -> None:
        """Read publication metadata only; never replace predictors or recompute samples."""
        if cancelled() or not self._initialization_lock.acquire(blocking=False):
            return
        try:
            for profile in self._profiles():
                if cancelled():
                    return
                identities, failure = self._read_publications(profile, cancelled)
                self._record_publication_observation(profile.profile_id, identities, failure, cancelled)
            if self._owned_profile == "v1" and not cancelled():
                identities, failure = self._v1_publications(cancelled)
                self._record_publication_observation("v1", identities, failure, cancelled)
            if self._tomorrow_target is not None and not cancelled():
                identity, failure = self._read_tomorrow(cancelled)
                if not cancelled():
                    with self._lock:
                        self._status = tuple(
                            self._tomorrow_status(
                                identity if failure in {None, TomorrowTrainingContractMismatch.reason} else item.disk, failure,
                            )
                            if item.strategy is Strategy.TOMORROW and item.owned else item for item in self._status
                        )
            if not cancelled():
                with self._lock:
                    current = self._status
                updated = tuple(self._with_attempt(item) for item in current)
                with self._lock:
                    self._status = updated
        finally:
            self._initialization_lock.release()

    def _read_publications(
        self, profile: TrainedProfileContract, cancelled: Callable[[], bool],
    ) -> tuple[tuple[ModelPublicationIdentity, ...], str | None]:
        try:
            identities = ReadPublishedProfileIdentities(
                self._training_root / profile.output_directory,
                profile,
                cancel_requested=cancelled,
                metadata_cache=self._metadata_cache,
                observed_at=self._clock(),
            )
        except FileNotFoundError as exc:
            return (), None if self._targets is not None else f"model_observation:{type(exc).__name__}"
        except (OSError, RuntimeError, TypeError, ValueError) as exc:
            return (), f"model_observation:{type(exc).__name__}"
        return self._check_d25_target(profile.profile_id, identities, cancelled)

    def _check_d25_target(
        self, profile: ScoringProfileId, identities: tuple[ModelPublicationIdentity, ...], cancelled: Callable[[], bool],
    ) -> tuple[tuple[ModelPublicationIdentity, ...], str | None]:
        if self._targets is None:
            return identities, None
        identity = next((item for item in identities if item.strategy is Strategy.D25), None)
        if identity is None or not identity.probability_ready:
            return identities, None
        known = self._observed_d25_targets.get(profile)
        if known is None or known[0] != identity.metadata_hash:
            root = self._training_root / profile
            try:
                with ProfilePublicationLock(root, 1.0, cancel_requested=cancelled):
                    directory = root / Strategy.D25.value
                    if root.is_symlink() or directory.is_symlink():
                        raise ValueError("d25_probability_directory_invalid")
                    metadata = ReadD25MetadataDocument(directory / "metadata.json")
                    event = metadata.probability_publication
                    if metadata.content_hash != identity.metadata_hash or event is None or event.model_hash != identity.probability_hash:
                        raise ValueError("d25_publication_changed_during_observation")
                    known = identity.metadata_hash, event.target
                    self._observed_d25_targets[profile] = known
            except (OSError, RuntimeError, TypeError, ValueError) as exc:
                return (), f"model_observation:{type(exc).__name__}"
        if known[1] != self._targets.for_profile(profile, Strategy.D25):
            return (), D25_PROBABILITY_TARGET_MISMATCH
        return identities, None

    def _read_tomorrow(self, cancelled: Callable[[], bool]) -> tuple[ModelPublicationIdentity | None, str | None]:
        target = self._tomorrow_target
        contract = self._tomorrow_contract
        assert target is not None and contract is not None
        try:
            return ReadTomorrowPublicationIdentity(
                self._training_root, contract, target, cancel_requested=cancelled,
            ), None
        except TomorrowTrainingContractMismatch:
            return None, TomorrowTrainingContractMismatch.reason
        except ProfilePublicationBusyError:
            return None, "publication_busy"
        except (OSError, RuntimeError, TypeError, ValueError) as exc:
            return None, f"model_observation:{type(exc).__name__}"

    def _tomorrow_status(
        self, identity: ModelPublicationIdentity | None, failure: str | None,
    ) -> HeadTrainingStatus:
        loaded = next((item for item in self._loaded if (
            item.profile_id == self._owned_profile and item.strategy is Strategy.TOMORROW
        )), None)
        return HeadTrainingStatus(
            self._owned_profile, Strategy.TOMORROW, identity, None,
            None if identity is not None else "tomorrow_probability_model_unavailable",
            loaded, True, failure,
        )

    def _record_publication_observation(
        self,
        profile_id: ScoringProfileId,
        identities: tuple[ModelPublicationIdentity, ...],
        failure: str | None,
        cancelled: Callable[[], bool],
    ) -> None:
        if cancelled():
            return
        with self._lock:
            self._status = tuple(
                replace(
                    item,
                    disk=next((identity for identity in identities if identity.strategy is item.strategy and (
                        self._tomorrow_target is None or identity.probability_ready
                    )), None)
                    if failure in {None, D25_PROBABILITY_TARGET_MISMATCH} else item.disk,
                    publication_observation_failure=failure,
                )
                if item.profile_id == profile_id and item.strategy in self._strategies else item
                for item in self._status
            )

    def status(self) -> tuple[HeadTrainingStatus, ...]:
        with self._lock:
            return self._status


def _publication_identity(profile: TrainedProfileContract, bundle: PublishedHeadBundle) -> ModelPublicationIdentity:
    return ModelPublicationIdentity(
        profile.profile_id,
        bundle.strategy,
        bundle.model_hash,
        bundle.metadata_hash,
        bundle.label_cutoff,
        bundle.training_input_hash,
        bundle.training_run_hash,
    )


def _inspect_profile(
    training_root: Path, profile: TrainedProfileContract, *, startup_inspections: StartupProfileInspections | None = None,
) -> tuple[tuple[PublishedHeadBundle, ...], str | None]:
    try:
        if startup_inspections is not None:
            return startup_inspections.inspect(training_root / profile.output_directory, profile), None
        return InspectPublishedProfileBundles(training_root / profile.output_directory, profile), None
    except FileNotFoundError:
        return (), "missing"
    except ProfilePublicationBusyError:
        return (), "publication_busy"
    except ModelBundleIntegrityError:
        return (), "integrity_conflict"
    except ModelBundleContractError:
        return (), "contract_conflict"
    except (OSError, TypeError, ValueError):
        return (), "corrupt"


__all__ = [
    "HistoryTrainingDueEvaluation",
    "HistoryTrainingDueQuery",
    "EvaluateHistoryTrainingDue",
    "EvaluateAllHistoryTrainingDue",
    "PublishedTrainingState",
]
