"""Compare independent and shared price scans against one isolated SQLite fixture."""

from __future__ import annotations

import hashlib
import resource
import time
from collections.abc import Iterator
from concurrent.futures import Executor, ThreadPoolExecutor
from contextlib import closing, contextmanager
from dataclasses import asdict, dataclass
from datetime import date, datetime
from pathlib import Path
from typing import TypeVar
from zoneinfo import ZoneInfo

import trader
from scripts.core.paths import PROJECT_ROOT
from scripts.download.history.history_write_benchmark import SyntheticIndustrySnapshot
from scripts.training.output_paths import RequireIndependentOutput
from scripts.training.samples.sample_component_timing import (
    MeasureSampleComponents,
    MeasureTomorrowV5,
    SampleTableDigest,
    TomorrowV5Measurement,
)
from scripts.training.samples.training_read_comparison import PrepareTrainingHistory
from trader.download.domain.history_revision import HistoryTrainingRow
from trader.download.infra.history_snapshot_reader import HistorySnapshotReader, _with_training_industry
from trader.infra.disk_types import DiskKind
from trader.infra.settings.models import RuntimeSettings
from trader.infra.sqlite_policy import SQLiteIoPolicy
from trader.recommendation.domain.outcomes.prediction_target import PredictionTargets
from trader.recommendation.domain.publication.models import Strategy
from trader.recommendation.domain.scoring.profile_identity import SCORING_PROFILE_IDS, ScoringProfileId
from trader.recommendation.infra.settings.loading import LoadPredictionTargets
from trader.training.application.resources import TrainingResourceSettings
from trader.training.application.selected_training import RunSelectedTrainingTasks, SelectedTrainingRun, SelectedTrainingTask
from trader.training.application.tomorrow_training import ProductionTrainingWindow
from trader.training.domain.profile_training import BuildProfileDiagnosticPlan
from trader.training.domain.v1.learned_rank import BuildLearnedRankDateSplit
from trader.training.domain.v1.training_plan import BuildLearnedRankReadDates
from trader.training.infra import engine
from trader.training.infra.d25.contracts import StandardD25Profile
from trader.training.infra.d25.v1 import samples as rank
from trader.training.infra.execution_timing import TrainingExecutionMeasurements
from trader.training.infra.history.aligned_training_rows import AlignTrainingRows
from trader.training.infra.history.history_training_input import SQLiteHistoryTrainingInputSnapshot
from trader.training.infra.implementation_identity import TrainingImplementationIdentity
from trader.training.infra.learned_rank_settings import LoadV1TrainingSettings
from trader.training.infra.resource_settings import LoadTrainingResourceSettings
from trader.training.infra.sample_builder import TrainingSampleBuildRequest
from trader.training.infra.sample_index import SQLiteTrainingSampleIndex
from trader.training.infra.sample_sequences import SampleSequenceLayout
from trader.training.infra.training_settings import LoadD25TrainingSettings

_Result = TypeVar("_Result")


@dataclass(frozen=True)
class _Fixture:
    checkout: Path
    source: SQLiteHistoryTrainingInputSnapshot
    policy: SQLiteIoPolicy
    resources: TrainingResourceSettings
    targets: PredictionTargets


@dataclass(frozen=True)
class _Samples:
    name: str
    samples: int
    numeric_hash: str


def _results(run: SelectedTrainingRun[_Result]) -> tuple[_Result, ...]:
    values = []
    for outcome in run.outcomes:
        if outcome.failure or outcome.cancelled or outcome.result is None or outcome.delivery_issues:
            raise RuntimeError(f"shared_scan_task_failed:{outcome.profile}:{outcome.failure}:{outcome.diagnostic}")
        values.append(outcome.result)
    return tuple(values)


def _d25_task(fixture: _Fixture, root: Path, profile_id: ScoringProfileId) -> SelectedTrainingTask[int]:
    source = fixture.source
    dates = source.snapshot.calendar.open_dates
    cutoff = source.snapshot.source_cutoff
    samples = fixture.resources.samples
    target = fixture.targets.for_profile(profile_id, Strategy.D25)
    path = root / f"{profile_id}.sqlite3"
    if profile_id == "v1":
        rank_settings = LoadV1TrainingSettings(fixture.checkout)
        splits = (BuildLearnedRankDateSplit(dates, rank_settings, maturity_sessions=5),)
        readable = BuildLearnedRankReadDates(dates, cutoff, rank_settings) if samples.reuse_window_state else frozenset(dates)

        def build_v1(rows: Iterator[HistoryTrainingRow]) -> int:
            with closing(rank.LearnedRankSampleIndex(path, sqlite_policy=fixture.policy, sample_settings=samples)) as index:
                return rank.BuildLearnedRankSamples(
                    source, splits, index, history_sessions=rank_settings.history_sessions,
                    stream=rank.LearnedRankSampleStream(aligned_rows=rows, aligned_dates=readable), d25_target=target,
                ).samples

        return SelectedTrainingTask(profile_id, readable, build_v1)

    profile = StandardD25Profile(profile_id)
    settings = LoadD25TrainingSettings(fixture.checkout, profile_id)
    split = BuildProfileDiagnosticPlan(
        dates, source_cutoff=cutoff, fit_sessions=settings.fit_dates,
        history_sessions=profile.history_sessions, algorithm=profile.algorithm,
    )
    window = ProductionTrainingWindow(split, dates)
    names = profile.heads[0].feature_manifest.names

    def build(rows: Iterator[HistoryTrainingRow]) -> int:
        with SQLiteTrainingSampleIndex(
            path, names, sqlite_policy=fixture.policy, sample_settings=samples,
            sequence_layout=SampleSequenceLayout(len(names) - 360, 60, 6) if profile.algorithm == "tcn" else None,
        ) as index:
            engine.BuildTrainingSamples(
                TrainingSampleBuildRequest(source, source.snapshot.training_codes, window, index, profile, d25_target=target),
                aligned_rows=rows, aligned_dates=window.readable_dates,
            )
            return index.count()

    return SelectedTrainingTask(profile_id, window.readable_dates, build)


def _dispatch_d25(
    fixture: _Fixture, tasks: tuple[SelectedTrainingTask[int], ...], executor: Executor,
    observer: TrainingExecutionMeasurements, rows: Iterator[HistoryTrainingRow], *, shared: bool,
) -> tuple[int, ...]:
    snapshot = fixture.source.snapshot

    @contextmanager
    def aligned(dates: frozenset[date]) -> Iterator[Iterator[HistoryTrainingRow]]:
        # Only D25 consumes the industry projection. Tomorrow retains immutable price-only rows.
        projected = (_with_training_industry(row, snapshot.industry_snapshot) for row in rows) if shared else rows
        with closing(AlignTrainingRows(
            projected, snapshot.calendar.open_dates, snapshot.listing_intervals,
            start=min(dates) if fixture.resources.samples.reuse_window_state else None,
        )) as stream:
            yield stream

    run = RunSelectedTrainingTasks(
        tasks, aligned, executor, lambda: False, settings=fixture.resources.fanout, observer=observer,
    )
    return _results(run)


def _measure(
    fixture: _Fixture, root: Path, *, shared: bool,
) -> tuple[tuple[_Samples, ...], dict[str, object]]:
    root.mkdir()
    source = fixture.source
    snapshot = source.snapshot
    calendar = snapshot.calendar.open_dates
    dates = frozenset(calendar)
    stocks = len(snapshot.training_codes)
    tasks = tuple(_d25_task(fixture, root, profile) for profile in SCORING_PROFILE_IDS)
    # The outer queue keys identify the two consumers. The inner queue keys are the real D25 profiles.
    outer = TrainingExecutionMeasurements(("v5", "v1"), time.monotonic)
    inner = TrainingExecutionMeasurements(SCORING_PROFILE_IDS, time.monotonic)

    def tomorrow(rows: Iterator[HistoryTrainingRow]) -> TomorrowV5Measurement:
        return MeasureTomorrowV5(
            fixture.checkout, rows, calendar, stocks, fixture.targets.for_profile("v5", Strategy.TOMORROW),
            reuse_sequence_steps=fixture.resources.samples.reuse_window_state,
            source_identity=snapshot.snapshot_hash, listing_intervals=snapshot.listing_intervals,
        )

    def d25(rows: Iterator[HistoryTrainingRow]) -> tuple[int, ...]:
        return _dispatch_d25(fixture, tasks, executor, inner, rows, shared=shared)

    consumers: tuple[SelectedTrainingTask[TomorrowV5Measurement | tuple[int, ...]], ...] = (
        SelectedTrainingTask("v5", dates, tomorrow), SelectedTrainingTask("v1", dates, d25),
    )
    groups = (consumers,) if shared else (consumers[:1], consumers[1:])
    scans = rows_read = 0
    results: list[TomorrowV5Measurement | tuple[int, ...]] = []
    before = resource.getrusage(resource.RUSAGE_SELF)
    started, cpu = time.perf_counter(), time.process_time()
    with MeasureSampleComponents(include_v1=True) as components, ThreadPoolExecutor(max_workers=len(tasks) + 2) as executor:
        for group in groups:
            reader = HistorySnapshotReader(source.history_root, sqlite_policy=fixture.policy)
            industry = snapshot.industry_snapshot if group[0].profile == "v1" else None

            @contextmanager
            def read(requested: frozenset[date]) -> Iterator[Iterator[HistoryTrainingRow]]:
                if requested != dates:
                    raise ValueError("shared_scan_calendar_mismatch")
                with closing(reader.iter_training_rows(
                    source.published_snapshot, calendar, snapshot.training_codes, industry_snapshot=industry,
                )) as stream:
                    yield stream

            run = RunSelectedTrainingTasks(
                group, read, executor, lambda: False, settings=fixture.resources.fanout, observer=outer,
            )
            results.extend(_results(run))
            scans += run.history_scan_passes
            rows_read += run.history_rows_read
    elapsed, cpu_seconds = time.perf_counter() - started, time.process_time() - cpu
    after = resource.getrusage(resource.RUSAGE_SELF)
    if scans != len(groups) or rows_read != stocks * len(calendar) * scans:
        raise ValueError("shared_scan_incomplete_fixture")
    measured, counts = results
    if isinstance(measured, tuple) or not isinstance(counts, tuple) or min(counts) <= 0:
        raise ValueError("shared_scan_incomplete_samples")
    # Verify the persisted tables outside the scan/build measurements.
    samples = (
        _Samples("tomorrow_v5", measured["samples"], measured["numeric_hash"]),
        *(
            _Samples(f"d25_{task.profile}", count, SampleTableDigest(root / f"{task.profile}.sqlite3", fixture.policy)[0])
            for task, count in zip(tasks, counts, strict=True)
        ),
    )
    return samples, {
        "history_scan_passes": scans, "history_rows_read": rows_read,
        "seconds": elapsed, "process_cpu_seconds": cpu_seconds,
        "io_read_blocks": after.ru_inblock - before.ru_inblock, "io_write_blocks": after.ru_oublock - before.ru_oublock,
        "samples": [asdict(item) for item in samples],
        "outer_fanout": asdict(outer.snapshot()), "d25_fanout": asdict(inner.snapshot()),
        "d25_readable_days": {task.profile: len(task.readable_dates) for task in tasks},
        "d25_components": components(), "tomorrow_v5": measured,
    }


def CompareSharedScan(
    checkout: Path, root: Path, size: int, sessions: int, *, medium: DiskKind, runtime: RuntimeSettings,
) -> dict[str, object]:
    """Exercise the two schedules on the same synthetic publication, with independent sample stores."""
    for protected in (PROJECT_ROOT, checkout, runtime.data_paths.root, runtime.runtime_dir):
        RequireIndependentOutput(root, protected)
    if (
        not root.is_absolute() or root.exists() or root.is_symlink() or trader.__file__ is None
        or not Path(trader.__file__).resolve().is_relative_to(checkout.resolve())
    ):
        raise ValueError("shared_scan_requires_new_output_and_selected_checkout")
    if not 1 <= size <= 128 or sessions != 2000:
        raise ValueError("shared_scan_requires_1_to_128_codes_and_2000_dates")
    policy = runtime.sqlite_policy.for_medium(medium)
    resources = LoadTrainingResourceSettings(checkout, medium)
    targets = LoadPredictionTargets(checkout / "config/strategy.json")
    root.mkdir(parents=True)
    history = PrepareTrainingHistory(root / "fixture", size=size, sessions=sessions, sqlite_policy=policy)
    codes = tuple(f"{600000 + offset}" for offset in range(size))
    source = SQLiteHistoryTrainingInputSnapshot.open(
        history, sqlite_policy=policy,
        industry_snapshot=SyntheticIndustrySnapshot(codes, datetime(2026, 11, 8, tzinfo=ZoneInfo("Asia/Shanghai"))),
    )
    if source.snapshot.training_codes != codes or len(source.snapshot.calendar.open_dates) != sessions:
        raise ValueError("shared_scan_fixture_shape_mismatch")
    fixture = _Fixture(checkout, source, policy, resources, targets)
    expected, separate = _measure(fixture, root / "separate", shared=False)
    actual, shared = _measure(fixture, root / "shared", shared=True)
    if expected != actual:
        raise ValueError("shared_scan_sample_mismatch")
    return {
        "scope": "instrumented_sqlite_fixture_tomorrow_v5_and_d25", "fixture": True,
        "models_trained": 0, "performance_acceptance": False, "production_authority": False,
        "stocks": size, "calendar_dates": sessions, "sample_policy_medium": medium,
        "fanout": asdict(resources.fanout), "sample_policy": asdict(resources.samples),
        "snapshot_hash": source.snapshot.snapshot_hash, "implementation_hash": TrainingImplementationIdentity(),
        "training_configuration_sha256": hashlib.sha256(
            b"".join((checkout / "config" / name).read_bytes() for name in ("training.json", "features.json", "strategy.json"))
        ).hexdigest(),
        "outer_profiles": {"v5": "tomorrow_v5", "v1": "d25_dispatch"},
        "accounting": "fixed_order_separate_then_shared; overlapping_workers; tomorrow_v5.cpu_seconds_is_process_wide",
        "separate": separate, "shared": shared, "identical_samples": True,
        "process_peak_rss_bytes": resource.getrusage(resource.RUSAGE_SELF).ru_maxrss * 1024,
    }
