"""Fit next-close return classes and evaluate held-out diagnostic predictions."""

from __future__ import annotations

import logging
import math
from collections import deque
from collections.abc import Callable, Generator, Iterable
from contextlib import closing
from dataclasses import dataclass, field, replace
from datetime import date, datetime
from decimal import Decimal
from functools import partial
from importlib.util import find_spec
from itertools import groupby
from pathlib import Path
from typing import Literal, Protocol, TypeAlias

import lightgbm as lgb
import numpy as np
from numpy.typing import NDArray

from trader.download.domain.history_revision import HistoryTrainingRow
from trader.download.infra.history_snapshot_inspection import (
    HistorySnapshotInspectionError,
    LoadPublishedHistorySnapshot,
    PublishedHistoryLoaderPort,
    PublishedHistorySnapshot,
)
from trader.download.infra.history_snapshot_reader import HistorySnapshotReader, HistorySnapshotReadError
from trader.infra.serialization.canonical import ContentHash
from trader.infra.sqlite_policy import SQLiteIoPolicy
from trader.recommendation.domain.market.models import Board
from trader.recommendation.domain.market.tomorrow_probability import (
    TOMORROW_FEATURE_NAMES,
    BuildTomorrowFeatures,
    BuildTomorrowSequenceFeatures,
)
from trader.recommendation.domain.market.v3.tomorrow_features import V3_PRIOR_SESSIONS
from trader.recommendation.domain.market.v5.features import (
    SEQUENCE_STEPS,
    CalculatePriceVolumeStep,
    PriceVolumePoint,
)
from trader.recommendation.domain.outcomes.prediction_target import (
    EvaluateReturnClass,
    PredictionTarget,
    PredictionTargets,
)
from trader.recommendation.domain.publication.models import Strategy
from trader.recommendation.domain.scoring.profile_identity import (
    TOMORROW_PROBABILITY_SCORE_SCALE,
    ScoringProfileId,
    TomorrowScoreScale,
)
from trader.training.application.resources import TrainingMemoryAdmissionPort
from trader.training.application.training_progress import (
    TrainingAlignmentProgress,
    TrainingFitDetail,
    TrainingProgress,
    TrainingProgressState,
    TrainingSampleProgress,
    TrainingStage,
    TrainingValidationProgress,
)
from trader.training.domain.probability_calibration import ProbabilityCalibration
from trader.training.domain.tomorrow_probability import (
    TomorrowDiagnosticAssessment,
    TomorrowEpochAssessment,
    TomorrowProbabilityProfileResult,
    TomorrowProbabilityTrainingResult,
    TomorrowWindow,
    TomorrowWindowShortfall,
)
from trader.training.domain.v1.learned_rank import V1TrainingSettings
from trader.training.infra.cpu_admission import TrainingCpuBudget
from trader.training.infra.fitting_settings import LightGBMFittingParameters
from trader.training.infra.history.aligned_training_rows import AlignmentReadDates, AlignTrainingFacts
from trader.training.infra.memory_admission import TrainingMemoryRequestExceedsBudget
from trader.training.infra.model_bundles.profile_publication import (
    ProfilePublicationBusyError,
    RequireStrategyPublicationReady,
)
from trader.training.infra.probability_calibration import CalibratedOutcomes, ClassMetrics, FitOutcomeCalibration
from trader.training.infra.ranking import DailyRankRows
from trader.training.infra.tomorrow.dates import PRODUCTION_CALIBRATION_DAYS, TomorrowDateWindows, TomorrowWindows
from trader.training.infra.tomorrow.probability_model import (
    LoadTomorrowProbabilityModel,
    PublishTomorrowProbabilityModel,
    RecoverTomorrowProbabilityModel,
    TomorrowProbabilityModel,
)
from trader.training.infra.tomorrow.settings import LoadTomorrowFitSettings, TomorrowFitSettings
from trader.training.infra.tomorrow.tree import TomorrowTreeScores
from trader.training.infra.tomorrow.v1.model import FitTomorrowLogistic, LogisticTomorrowModel, TomorrowLogisticScores
from trader.training.infra.tomorrow.v2.model import FitTomorrowClassifier
from trader.training.infra.tomorrow.v3.model import V3_FEATURE_NAMES, FitTomorrowRanker
from trader.training.infra.tomorrow.v3.samples import V3SampleHistory
from trader.training.infra.tomorrow.v5.model import FitTomorrowTra, TomorrowTraModel
from trader.training.infra.tomorrow.v5.samples import (
    AppendTomorrowSequencePoints,
    CompletedTomorrowSequence,
    TomorrowSequenceRows,
    TomorrowSequenceStore,
)
from trader.training.infra.tra.settings import TraFittingParameters

_BOARD_SEATS = 4
_SEATS = 6
_BOARDS = ("main", "chinext", "star")
_FloatArray: TypeAlias = NDArray[np.float64]
_IntArray: TypeAlias = NDArray[np.int64]
_Features: TypeAlias = np.ndarray | TomorrowSequenceRows
_ProfileProgress = Callable[[ScoringProfileId, TrainingProgress], None]


@dataclass(slots=True)
class _Progress:
    notify: Callable[[TrainingProgress], None] | None
    latest: TrainingProgress | None = None

    def publish(self, event: TrainingProgress) -> None:
        self.latest = event
        if self.notify is not None:
            self.notify(event)

    def stage(
        self, stage: TrainingStage, state: TrainingProgressState, *, validation_rows: int | None = None,
    ) -> None:
        self.publish(TrainingProgress(
            stage, state, int(state == "completed"), 1, strategy=Strategy.TOMORROW,
            validation=(
                TrainingValidationProgress(validation_rows if state == "completed" else 0, validation_rows)
                if validation_rows is not None else None
            ),
        ))

    def fail(self) -> None:
        if self.latest is not None and self.latest.state in {"started", "running"}:
            self.publish(replace(self.latest, state="failed"))


@dataclass(frozen=True, slots=True)
class _Samples:
    features: _Features
    labels: _FloatArray
    codes: _IntArray
    boards: _IntArray
    offsets: tuple[int, ...]
    pending_offsets: tuple[int, ...]
    missing_offsets: tuple[int, ...]
    returns: _FloatArray | None

    def rows(self, start_day: int, end_day: int) -> slice:
        return slice(self.offsets[start_day], self.offsets[end_day])

    def select(self, section: slice, observed: np.ndarray | None = None) -> _Features:
        if isinstance(self.features, TomorrowSequenceRows):
            return self.features.select(section, observed)
        selected = self.features[section]
        return selected[observed] if observed is not None else selected


@dataclass(frozen=True, slots=True)
class _PendingFit:
    target: PredictionTarget
    settings: TomorrowFitSettings
    dates: TomorrowDateWindows
    source_cutoff: date
    clock: Callable[[], datetime]

    @property
    def profile(self) -> ScoringProfileId:
        return self.settings.profile


@dataclass(slots=True)
class TomorrowHistoryReads:
    scans: int = 0
    rows: int = 0


@dataclass(frozen=True, slots=True)
class TomorrowHistoryInput:
    """A price-only input pinned by the selected training operation's history lock."""

    state: PublishedHistorySnapshot
    reader: HistorySnapshotReader
    reads: TomorrowHistoryReads = field(default_factory=TomorrowHistoryReads)

    @property
    def snapshot_hash(self) -> str:
        return self.state.snapshot.content_hash

    @property
    def source_cutoff(self) -> date:
        return self.state.snapshot.data_cutoff

    @property
    def open_dates(self) -> tuple[date, ...]:
        return self.state.calendar.open_dates

    @property
    def universe_count(self) -> int:
        return len(self.state.universe.securities)

    @property
    def listing_intervals(self) -> tuple[tuple[str, date, date | None], ...]:
        return tuple((security.code, security.listed_on, security.delisted_on) for security in self.state.universe.securities)

    def iter_training_rows(self, dates: tuple[date, ...]) -> Generator[HistoryTrainingRow, None, None]:
        self.reads.scans += 1
        with closing(self.reader.iter_training_rows(
            self.state.snapshot, dates, tuple(item.code for item in self.state.universe.securities),
            industry_snapshot=None,
        )) as rows:
            for row in rows:
                self.reads.rows += 1
                yield row


def OpenTomorrowHistoryInput(
    root: Path, *, sqlite_policy: SQLiteIoPolicy, load_snapshot: PublishedHistoryLoaderPort = LoadPublishedHistorySnapshot,
    prefetch_training_file: Callable[[Path], None] | None = None,
) -> TomorrowHistoryInput:
    try:
        state = load_snapshot(root, sqlite_policy=sqlite_policy)
    except HistorySnapshotInspectionError as exc:
        raise RuntimeError("history_manifest_unavailable") from exc
    return TomorrowHistoryInput(state, HistorySnapshotReader(
        root, sqlite_policy=sqlite_policy, prefetch_training_file=prefetch_training_file,
    ))


class TomorrowTrainerPort(Protocol):
    def __call__(
        self,
        history: TomorrowHistoryInput,
        model_root: Path,
        *,
        profiles: tuple[ScoringProfileId, ...],
        prediction_targets: PredictionTargets,
        project_root: Path,
        cancelled: Callable[[], bool],
        cpu_budget: TrainingCpuBudget,
        memory: TrainingMemoryAdmissionPort,
        clock: Callable[[], datetime],
        progress: _ProfileProgress | None = None,
    ) -> tuple[TomorrowProbabilityProfileResult, ...]: ...


def TrainTomorrowProbability(
    history: TomorrowHistoryInput,
    model_root: Path,
    *,
    reuse_sequence_steps: bool = False,
    profiles: tuple[ScoringProfileId, ...],
    prediction_targets: PredictionTargets,
    project_root: Path,
    cancelled: Callable[[], bool],
    cpu_budget: TrainingCpuBudget,
    memory: TrainingMemoryAdmissionPort,
    clock: Callable[[], datetime],
    progress: _ProfileProgress | None = None,
) -> tuple[TomorrowProbabilityProfileResult, ...]:
    def check() -> None:
        if cancelled():
            raise InterruptedError("tomorrow_probability_training_cancelled")

    results: dict[ScoringProfileId, TomorrowProbabilityProfileResult] = {}
    pending: dict[tuple[PredictionTarget, bool], list[_PendingFit]] = {}
    reporters = {profile: _Progress(partial(progress, profile) if progress is not None else None) for profile in profiles}
    for profile in profiles:
        check()
        reporter = reporters[profile]
        reporter.stage("training_preparation", "started")
        target = prediction_targets.for_profile(profile, Strategy.TOMORROW)
        try:
            RecoverTomorrowProbabilityModel(model_root, profile, project_root=project_root)
        except (OSError, RuntimeError, ValueError) as exc:
            results[profile] = TomorrowProbabilityProfileResult(target, profile, _training_failure(history.snapshot_hash, exc))
            reporter.fail()
            continue
        try:
            current = LoadTomorrowProbabilityModel(model_root, profile, target, project_root=project_root)
        except (OSError, RuntimeError, ValueError):
            current = None
        if (
            current is not None and current.model.history_snapshot_hash == history.snapshot_hash
            and current.model.source_cutoff == history.source_cutoff
            and current.model.training_calendar == history.open_dates[-len(current.model.training_calendar):]
        ):
            result = TomorrowProbabilityTrainingResult(
                history.snapshot_hash, current.identity, current.model.algorithm, diagnostic=current.model.diagnostic,
                fitting_dates=current.model.fitting_dates, early_stopping_dates=current.model.early_stopping_dates,
                calibration_dates=current.model.calibration_dates, reused=True,
                calibration_evidence=current.model.calibration_evidence,
                trained_at=current.model.trained_at, source_cutoff=current.model.source_cutoff,
            )
            results[profile] = TomorrowProbabilityProfileResult(target, profile, result)
            reporter.stage("training_preparation", "completed")
            reporter.stage("model_reuse", "completed")
        elif profile == "v5" and find_spec("torch") is None:
            results[profile] = TomorrowProbabilityProfileResult(
                target, profile, _failed(history.snapshot_hash, "tomorrow_v5_tensor_dependency_unavailable"),
            )
            reporter.fail()
        else:
            try:
                RequireStrategyPublicationReady(model_root / profile, Strategy.TOMORROW)
                settings = LoadTomorrowFitSettings(project_root, profile)
                request = _PendingFit(target, settings, TomorrowWindows(settings), history.source_cutoff, clock)
            except (OSError, ValueError, ProfilePublicationBusyError) as exc:
                result = _training_failure(history.snapshot_hash, exc)
                results[profile] = TomorrowProbabilityProfileResult(target, profile, result)
                reporter.fail()
            else:
                warmup = SEQUENCE_STEPS + 1 if profile == "v5" else 0
                if profile == "v3":
                    warmup = V3_PRIOR_SESSIONS
                days = request.dates.fitting + request.dates.reserve
                if len(history.open_dates) < days + warmup + 1:
                    result = replace(
                        _failed(history.snapshot_hash, "tomorrow_insufficient_training_dates"),
                        window_shortfall=TomorrowWindowShortfall("source_calendar", days + warmup + 1, len(history.open_dates)),
                    )
                else:
                    pending.setdefault((target, profile == "v5"), []).append(request)
                    continue
                results[profile] = TomorrowProbabilityProfileResult(target, profile, result)
                reporter.fail()

    for requests in pending.values():
        group_reporters = tuple(reporters[item.profile] for item in requests)
        for head in _train_sample_group(
            history, model_root, tuple(requests), cpu_budget, memory, check, group_reporters, reuse_sequence_steps,
        ):
            results[head.profile] = head
    return tuple(results[profile] for profile in profiles)


def _sample_bytes(cap: int, warmup: int, universe_count: int, *, rank: bool = False) -> int:
    if rank:
        return cap * (5 * len(V3_FEATURE_NAMES) + 15) * 8 + universe_count * 4096
    if warmup:
        storage = TomorrowSequenceStore.storage_bytes(cap, universe_count)
        # Labels, returns, codes, boards, observed auxiliary/index copies and masks.
        # Reserve the same native runtime allowance as D25 plus the rolling bar history.
        return storage + 96 * cap + warmup * universe_count * 160 + 512 * 1024**2
    return max(1, cap * (5 * len(TOMORROW_FEATURE_NAMES) + 15) * 8)


def _train_sample_group(
    history: TomorrowHistoryInput, model_root: Path, requests: tuple[_PendingFit, ...],
    cpu_budget: TrainingCpuBudget, memory: TrainingMemoryAdmissionPort, check: Callable[[], None],
    reporters: tuple[_Progress, ...], reuse_sequence_steps: bool,
) -> tuple[TomorrowProbabilityProfileResult, ...]:
    def publish_samples(event: TrainingProgress) -> None:
        for reporter in reporters:
            reporter.publish(event)

    target = requests[0].target
    sequence = requests[0].profile == "v5"
    rank = any(item.profile == "v3" for item in requests)
    warmup = SEQUENCE_STEPS + 1 if sequence else 0
    limit = max(item.dates.fitting + item.dates.reserve for item in requests)
    # A longer V1/V2 window can already contain some or all of the ranker's prior sessions.
    read_days = max(
        item.dates.fitting + item.dates.reserve + (V3_PRIOR_SESSIONS if item.profile == "v3" else warmup)
        for item in requests
    )
    calendar = history.open_dates[-(read_days + 1):]
    cap = limit * history.universe_count
    required_bytes = _sample_bytes(cap, warmup, history.universe_count, rank=rank)
    try:
        check()
        if not cap:
            raise ValueError("tomorrow_insufficient_training_dates")
        with (
            memory.reserve(max(1, required_bytes), check),
            cpu_budget.reserve(cpu_budget.native_threads, check),
            cpu_budget.native_runtime(),
        ):
            for reporter in reporters:
                reporter.stage("training_preparation", "completed")
            read_dates = tuple(sorted(AlignmentReadDates(history.open_dates, frozenset(calendar)))) if sequence else calendar
            with closing(history.iter_training_rows(read_dates)) as rows:
                samples = _collect_samples(
                    rows, calendar, cap, check, target, warmup=warmup, source_identity=history.snapshot_hash,
                    rank_prior=read_days - limit if rank else None,
                    alignment_calendar=read_dates, listing_intervals=history.listing_intervals if sequence else (),
                    reuse_sequence_steps=reuse_sequence_steps,
                    progress=publish_samples if any(reporter.notify is not None for reporter in reporters) else None,
                )
            base = samples
            if rank:
                assert isinstance(samples.features, np.ndarray)
                base = replace(samples, features=samples.features[:, :len(TOMORROW_FEATURE_NAMES)])
            return tuple(_fit_pending(
                item, samples if item.profile == "v3" else base, calendar[-limit - 1:-1],
                history.snapshot_hash, model_root, check,
                cpu_budget.native_threads, reporter,
            ) for item, reporter in zip(requests, reporters, strict=True))
    except TrainingMemoryRequestExceedsBudget as exc:
        smaller = []
        blocked = []
        for item, reporter in zip(requests, reporters, strict=True):
            cap = (item.dates.fitting + item.dates.reserve) * history.universe_count
            if _sample_bytes(cap, warmup, history.universe_count, rank=item.profile == "v3") <= exc.capacity_bytes:
                smaller.append((item, reporter))
            else:
                blocked.append(TomorrowProbabilityProfileResult(item.target, item.profile, _training_failure(history.snapshot_hash, exc)))
                reporter.fail()
        # A long six-column window and a shorter ten-column window may each
        # fit by themselves while their shared matrix exceeds the budget.
        for is_rank in (False, True):
            group = [(item, reporter) for item, reporter in smaller if (item.profile == "v3") == is_rank]
            if not group:
                continue
            blocked.extend(_train_sample_group(
                history, model_root, tuple(item for item, _ in group), cpu_budget, memory, check,
                tuple(reporter for _, reporter in group), reuse_sequence_steps,
            ))
        return tuple(blocked)
    except (OSError, ValueError, HistorySnapshotReadError, lgb.basic.LightGBMError, np.linalg.LinAlgError) as exc:
        result = _training_failure(history.snapshot_hash, exc)
        for reporter in reporters:
            reporter.fail()
        return tuple(TomorrowProbabilityProfileResult(item.target, item.profile, result) for item in requests)


def _training_failure(snapshot_hash: str, exc: Exception) -> TomorrowProbabilityTrainingResult:
    if isinstance(exc, InterruptedError):
        raise exc
    detail = str(exc)
    if detail.startswith("training_memory_request_exceeds_budget:"):
        reason = "tomorrow_probability_memory_budget_insufficient"
    elif isinstance(exc, ValueError) and (detail.startswith("tomorrow_") or detail == "invalid_probability_model_quality"):
        reason = detail
    else:
        reason = type(exc).__name__
    return replace(_failed(snapshot_hash, reason), window_shortfall=exc.shortfall if isinstance(exc, _IncompleteWindowError) else None)


def _failed(snapshot_hash: str, reason: str) -> TomorrowProbabilityTrainingResult:
    return TomorrowProbabilityTrainingResult(snapshot_hash, None, None, failure=reason)


def _label(
    current: HistoryTrainingRow, following: HistoryTrainingRow | None, target: PredictionTarget,
) -> int | None:
    left = current.point
    if following is None or left is None or left.raw_close_price is None:
        return None
    right = following.point
    if (
        right is None or following.cell_status != "complete"
        or left.qfq_close_price is None or right.qfq_close_price is None
        or left.qfq_reconstruction_anchor is not None or right.qfq_reconstruction_anchor is not None
    ):
        return None
    return EvaluateReturnClass(
        target, Decimal(str(left.qfq_close_price)), (Decimal(str(right.qfq_close_price)),),
        next_raw_reference=None if right.raw_preclose is None else Decimal(str(right.raw_preclose)),
        next_raw_close=None if right.raw_close_price is None else Decimal(str(right.raw_close_price)),
    )


def _input_days(
    rows: Iterable[HistoryTrainingRow], calendar: tuple[date, ...], start: date, sequence: bool,
    listing_intervals: tuple[tuple[str, date, date | None], ...], check: Callable[[], None],
    on_prefix_day: Callable[[date, int], None],
) -> Iterable[tuple[date, dict[str, HistoryTrainingRow], tuple[HistoryTrainingRow, ...]]]:
    if sequence:
        aligned = AlignTrainingFacts(rows, calendar, listing_intervals, start=start, on_prefix_day=on_prefix_day)
        for day, facts in groupby(aligned, key=lambda fact: fact.aligned.trade_date):
            check()
            source = {}
            points = []
            for fact in facts:
                if fact.source is not None:
                    source[fact.source.code] = fact.source
                points.append(fact.aligned)
            yield day, source, tuple(points)
    else:
        for day, stock_rows in groupby(rows, key=lambda row: row.trade_date):
            source = {}
            for row in stock_rows:
                if row.code in source:
                    raise ValueError("tomorrow_history_duplicate_stock_day")
                source[row.code] = row
            yield day, source, ()


def _collect_samples(
    rows: Iterable[HistoryTrainingRow],
    calendar: tuple[date, ...],
    cap: int,
    check: Callable[[], None],
    target: PredictionTarget,
    *,
    warmup: int = 0,
    rank_prior: int | None = None,
    reuse_sequence_steps: bool = False,
    source_identity: str = "",
    alignment_calendar: tuple[date, ...] | None = None,
    listing_intervals: tuple[tuple[str, date, date | None], ...] = (),
    progress: Callable[[TrainingProgress], None] | None = None,
) -> _Samples:
    def report(
        state: TrainingProgressState, phase: Literal["warmup", "generation"],
        alignment: TrainingAlignmentProgress | None = None,
    ) -> None:
        if progress is not None:
            sample_progress = TrainingSampleProgress(
                read_days, len(calendar), processed_rows, warmup_rows, phase, pending, alignment=alignment,
            )
            progress(TrainingProgress(
                "history_conversion", state, read_days, len(calendar), written,
                Strategy.TOMORROW, sample_progress=sample_progress,
            ))

    read_dates = alignment_calendar or calendar
    prefix_total = sum(day < calendar[0] for day in read_dates) if warmup and progress is not None else 0
    prefix_days = prefix_rows = 0

    def on_prefix_day(day: date, row_count: int) -> None:
        nonlocal prefix_days, prefix_rows
        check()
        if progress is not None:
            prefix_days += 1
            prefix_rows += row_count
            report("running", "warmup", TrainingAlignmentProgress(prefix_days, prefix_total, prefix_rows, day))

    read_days = processed_rows = warmup_rows = 0
    if rank_prior is not None and (warmup or not 0 <= rank_prior <= V3_PRIOR_SESSIONS):
        raise ValueError("tomorrow_rank_history_invalid")
    rank_history = V3SampleHistory() if rank_prior is not None else None
    prior_days = warmup if rank_prior is None else rank_prior
    written = pending = missing_features = 0
    report(
        "started", "warmup" if prior_days else "generation",
        TrainingAlignmentProgress(0, prefix_total, 0) if prefix_total else None,
    )
    columns = V3_FEATURE_NAMES if rank_history is not None else TOMORROW_FEATURE_NAMES
    features = (
        TomorrowSequenceStore(cap, len(calendar) - warmup - 1)
        if warmup else np.empty((cap, len(columns)), dtype=np.float64)
    )
    labels: _FloatArray = np.empty(cap, dtype=np.float64)
    returns = np.full(cap, np.nan, dtype=np.float64) if warmup else None
    codes: _IntArray = np.empty(cap, dtype=np.int64)
    boards: _IntArray = np.empty(cap, dtype=np.int64)
    grouped = iter(_input_days(rows, read_dates, calendar[0], bool(warmup), listing_intervals, check, on_prefix_day))
    group = next(grouped, None)
    previous: tuple[HistoryTrainingRow, ...] = ()
    previous_aligned: tuple[HistoryTrainingRow, ...] = ()
    rolling: dict[str, deque[PriceVolumePoint]] = {}
    reuse = reuse_sequence_steps and warmup == SEQUENCE_STEPS + 1
    last_window: dict[str, tuple[int, PriceVolumePoint]] = {}
    base_width = len(TOMORROW_FEATURE_NAMES)
    offsets = [0]
    pending_offsets = [0]
    missing_offsets = [0]
    for day_index, day in enumerate(calendar):
        check()
        current: dict[str, HistoryTrainingRow] = {}
        aligned_rows: tuple[HistoryTrainingRow, ...] = ()
        if group is not None and group[0] <= day:
            if group[0] != day:
                raise ValueError("tomorrow_history_stream_out_of_order")
            _, current, aligned_rows = group
            group = next(grouped, None)
        if day_index > prior_days:
            sequence_dates = calendar[day_index - warmup - 1:day_index - 1] if warmup else ()
            for row in previous:
                point = row.point
                if point is None or row.cell_status != "complete":
                    continue
                vector = BuildTomorrowFeatures(
                    point.raw_open, point.raw_high, point.raw_low, point.raw_close_price,
                    point.raw_volume, Board(row.board),
                )
                if vector is None:
                    missing_features += 1
                    continue
                if rank_history is not None:
                    vector += rank_history.signals(row.code, day_index - 1, point)
                points = rolling.get(row.code) if warmup else None
                prior = last_window.get(row.code) if reuse else None
                # One aligned point may be appended per stock and session. The prior
                # endpoint must still be the same object immediately before the new one.
                if prior is not None and not (
                    prior[0] == day_index - 1 and points is not None and len(points) == warmup
                    and points[-2] is prior[1] and points[-1].trade_date == sequence_dates[-1]
                    and points[-2].trade_date < points[-1].trade_date < row.trade_date
                ):
                    prior = None
                if warmup and prior is None:
                    sequence = CompletedTomorrowSequence(points, sequence_dates, row.code, source_identity)
                    vector = (
                        BuildTomorrowSequenceFeatures(vector, sequence, signal_date=row.trade_date)
                        if sequence is not None else None
                    )
                    if vector is None:
                        missing_features += 1
                        continue
                following = current.get(row.code)
                outcome = _label(row, following, target)
                if written >= cap:
                    raise ValueError("tomorrow_history_population_exceeds_manifest")
                if isinstance(features, TomorrowSequenceStore):
                    if prior is not None and points is not None:
                        values = CalculatePriceVolumeStep(points[-2], points[-1])
                        if not all(map(math.isfinite, values)):
                            raise ValueError("V5 sequence identity or dimensions are invalid")
                    else:
                        values = vector[base_width:]
                    features.append(written, row.code, day_index - warmup - 1, vector[:base_width], values)
                else:
                    features[written] = vector
                if reuse and points is not None:
                    last_window[row.code] = (day_index, points[-1])
                labels[written] = np.nan if outcome is None else outcome
                pending += int(outcome is None)
                if returns is not None and outcome is not None:
                    # Only V5 compares checkpoints. Use the same verified qfq endpoints as its class label.
                    if (
                        following is None or following.point is None or following.point.qfq_close_price is None
                        or point.qfq_close_price is None
                    ):
                        raise ValueError("tomorrow_return_evidence_missing")
                    returns[written] = following.point.qfq_close_price / point.qfq_close_price - 1
                codes[written] = int(row.code)
                boards[written] = _BOARDS.index(row.board)
                written += 1
            offsets.append(written)
            pending_offsets.append(pending)
            missing_offsets.append(missing_features)
        if warmup:
            AppendTomorrowSequencePoints(rolling, previous_aligned, warmup)
            previous_aligned = aligned_rows
        if rank_history is not None:
            rank_history.append(day_index - 1, previous)
        previous = tuple(current.values())
        if progress is not None:
            read_days += bool(current)
            processed_rows += len(current)
            if day_index < prior_days:
                warmup_rows += len(current)
            report("running", "warmup" if prior_days and day_index <= prior_days else "generation")
    if group is not None:
        raise ValueError("tomorrow_history_stream_out_of_range")
    report("completed", "warmup" if prior_days and len(calendar) <= prior_days + 1 else "generation")
    return _Samples(
        features.rows(written) if isinstance(features, TomorrowSequenceStore) else features[:written],
        labels[:written], codes[:written], boards[:written], tuple(offsets),
        tuple(pending_offsets), tuple(missing_offsets), returns[:written] if returns is not None else None,
    )


def _require_labels(labels: _FloatArray) -> None:
    if not all(np.any(labels == key) for key in (0, 1, 2)):
        raise ValueError("tomorrow_partition_requires_three_classes")


def _observed_rows(samples: _Samples, section: slice) -> tuple[_Features, _FloatArray]:
    labels = samples.labels[section]
    observed = np.isfinite(labels)
    return samples.select(section, observed), labels[observed]


def _dense(features: _Features) -> np.ndarray:
    if not isinstance(features, np.ndarray):
        raise ValueError("tomorrow_non_sequence_features_required")
    return features


def _seat_hits(
    scores: _FloatArray,
    samples: _Samples,
    start_day: int,
    end_day: int,
) -> tuple[int, int, int, float | None]:
    hits = seats = unsettled = 0
    returns: list[float] = []
    base = samples.offsets[start_day]
    for day in range(start_day, end_day):
        section = samples.rows(day, day + 1)
        assert isinstance(section.start, int) and isinstance(section.stop, int)
        day_scores = scores[section.start - base : section.stop - base]
        rank = np.lexsort((samples.codes[section], -day_scores))
        counts = [0] * len(_BOARDS)
        selected = 0
        for relative in rank:
            index = section.start + relative
            board = samples.boards[index]
            if counts[board] == _BOARD_SEATS:
                continue
            counts[board] += 1
            hits += int(samples.labels[index] == 2)
            unsettled += int(not math.isfinite(samples.labels[index]))
            if samples.returns is not None and math.isfinite(samples.returns[index]):
                returns.append(float(samples.returns[index]))
            selected += 1
            if selected == _SEATS:
                break
        seats += selected
    return hits, seats, unsettled, math.fsum(returns) / len(returns) if returns else None


@dataclass(frozen=True, slots=True)
class _FittedHead:
    scores: Callable[[_Features], _FloatArray]
    logistic: LogisticTomorrowModel | None = None
    tree: str | None = None
    tra: TomorrowTraModel | None = None
    checkpoints: tuple[tuple[int, Callable[[_Features], _FloatArray]], ...] = ()


def _rank_rows(samples: _Samples, start: int, end: int) -> DailyRankRows:
    features, labels = _observed_rows(samples, samples.rows(start, end))
    groups = tuple(
        count for day in range(start, end)
        if (count := int(np.isfinite(samples.labels[samples.rows(day, day + 1)]).sum())) > 0
    )
    return DailyRankRows(_dense(features), labels, groups)


def _fit_head(
    samples: _Samples, fitting: tuple[int, int], early: tuple[int, int],
    settings: TomorrowFitSettings, check: Callable[[], None], threads: int,
    progress: _Progress, stage: Literal["model_fit", "final_model_refit"],
) -> _FittedHead:
    parameters = settings.parameters
    if settings.profile == "v3":
        fit_rows = _rank_rows(samples, *fitting)
        early_rows = _rank_rows(samples, *early)
        tree = FitTomorrowRanker(fit_rows, early_rows, settings.ranker, check, threads)
        return _FittedHead(lambda values: TomorrowTreeScores(tree, _dense(values)), tree=tree.model_to_string())

    features, labels = _observed_rows(samples, samples.rows(*fitting))
    _require_labels(labels)
    if isinstance(parameters, LightGBMFittingParameters):
        tree = FitTomorrowClassifier(_dense(features), labels, parameters, threads, check)
        return _FittedHead(lambda values: TomorrowTreeScores(tree, _dense(values)), tree=tree.model_to_string())
    if isinstance(parameters, V1TrainingSettings):
        if len(labels) < parameters.minimum_training_rows:
            raise ValueError("tomorrow_logistic_training_rows_insufficient")
        linear = FitTomorrowLogistic(_dense(features), labels, parameters.l2_penalty, check)
        return _FittedHead(lambda values: TomorrowLogisticScores(linear, _dense(values)), logistic=linear)

    def report(epoch: int, completed: int, total: int) -> None:
        detail = TrainingFitDetail("full_market", len(labels), "training", epoch, parameters.epochs, completed, total)
        progress.publish(TrainingProgress(stage, "running", 0, 1, strategy=Strategy.TOMORROW, fit_detail=detail))

    model, fitted = FitTomorrowTra(
        features, labels, parameters, check, threads, report=report if progress.notify is not None else None,
    )
    return _FittedHead(
        fitted.logits, tra=model, checkpoints=tuple((epoch, head.logits) for epoch, head in fitted.checkpoints),
    )


def _fit_pending(
    request: _PendingFit, samples: _Samples, signal_dates: tuple[date, ...], snapshot_hash: str,
    model_root: Path, check: Callable[[], None], threads: int, progress: _Progress,
) -> TomorrowProbabilityProfileResult:
    try:
        progress.stage("model_fit", "started")
        if isinstance(request.settings.parameters, TraFittingParameters):
            from trader.training.infra.tra.network import PreserveTraRuntime

            with PreserveTraRuntime():
                result = _train(request, samples, signal_dates, snapshot_hash, model_root, check, threads, progress)
        else:
            result = _train(request, samples, signal_dates, snapshot_hash, model_root, check, threads, progress)
    except (ImportError, OSError, ValueError, RuntimeError, lgb.basic.LightGBMError, np.linalg.LinAlgError) as exc:
        result = _training_failure(snapshot_hash, exc)
        progress.fail()
    begin = len(signal_dates) - request.dates.fitting - request.dates.reserve
    result = replace(
        result, pending_labels=samples.pending_offsets[-1] - samples.pending_offsets[begin],
        missing_features=samples.missing_offsets[-1] - samples.missing_offsets[begin],
    )
    return TomorrowProbabilityProfileResult(request.target, request.profile, result)


@dataclass(frozen=True, slots=True)
class _FitPartitions:
    fitting: tuple[int, int]
    early: tuple[int, int]
    calibration: tuple[int, int]


class _IncompleteWindowError(ValueError):
    def __init__(self, reason: str, shortfall: TomorrowWindowShortfall) -> None:
        super().__init__(reason)
        self.shortfall = shortfall


def _require_window(samples: _Samples, start: int, end: int, partition: TomorrowWindow, failure: str) -> tuple[int, int]:
    observed = sum(
        bool(np.any(np.isfinite(samples.labels[samples.rows(day, day + 1)]))) for day in range(max(0, start), end)
    )
    if observed != end - start:
        raise _IncompleteWindowError(failure, TomorrowWindowShortfall(partition, end - start, observed))
    return start, end


def _partitions(samples: _Samples, dates: TomorrowDateWindows, calibration_end: int, calibration_days: int) -> _FitPartitions:
    fitting, early, calibration = dates.partitions(calibration_end, calibration_days)
    return _FitPartitions(
        _require_window(samples, *fitting, "fitting", "tomorrow_insufficient_training_dates"),
        _require_window(samples, *early, "early_stopping", "tomorrow_early_stopping_dates_incomplete"),
        _require_window(samples, *calibration, "calibration", "tomorrow_calibration_dates_incomplete"),
    )


def _calibrate(
    samples: _Samples, fitted: _FittedHead, span: tuple[int, int], check: Callable[[], None],
    profile: ScoringProfileId, role: str,
) -> ProbabilityCalibration:
    calibration_rows, calibration_labels = _observed_rows(samples, samples.rows(*span))
    _require_labels(calibration_labels)
    calibration_scores = fitted.scores(calibration_rows)
    result = FitOutcomeCalibration(calibration_scores, calibration_labels, check)
    if result.method != "fitted":
        logging.getLogger(__name__).warning(
            "Tomorrow %s %s校准固定斜率为 1，原始斜率 %s，原因 %s，按校准期命中率重算截距",
            profile.upper(), role, result.raw_slope, result.method,
        )
    return result


def _checkpoint_diagnostics(
    samples: _Samples, fitted: _FittedHead, calibration: tuple[int, int], start: int, end: int,
    final_probabilities: _FloatArray, check: Callable[[], None], *, epochs: int,
) -> tuple[TomorrowEpochAssessment, ...]:
    """Score intermediate and final checkpoints without selecting weights on assessment data."""
    calibration_rows, calibration_labels = _observed_rows(samples, samples.rows(*calibration))
    assessment = samples.rows(start, end)
    labels = samples.labels[assessment]
    observed = np.isfinite(labels)
    checkpoints: list[TomorrowEpochAssessment] = []

    def record(epoch: int, probabilities: _FloatArray) -> None:
        errors = ClassMetrics(probabilities[observed], labels[observed])
        seats = _seat_hits(probabilities[:, 2], samples, start, end)
        checkpoints.append(TomorrowEpochAssessment(epoch, *errors, *seats))

    for epoch, score in fitted.checkpoints:
        check()
        evidence = FitOutcomeCalibration(score(calibration_rows), calibration_labels, check)
        record(epoch, CalibratedOutcomes(score(samples.select(assessment)), evidence))
    record(epochs, final_probabilities)
    return tuple(checkpoints)


def _train(
    request: _PendingFit, samples: _Samples, signal_dates: tuple[date, ...], snapshot_hash: str,
    model_root: Path, check: Callable[[], None], threads: int, progress: _Progress,
) -> TomorrowProbabilityTrainingResult:
    dates = request.dates
    end = len(signal_dates)
    assessment_begin = end - dates.assessment
    diagnosis = _partitions(samples, dates, assessment_begin - dates.embargo, dates.calibration)
    production = _partitions(samples, dates, end, PRODUCTION_CALIBRATION_DAYS)
    _require_window(samples, assessment_begin, end, "assessment", "tomorrow_assessment_dates_incomplete")
    fitted = _fit_head(
        samples, diagnosis.fitting, diagnosis.early, request.settings, check, threads, progress, "model_fit",
    )
    progress.stage("model_fit", "completed")
    progress.stage("model_calibration", "started")
    diagnostic_calibration = _calibrate(samples, fitted, diagnosis.calibration, check, request.profile, "诊断")
    progress.stage("model_calibration", "completed")
    assessment = samples.rows(assessment_begin, end)
    assessment_labels_all = samples.labels[assessment]
    progress.stage("model_evaluation", "started", validation_rows=len(assessment_labels_all))
    assessed = np.isfinite(assessment_labels_all)
    assessment_labels = assessment_labels_all[assessed]
    fitting_labels = samples.labels[samples.rows(*diagnosis.fitting)]
    training_rate = float(np.mean(fitting_labels[np.isfinite(fitting_labels)] == 2))
    probabilities = CalibratedOutcomes(fitted.scores(samples.select(assessment)), diagnostic_calibration)
    downside_brier, neutral_brier, brier, log_loss = ClassMetrics(probabilities[assessed], assessment_labels)
    parameters = request.settings.parameters
    checkpoints = (
        _checkpoint_diagnostics(
            samples, fitted, diagnosis.calibration, assessment_begin, end, probabilities, check, epochs=parameters.epochs,
        )
        if isinstance(parameters, TraFittingParameters) else ()
    )
    # Daily price samples lack the local evidence and risk inputs needed for V1 seats.
    hits, seats, unsettled = (
        _seat_hits(probabilities[:, 2], samples, assessment_begin, end)[:3]
        if TomorrowScoreScale(request.profile) == TOMORROW_PROBABILITY_SCORE_SCALE
        else (None, None, None)
    )
    diagnostic = TomorrowDiagnosticAssessment(
        ContentHash((
            request.settings.identity, request.target, snapshot_hash, signal_dates[slice(*diagnosis.fitting)],
            signal_dates[slice(*diagnosis.early)], signal_dates[slice(*diagnosis.calibration)],
            fitted.logistic, fitted.tree, fitted.tra, diagnostic_calibration, checkpoints,
        )),
        signal_dates[slice(*diagnosis.fitting)], signal_dates[slice(*diagnosis.early)],
        signal_dates[slice(*diagnosis.calibration)], signal_dates[assessment_begin:end],
        len(assessment_labels), int(np.count_nonzero(assessment_labels == 2)), brier, hits, seats, unsettled,
        diagnostic_calibration, float(np.mean(np.square(training_rate - (assessment_labels == 2)))),
        downside_brier, neutral_brier, log_loss, checkpoints,
    )
    progress.stage("model_evaluation", "completed", validation_rows=len(assessment_labels_all))
    del fitted
    check()
    progress.stage("final_model_refit", "started")
    fitted = _fit_head(
        samples, production.fitting, production.early, request.settings, check, threads, progress, "final_model_refit",
    )
    calibration = _calibrate(samples, fitted, production.calibration, check, request.profile, "生产")
    progress.stage("final_model_refit", "completed")
    fitted_dates = signal_dates[slice(*production.fitting)]
    calibrated_dates = signal_dates[slice(*production.calibration)]
    early_dates = signal_dates[slice(*production.early)]
    model = TomorrowProbabilityModel(
        request.profile, request.target, snapshot_hash, request.settings.identity, fitted_dates, calibrated_dates,
        calibration, fitted.logistic, fitted.tree, fitted.tra,
        fit_settings_hash=request.settings.fitting_identity,
        early_stopping_dates=early_dates, diagnostic=diagnostic,
        windows=dates, training_calendar=(*signal_dates[-(dates.fitting + dates.reserve):], request.source_cutoff),
        source_cutoff=request.source_cutoff, trained_at=request.clock(),
    )
    check()
    progress.stage("artifact_publish", "started")
    identity = PublishTomorrowProbabilityModel(model_root, model)
    progress.stage("artifact_publish", "completed")
    return TomorrowProbabilityTrainingResult(
        snapshot_hash, identity, model.algorithm,
        diagnostic=diagnostic, fitting_dates=fitted_dates, calibration_dates=calibrated_dates, early_stopping_dates=early_dates,
        calibration_evidence=calibration, trained_at=model.trained_at, source_cutoff=model.source_cutoff,
    )


__all__ = [
    "OpenTomorrowHistoryInput", "TomorrowTrainerPort", "TomorrowHistoryInput", "TomorrowHistoryReads", "TrainTomorrowProbability",
]
