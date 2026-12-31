"""Measure components of sample construction in an isolated training worker."""

from __future__ import annotations

import hashlib
import time
from collections.abc import Callable, Iterable, Iterator
from contextlib import ExitStack, contextmanager
from contextvars import ContextVar
from dataclasses import asdict, dataclass, field
from threading import Lock, current_thread, main_thread
from typing import TYPE_CHECKING, Literal, ParamSpec, TypedDict, TypeVar
from unittest.mock import patch

if TYPE_CHECKING:
    from datetime import date
    from pathlib import Path

    from trader.download.domain.history_revision import HistoryTrainingRow
    from trader.infra.sqlite_policy import SQLiteIoPolicy
    from trader.recommendation.domain.outcomes.prediction_target import PredictionTarget
    from trader.recommendation.domain.scoring.profile_identity import ScoringProfileId
    from trader.training.infra.sample_builder import TrainingSampleBuildRequest

_Component = Literal["window_features", "cross_section_and_labels", "sqlite_append", "index_and_commit"]
_COMPONENTS: tuple[_Component, ...] = (
    "window_features", "cross_section_and_labels", "sqlite_append", "index_and_commit",
)
_Args = ParamSpec("_Args")
_Result = TypeVar("_Result")


@dataclass
class _Duration:
    calls: int = 0
    wall_seconds: float = 0.0
    thread_cpu_seconds: float = 0.0

    def record(self, wall_start: float, cpu_start: float) -> None:
        self.wall_seconds += time.perf_counter() - wall_start
        self.thread_cpu_seconds += time.thread_time() - cpu_start
        self.calls += 1


@dataclass
class _SampleBuild:
    profile: ScoringProfileId
    total: _Duration = field(default_factory=_Duration)
    components: dict[_Component, _Duration] = field(
        default_factory=lambda: {component: _Duration() for component in _COMPONENTS},
    )
    completed: bool = False


def _measure_call(
    current: ContextVar[_SampleBuild | None], component: _Component, call: Callable[_Args, _Result],
) -> Callable[_Args, _Result]:
    def measure(*args: _Args.args, **kwargs: _Args.kwargs) -> _Result:
        build = current.get()
        if build is None:
            return call(*args, **kwargs)
        wall_start, cpu_start = time.perf_counter(), time.thread_time()
        try:
            return call(*args, **kwargs)
        finally:
            build.components[component].record(wall_start, cpu_start)

    return measure


@contextmanager
def MeasureSampleComponents(*, include_v1: bool = False) -> Iterator[Callable[[], dict[str, object]]]:
    """Measure per-profile component calls without changing sample production or fitting."""
    from trader.training.infra import engine, sample_builder, sample_index

    if current_thread() is not main_thread():
        raise ValueError("sample_component_measurement_requires_main_thread")
    current: ContextVar[_SampleBuild | None] = ContextVar("sample_component_measurement", default=None)
    results: list[_SampleBuild] = []
    results_lock = Lock()
    original = engine.BuildTrainingSamples
    index = sample_index.SQLiteTrainingSampleIndex

    @contextmanager
    def measure_build(profile: ScoringProfileId) -> Iterator[None]:
        build = _SampleBuild(profile)
        token = current.set(build)
        wall_start, cpu_start = time.perf_counter(), time.thread_time()
        try:
            yield
            build.completed = True
        finally:
            build.total.record(wall_start, cpu_start)
            current.reset(token)
            with results_lock:
                results.append(build)

    def build_samples(
        request: TrainingSampleBuildRequest,
        *,
        aligned_rows: Iterator[HistoryTrainingRow] | None = None,
        aligned_dates: frozenset[date] | None = None,
    ) -> None:
        with measure_build(request.profile.profile_id):
            original(request, aligned_rows=aligned_rows, aligned_dates=aligned_dates)

    def project() -> dict[str, object]:
        with results_lock:
            profiles = [asdict(result) for result in sorted(results, key=lambda result: result.profile)]
        return {
            "profiles": profiles,
            "accounting": (
                "within_one_builder_components_are_subsets_of_total; profiles_overlap; "
                "source_and_queue_timings_are_separate_observations"
            ),
            "sqlite_append_scope": "sample_rows_and_day_diagnostics; includes_encoding_and_statistics"
            + ("; v1_includes_labels_and_commit" if include_v1 else ""),
            "sample_seal_scope": "outside_builder; profile_stage_seconds.sample_cache_seal",
            "instrumented": True,
            "performance_acceptance": False,
        }

    with (
        ExitStack() as extra,
        patch.object(engine, "BuildTrainingSamples", build_samples),
        patch.object(sample_builder, "_pending_sample", _measure_call(current, "window_features", sample_builder._pending_sample)),
        patch.object(
            sample_builder,
            "_finalize_sample_day",
            _measure_call(current, "cross_section_and_labels", sample_builder._finalize_sample_day),
        ),
        patch.object(index, "add_final", _measure_call(current, "sqlite_append", index.add_final)),
        patch.object(index, "record_day", _measure_call(current, "sqlite_append", index.record_day)),
        patch.object(index, "prepare_for_model_fitting", _measure_call(current, "index_and_commit", index.prepare_for_model_fitting)),
    ):
        if include_v1:
            from trader.training.infra.d25.v1 import samples as rank

            extra.enter_context(patch.object(rank, "BuildLearnedRankSamples", measure_build("v1")(rank.BuildLearnedRankSamples)))
            extra.enter_context(patch.object(
                rank._RollingCode, "features", _measure_call(current, "window_features", rank._RollingCode.features)
            ))
            extra.enter_context(patch.object(
                rank.LearnedRankSampleIndex, "add_day", _measure_call(current, "sqlite_append", rank.LearnedRankSampleIndex.add_day)
            ))
        yield project


def SampleTableDigest(path: Path, sqlite_policy: SQLiteIoPolicy) -> tuple[str, int]:
    """Include all persisted columns, including label and sequence tables."""
    from trader.infra.sqlite_connection import SQLiteConnectionOptions, SQLiteSession

    digest = hashlib.sha256()
    count = 0
    with SQLiteSession(path, SQLiteConnectionOptions(read_only=True), sqlite_policy=sqlite_policy) as connection:
        tables = tuple(row[0] for row in connection.run("SELECT name FROM sqlite_master WHERE type=\"table\" ORDER BY name"))
        for table in tables:
            digest.update(table.encode())
            for row in connection.run("SELECT * FROM \"" + table.replace('"', '""') + "\""):
                digest.update(repr(tuple(row)).encode())
                count += 1
    return digest.hexdigest(), count


class TomorrowV5Measurement(TypedDict):
    prefix_days: int
    prefix_rows: int
    window_days: int
    samples: int
    numeric_hash: str
    prefix_seconds: float
    window_seconds: float
    seconds: float
    cpu_seconds: float


def MeasureTomorrowV5(
    checkout: Path,
    rows: Iterable[HistoryTrainingRow],
    dates: tuple[date, ...],
    stocks: int,
    target: PredictionTarget,
    *,
    reuse_sequence_steps: bool,
    source_identity: str = "a" * 64,
    listing_intervals: tuple[tuple[str, date, date | None], ...] = (),
    expected_prefix_rows: int | None = None,
) -> TomorrowV5Measurement:
    """Require a dense fixture unless the caller supplies a verified sparse prefix count."""
    from trader.recommendation.domain.market.v5.features import SEQUENCE_STEPS
    from trader.training.application.training_progress import TrainingProgress
    from trader.training.infra.tomorrow.dates import TomorrowWindows
    from trader.training.infra.tomorrow.settings import LoadTomorrowFitSettings
    from trader.training.infra.tomorrow.training import _collect_samples

    window = TomorrowWindows(LoadTomorrowFitSettings(checkout, "v5"))
    warmup = SEQUENCE_STEPS + 1
    signals = window.fitting + window.reserve
    calendar = dates[-(signals + warmup + 1):]
    prefix = len(dates) - len(calendar)
    if prefix <= 0:
        raise ValueError("tomorrow_v5_fixture_requires_alignment_prefix")
    prefix_rows = prefix * stocks if expected_prefix_rows is None else expected_prefix_rows
    if type(prefix_rows) is not int or not prefix <= prefix_rows <= prefix * stocks:
        raise ValueError("tomorrow_v5_fixture_prefix_mismatch")
    capacity = signals * stocks
    boundary: float | None = None

    def observe(event: TrainingProgress) -> None:
        nonlocal boundary
        alignment = event.sample_progress.alignment if event.sample_progress is not None else None
        if alignment is not None and alignment.completed_days == prefix:
            if alignment.processed_rows != prefix_rows or alignment.last_date != dates[prefix - 1]:
                raise ValueError("tomorrow_v5_fixture_prefix_mismatch")
            boundary = time.perf_counter()

    started = time.perf_counter()
    cpu = time.process_time()
    samples = _collect_samples(
        rows, calendar, capacity, lambda: None, target, warmup=warmup,
        source_identity=source_identity, alignment_calendar=dates, listing_intervals=listing_intervals, progress=observe,
        reuse_sequence_steps=reuse_sequence_steps,
    )
    finished = time.perf_counter()
    cpu_seconds = time.process_time() - cpu
    count = len(samples.labels)
    if (
        boundary is None or not 0 < count <= capacity
        or (expected_prefix_rows is None and count != capacity)
        or samples.returns is None or len(samples.returns) != count
    ):
        raise ValueError("tomorrow_v5_fixture_incomplete")
    digest = hashlib.sha256()
    for column in (samples.features, samples.labels, samples.codes, samples.boards, samples.returns):
        digest.update(repr((column.shape, column.dtype.str)).encode())
        for start in range(0, column.shape[0], 256):
            digest.update(column[start:start + 256].tobytes())
    digest.update(repr((samples.offsets, samples.pending_offsets, samples.missing_offsets)).encode())
    return {
        "prefix_days": prefix, "prefix_rows": prefix_rows, "window_days": len(calendar),
        "samples": count, "numeric_hash": digest.hexdigest(),
        "prefix_seconds": boundary - started, "window_seconds": finished - boundary,
        "seconds": finished - started, "cpu_seconds": cpu_seconds,
    }
