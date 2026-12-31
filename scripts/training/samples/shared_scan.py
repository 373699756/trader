"""Compare scan schedules on fixtures or window reuse on a read-only published slice."""

from __future__ import annotations

import hashlib
import resource
import tempfile
import time
from collections.abc import Callable, Iterator
from concurrent.futures import Executor, ThreadPoolExecutor
from contextlib import closing, contextmanager
from dataclasses import asdict, dataclass, replace
from datetime import date, datetime
from pathlib import Path
from statistics import median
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
from trader.download.domain.history_sync import MAX_HISTORY_DOWNLOAD_SESSIONS
from trader.download.infra.history_snapshot_reader import HistorySnapshotReader, _with_training_industry
from trader.infra.disk_types import DiskKind
from trader.infra.process_memory import ReadProcessPeakRssBytes
from trader.infra.settings.models import RuntimeSettings
from trader.infra.sqlite_policy import SQLiteIoPolicy
from trader.recommendation.domain.market.v5.features import SEQUENCE_CHANNELS, SEQUENCE_STEPS
from trader.recommendation.domain.outcomes.prediction_target import PredictionTargets
from trader.recommendation.domain.publication.models import Strategy
from trader.recommendation.domain.scoring.profile_identity import SCORING_PROFILE_IDS, ScoringProfileId
from trader.recommendation.infra.settings.loading import LoadPredictionTargets
from trader.training.application.resources import TrainingResourceSettings
from trader.training.application.selected_training import (
    RunSelectedTrainingTasks,
    SelectedTrainingRun,
    SelectedTrainingTask,
)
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
_REUSED: tuple[ScoringProfileId, ...] = ("v2", "v5")


@dataclass(frozen=True)
class _Fixture:
    checkout: Path
    source: SQLiteHistoryTrainingInputSnapshot
    policy: SQLiteIoPolicy
    resources: TrainingResourceSettings
    targets: PredictionTargets
    cancelled: Callable[[], bool] = lambda: False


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


def _d25_task(fixture: _Fixture, path: Path, profile_id: ScoringProfileId, *, reuse: bool) -> SelectedTrainingTask[int]:
    source = fixture.source
    dates = source.snapshot.calendar.open_dates
    cutoff = source.snapshot.source_cutoff
    samples = fixture.resources.samples
    target = fixture.targets.for_profile(profile_id, Strategy.D25)
    if profile_id == "v1":
        if reuse:
            raise ValueError("shared_scan_v1_requires_sample_build")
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

    settings = LoadD25TrainingSettings(fixture.checkout, profile_id)
    profile = StandardD25Profile(profile_id, history_sessions=settings.history_sessions)
    split = BuildProfileDiagnosticPlan(
        dates, source_cutoff=cutoff, fit_sessions=settings.fit_dates,
        history_sessions=profile.history_sessions, algorithm=profile.algorithm, v2_window=settings.v2_window,
    )
    window = ProductionTrainingWindow(split, dates)
    names = profile.heads[0].feature_manifest.names
    layout = None
    if profile.algorithm == "tra":
        channels = len(SEQUENCE_CHANNELS)
        layout = SampleSequenceLayout(len(names) - SEQUENCE_STEPS * channels, SEQUENCE_STEPS, channels)

    def build(rows: Iterator[HistoryTrainingRow]) -> int:
        with SQLiteTrainingSampleIndex(
            path, names, sqlite_policy=fixture.policy, sample_settings=samples,
            sequence_layout=layout,
            prepared_split_hash=split.content_hash if reuse else None,
        ) as index:
            if reuse:
                return index.count()
            engine.BuildTrainingSamples(
                TrainingSampleBuildRequest(source, source.snapshot.training_codes, window, index, profile, d25_target=target),
                aligned_rows=rows, aligned_dates=window.readable_dates,
            )
            return index.count()

    return SelectedTrainingTask(profile_id, frozenset() if reuse else window.readable_dates, build)


def _dispatch_d25(
    fixture: _Fixture, tasks: tuple[SelectedTrainingTask[int], ...], executor: Executor,
    observer: TrainingExecutionMeasurements, rows: Iterator[HistoryTrainingRow], *, shared: bool,
) -> SelectedTrainingRun[int]:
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

    return RunSelectedTrainingTasks(
        tasks, aligned, executor, fixture.cancelled, settings=fixture.resources.fanout, observer=observer,
    )


def _measure(
    fixture: _Fixture, root: Path, *, shared: bool, prepared: Path | None = None,
) -> tuple[tuple[_Samples, ...], dict[str, object]]:
    root.mkdir()
    source = fixture.source
    snapshot = source.snapshot
    calendar = snapshot.calendar.open_dates
    dates = frozenset(calendar)
    stocks = len(snapshot.training_codes)
    reused = _REUSED if prepared is not None else ()

    def sample_path(profile: ScoringProfileId) -> Path:
        directory = prepared if prepared is not None and profile in reused else root
        return directory / f"{profile}.sqlite3"

    tasks = tuple(
        _d25_task(fixture, sample_path(profile), profile, reuse=profile in reused) for profile in SCORING_PROFILE_IDS
    )
    # The outer queue keys identify the two consumers. The inner queue keys are the real D25 profiles.
    outer = TrainingExecutionMeasurements(("v5", "v1"), time.monotonic)
    inner = TrainingExecutionMeasurements(SCORING_PROFILE_IDS, time.monotonic)

    def tomorrow(rows: Iterator[HistoryTrainingRow]) -> TomorrowV5Measurement:
        return MeasureTomorrowV5(
            fixture.checkout, rows, calendar, stocks, fixture.targets.for_profile("v5", Strategy.TOMORROW),
            reuse_sequence_steps=fixture.resources.samples.reuse_window_state,
            source_identity=snapshot.snapshot_hash, listing_intervals=snapshot.listing_intervals,
        )

    def d25(rows: Iterator[HistoryTrainingRow]) -> SelectedTrainingRun[int]:
        return _dispatch_d25(fixture, tasks, executor, inner, rows, shared=shared)

    consumers: tuple[SelectedTrainingTask[TomorrowV5Measurement | SelectedTrainingRun[int]], ...] = (
        SelectedTrainingTask("v5", dates, tomorrow), SelectedTrainingTask("v1", dates, d25),
    )
    groups = (consumers,) if shared else (consumers[:1], consumers[1:])
    scans = rows_read = 0
    results: list[TomorrowV5Measurement | SelectedTrainingRun[int]] = []
    before = resource.getrusage(resource.RUSAGE_SELF)
    started, cpu = time.perf_counter(), time.process_time()
    with MeasureSampleComponents(include_v1=True) as components, ThreadPoolExecutor(max_workers=len(tasks) + 2) as executor:
        for group in groups:
            @contextmanager
            def read(
                requested: frozenset[date], *, include_industry: bool = group[0].profile == "v1",
            ) -> Iterator[Iterator[HistoryTrainingRow]]:
                if requested != dates:
                    raise ValueError("shared_scan_calendar_mismatch")
                reader = HistorySnapshotReader(source.history_root, sqlite_policy=fixture.policy)
                industry = snapshot.industry_snapshot if include_industry else None
                with closing(reader.iter_training_rows(
                    source.published_snapshot, calendar, snapshot.training_codes, industry_snapshot=industry,
                )) as stream:
                    yield stream

            run = RunSelectedTrainingTasks(
                group, read, executor, fixture.cancelled, settings=fixture.resources.fanout, observer=outer,
            )
            results.extend(_results(run))
            scans += run.history_scan_passes
            rows_read += run.history_rows_read
    elapsed, cpu_seconds = time.perf_counter() - started, time.process_time() - cpu
    after = resource.getrusage(resource.RUSAGE_SELF)
    if scans != len(groups) or rows_read != stocks * len(calendar) * scans:
        raise ValueError("shared_scan_incomplete_fixture")
    measured, d25_run = results
    if isinstance(measured, SelectedTrainingRun) or not isinstance(d25_run, SelectedTrainingRun):
        raise ValueError("shared_scan_invalid_results")
    counts = _results(d25_run)
    if min(counts) <= 0:
        raise ValueError("shared_scan_incomplete_samples")
    timing = inner.snapshot()
    if any(item.profile in reused and item.first_batch_after_seconds is not None for item in timing.profiles):
        raise ValueError("shared_scan_unexpected_cached_delivery")
    # Verify the persisted tables outside the scan/build measurements.
    samples = (
        _Samples("tomorrow_v5", measured["samples"], measured["numeric_hash"]),
        *(
            _Samples(f"d25_{task.profile}", count, SampleTableDigest(sample_path(task.profile), fixture.policy)[0])
            for task, count in zip(tasks, counts, strict=True)
        ),
    )
    return samples, {
        "history_scan_passes": scans, "history_rows_read": rows_read,
        "seconds": elapsed, "process_cpu_seconds": cpu_seconds,
        "io_read_blocks": after.ru_inblock - before.ru_inblock, "io_write_blocks": after.ru_oublock - before.ru_oublock,
        "samples": [asdict(item) for item in samples],
        "outer_fanout": asdict(outer.snapshot()), "d25_fanout": asdict(timing),
        "d25_reopened_samples": reused,
        "d25_readable_days": {task.profile: len(task.readable_dates) for task in tasks},
        "d25_components": components(), "tomorrow_v5": measured,
    }


def _check_boundaries(fixture: _Fixture, root: Path, baseline: tuple[_Samples, ...]) -> dict[str, object]:
    # Reopen only this invocation's prepared SQLite samples, never an external cache or model.
    partial, reused = _measure(fixture, root / "partial", shared=True, prepared=root / "separate")
    if partial != baseline:
        raise ValueError("shared_scan_reopened_sample_mismatch")

    snapshot = fixture.source.snapshot
    codes = snapshot.training_codes
    source = SQLiteHistoryTrainingInputSnapshot.open(
        fixture.source.history_root, sqlite_policy=fixture.policy,
        industry_snapshot=snapshot.industry_snapshot.project(codes[:-1]),
    )
    industry = source.snapshot.industry_snapshot
    if source.snapshot.snapshot_hash != snapshot.snapshot_hash or tuple(gap.code for gap in industry.gaps) != codes[-1:]:
        raise ValueError("shared_scan_industry_gap_fixture_mismatch")
    missing = replace(fixture, source=source)
    expected, separate = _measure(missing, root / "gap-separate", shared=False)
    actual, shared = _measure(missing, root / "gap-shared", shared=True)
    if expected != actual or actual[0] != baseline[0]:
        raise ValueError("shared_scan_industry_gap_sample_mismatch")
    # All stocks in this fixture have a complete, equally long price history.
    for before, after in zip(baseline[1:], actual[1:], strict=True):
        if after.samples * len(codes) != before.samples * len(industry.members):
            raise ValueError(f"shared_scan_industry_gap_count_mismatch:{before.name}")
    return {
        "partial_sample_reuse": reused,
        "industry_gap": {"missing_codes": len(industry.gaps), "separate": separate, "shared": shared},
    }


def CompareSharedScan(
    checkout: Path, root: Path, size: int, sessions: int, *, medium: DiskKind, runtime: RuntimeSettings,
    check_boundaries: bool = False,
) -> dict[str, object]:
    """Exercise the two schedules on the same synthetic publication, with independent sample stores."""
    for protected in (PROJECT_ROOT, checkout, runtime.data_paths.root, runtime.runtime_dir):
        RequireIndependentOutput(root, protected)
    if (
        not root.is_absolute() or root.exists() or root.is_symlink() or trader.__file__ is None
        or not Path(trader.__file__).resolve().is_relative_to(checkout.resolve())
    ):
        raise ValueError("shared_scan_requires_new_output_and_selected_checkout")
    if not 1 <= size <= 128 or sessions != MAX_HISTORY_DOWNLOAD_SESSIONS:
        raise ValueError(f"shared_scan_requires_1_to_128_codes_and_{MAX_HISTORY_DOWNLOAD_SESSIONS}_dates")
    if check_boundaries and size < 2:
        raise ValueError("shared_scan_industry_gap_requires_two_or_more_codes")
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
    report: dict[str, object] = {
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
    }
    if check_boundaries:
        report["boundaries"] = _check_boundaries(fixture, root, expected)
    report["process_peak_rss_bytes"] = ReadProcessPeakRssBytes()
    return report


@dataclass(frozen=True)
class _WindowTrial:
    reuse: bool
    tomorrow_seconds: float
    d25_seconds: float
    cpu_seconds: float
    v1_days: int
    samples: tuple[_Samples, ...]


def _window_trial(
    fixture: _Fixture, directory: Path, rows: tuple[HistoryTrainingRow, ...], stocks: int, prefix_rows: int,
) -> _WindowTrial:
    snapshot = fixture.source.snapshot
    reuse = fixture.resources.samples.reuse_window_state
    tomorrow = MeasureTomorrowV5(
        fixture.checkout, rows, snapshot.calendar.open_dates, stocks,
        fixture.targets.for_profile("v5", Strategy.TOMORROW), reuse_sequence_steps=reuse,
        source_identity=snapshot.snapshot_hash, listing_intervals=snapshot.listing_intervals,
        expected_prefix_rows=prefix_rows,
    )
    observer = TrainingExecutionMeasurements(SCORING_PROFILE_IDS, time.monotonic)
    tasks = tuple(
        _d25_task(fixture, directory / f"{profile}.sqlite3", profile, reuse=False)
        for profile in SCORING_PROFILE_IDS
    )
    started, cpu = time.perf_counter(), time.process_time()
    with ThreadPoolExecutor(max_workers=len(tasks)) as executor:
        run = _dispatch_d25(fixture, tasks, executor, observer, iter(rows), shared=True)
        counts = _results(run)
    elapsed, cpu_seconds = time.perf_counter() - started, time.process_time() - cpu
    if min(counts) <= 0 or run.history_scan_passes != 1:
        raise ValueError("window_reuse_incomplete_samples")
    samples = (
        _Samples("tomorrow_v5", tomorrow["samples"], tomorrow["numeric_hash"]),
        *(
            _Samples(f"d25_{task.profile}", count, SampleTableDigest(directory / f"{task.profile}.sqlite3", fixture.policy)[0])
            for task, count in zip(tasks, counts, strict=True)
        ),
    )
    return _WindowTrial(
        reuse, tomorrow["seconds"], elapsed, tomorrow["cpu_seconds"] + cpu_seconds, len(tasks[0].readable_dates), samples,
    )


def ComparePublishedWindows(
    runtime: RuntimeSettings, scratch: Path, *, stocks: int, rounds: int,
) -> dict[str, object]:
    """Replay the same bounded, sparse slice. Exclude the source read, digests and fitting from both timings."""
    from scripts.training.jobs.history_inputs import PublishedInputSignature, RequireHistoryCopyReference
    from scripts.training.jobs.training_source_guard import ReadOnlyTrainingSource
    from trader.bootstrap import ReadIndustrySnapshot
    from trader.infra.disk_probe import DiskProbe
    from trader.training.infra.tomorrow.dates import TomorrowWindows
    from trader.training.infra.tomorrow.settings import LoadTomorrowFitSettings

    if type(stocks) is not int or type(rounds) is not int or not 2 <= stocks <= 128 or not 1 <= rounds <= 10:
        raise ValueError("window_reuse_invalid_dimensions")
    checkout, history = runtime.project_root, runtime.data_paths.history
    for protected in (PROJECT_ROOT, checkout, runtime.data_paths.root, runtime.runtime_dir):
        RequireIndependentOutput(scratch, protected)
    if not scratch.is_absolute() or not scratch.is_dir() or scratch.is_symlink():
        raise ValueError("window_reuse_requires_external_scratch_directory")
    if trader.__file__ is None or not Path(trader.__file__).resolve().is_relative_to(checkout.resolve()):
        raise ValueError("window_reuse_checkout_mismatch")
    medium = runtime.disk_medium or DiskProbe().inspect(runtime.data_paths.root).kind
    if medium not in ("hdd", "ssd"):
        raise ValueError("window_reuse_requires_known_medium")
    policy = runtime.sqlite_policy.for_medium(medium)
    resources = LoadTrainingResourceSettings(checkout, medium)
    targets = LoadPredictionTargets(runtime.strategy_config_path)
    signature = PublishedInputSignature(history)
    with ReadOnlyTrainingSource(history):
        RequireHistoryCopyReference(history, policy)
        industry = ReadIndustrySnapshot(runtime.data_paths.reference, datetime.now(ZoneInfo("Asia/Shanghai")), policy)
        source = SQLiteHistoryTrainingInputSnapshot.open(history, industry_snapshot=industry, sqlite_policy=policy)
        snapshot = source.snapshot
        days, universe = snapshot.calendar.open_dates, snapshot.training_codes
        if stocks > len(universe) or len(days) != MAX_HISTORY_DOWNLOAD_SESSIONS:
            raise ValueError("window_reuse_insufficient_history")
        codes = tuple(universe[index * (len(universe) - 1) // (stocks - 1)] for index in range(stocks))
        reader = HistorySnapshotReader(history, sqlite_policy=policy)
        with closing(reader.iter_training_rows(source.published_snapshot, days, codes, industry_snapshot=None)) as stream:
            rows = tuple(stream)
    if {row.code for row in rows} != set(codes) or {row.trade_date for row in rows} != set(days):
        raise ValueError("window_reuse_history_coverage_incomplete")
    window = TomorrowWindows(LoadTomorrowFitSettings(checkout, "v5"))
    first = days[-(window.fitting + window.reserve + SEQUENCE_STEPS + 2)]
    prefix_rows = sum(row.trade_date < first for row in rows)
    trials: list[_WindowTrial] = []
    for _ in range(rounds):
        for reuse in (False, True, False):
            settings = replace(resources, samples=replace(resources.samples, reuse_window_state=reuse))
            fixture = _Fixture(checkout, source, policy, settings, targets)
            with tempfile.TemporaryDirectory(dir=scratch, prefix="window-") as directory:
                trial = _window_trial(fixture, Path(directory), rows, stocks, prefix_rows)
            if trials and trial.samples != trials[0].samples:
                raise ValueError("window_reuse_sample_mismatch")
            trials.append(trial)
    if signature != PublishedInputSignature(history):
        raise ValueError("window_reuse_source_changed")
    totals = [item.tomorrow_seconds + item.d25_seconds for item in trials]
    ratios = [totals[i + 1] / min(totals[i], totals[i + 2]) for i in range(0, len(totals), 3)]
    return {
        "scope": "published_sample_construction_only", "medium": medium,
        "source_hash": snapshot.training_input_hash, "implementation_hash": TrainingImplementationIdentity(),
        "codes_hash": hashlib.sha256(",".join(codes).encode()).hexdigest(),
        "sessions": len(days), "codes": stocks, "rows": len(rows),
        "samples": [asdict(item) for item in trials[0].samples],
        "trials": [{key: value for key, value in asdict(item).items() if key != "samples"} for item in trials],
        "ratios": ratios, "median_ratio": median(ratios), "wins": sum(value < 1 for value in ratios),
        "process_peak_rss_bytes": ReadProcessPeakRssBytes(),
    }
