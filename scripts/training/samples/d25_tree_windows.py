"""Extend a sealed D25 V2 sample with earlier days, leaving the fitted model and source untouched."""

from __future__ import annotations

import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from scripts.training.jobs.training_source_guard import ReadOnlyTrainingSource
from scripts.training.output_paths import RequireIndependentOutput
from trader.bootstrap import BuildSQLitePolicy, ReadIndustrySnapshot
from trader.download.infra.history_control_index import HistoryMaintenanceLock
from trader.download.infra.history_partition_repack import RequireHistoryRepackIdle
from trader.infra.settings import LoadRuntimeSettings
from trader.infra.sqlite_codec import EncodeDate
from trader.infra.sqlite_connection import SQLiteConnection, SQLiteConnectionOptions, SQLiteSession
from trader.infra.sqlite_policy import SQLiteIoPolicy
from trader.recommendation.domain.publication.models import Strategy
from trader.recommendation.infra.settings.loading import LoadPredictionTargets
from trader.training.application.tomorrow_training import ProductionTrainingWindow
from trader.training.application.training_progress import TrainingProgress
from trader.training.domain.production_diagnostic_dates import ProductionDiagnosticDatePlan
from trader.training.domain.profile_training import BuildProfileDiagnosticPlan
from trader.training.infra.d25.contracts import StandardD25Profile
from trader.training.infra.d25.probability_model import LoadD25ScoringProfile, ReadD25ProbabilityModel
from trader.training.infra.engine import ProfileTrainingRequest, _sample_cache_for
from trader.training.infra.fitting_settings import LightGBMFittingParameters
from trader.training.infra.history.history_training_input import SQLiteHistoryTrainingInputSnapshot
from trader.training.infra.resource_settings import LoadTrainingResourceSettings
from trader.training.infra.sample_builder import BuildTrainingSamples, TrainingSampleBuildRequest
from trader.training.infra.sample_cache import TrainingSampleCache
from trader.training.infra.sample_index import SQLiteTrainingSampleIndex
from trader.training.infra.training_settings import LoadD25TrainingSettings, ProfileTrainingSettings


@dataclass(frozen=True)
class _SealedSample:
    path: Path
    identity: str
    inode: int
    changed_ns: int
    sqlite_policy: SQLiteIoPolicy

    def require_unchanged(self) -> None:
        stamp = self.path.stat()
        if self.path.is_symlink() or (stamp.st_ino, stamp.st_ctime_ns) != (self.inode, self.changed_ns):
            raise ValueError("tree_sample_changed")

    @contextmanager
    def open(self) -> Iterator[SQLiteConnection]:
        self.require_unchanged()
        options = SQLiteConnectionOptions(read_only=True, immutable=True)
        with SQLiteSession(self.path, options, sqlite_policy=self.sqlite_policy) as connection:
            yield connection
        self.require_unchanged()


@dataclass(frozen=True)
class TreeWindows:
    calendar: tuple[date, ...]
    splits: tuple[ProductionDiagnosticDatePlan, ...]
    first_original: date
    earlier: _SealedSample
    original: _SealedSample
    input_hash: str
    overlap_rows: int
    tree: LightGBMFittingParameters


class _Progress:
    def __init__(self, deadline: float) -> None:
        self.deadline = deadline
        self.last = 0.0

    def publish(self, progress: TrainingProgress) -> None:
        now = time.monotonic()
        if now >= self.deadline:
            raise TimeoutError("tree_sample_timeout")
        if now - self.last >= 30 or progress.state == "completed":
            print(progress.stage, progress.completed_units, progress.total_units, file=sys.stderr, flush=True)
            self.last = now


def TreeDatePlans(
    calendar: tuple[date, ...], settings: ProfileTrainingSettings,
) -> tuple[ProductionDiagnosticDatePlan, ...]:
    window = settings.v2_window
    if window is None or len(calendar) <= 4 * window.validation_dates:
        raise ValueError("tree_sample_dates_invalid")
    return tuple(
        BuildProfileDiagnosticPlan(
            calendar, source_cutoff=calendar[-1 - fold * window.validation_dates], fit_sessions=settings.fit_dates,
            history_sessions=settings.history_sessions, algorithm="lightgbm", v2_window=window,
        )
        for fold in range(4, -1, -1)
    )


def _verify_overlap(first: _SealedSample, second: _SealedSample, overlap: tuple[date, ...]) -> int:
    with first.open() as earlier, second.open() as original:
        count = 0
        for day in overlap:
            query = "SELECT * FROM samples WHERE trade_date=? ORDER BY code"
            parameters = (EncodeDate(day),)
            rows = earlier.run(query, parameters).fetchall()
            if not rows or rows != original.run(query, parameters).fetchall():
                raise ValueError("tree_sample_overlap_mismatch")
            count += len(rows)
        return count


def PrepareTreeWindows(config: Path, samples: Path, prefix: Path, deadline: float) -> TreeWindows:
    """Only a new independent directory may be populated. Existing inputs must pass the original seals."""
    runtime = LoadRuntimeSettings(config)
    policy = BuildSQLitePolicy(runtime)
    paths = runtime.data_paths
    RequireIndependentOutput(prefix, runtime.project_root)
    RequireIndependentOutput(prefix, paths.root)
    RequireIndependentOutput(prefix, samples)
    RequireIndependentOutput(samples, paths.root)
    if not prefix.is_absolute() or not samples.is_absolute() or prefix.is_symlink() or samples.is_symlink():
        raise ValueError("tree_sample_path_invalid")
    settings = LoadD25TrainingSettings(runtime.project_root, "v2")
    if not isinstance(settings.fitting, LightGBMFittingParameters):
        raise ValueError("tree_comparison_settings_invalid")
    resources = LoadTrainingResourceSettings(runtime.project_root, runtime.disk_medium or "unknown")
    target = LoadPredictionTargets(runtime.strategy_config_path).for_profile("v2", Strategy.D25)
    profile = StandardD25Profile("v2", history_sessions=settings.history_sessions)

    def verify(cache: TrainingSampleCache) -> _SealedSample:
        stamp = cache.path.stat()
        sealed = _SealedSample(cache.path, cache.identity, stamp.st_ino, stamp.st_ctime_ns, policy)
        if not cache.audit():
            raise ValueError("tree_sample_seal_invalid")
        with SQLiteTrainingSampleIndex(
            cache.path, cache.feature_names, prepared_split_hash=cache.split_hash,
            sample_settings=resources.samples, sqlite_policy=policy,
        ):
            sealed.require_unchanged()
        return sealed

    with (
        HistoryMaintenanceLock(paths.history.with_name(".history.lock")),
        HistoryMaintenanceLock(paths.models / ".v2.training.lock"),
        ReadOnlyTrainingSource(paths.history),
    ):
        RequireHistoryRepackIdle(paths.history)
        model = ReadD25ProbabilityModel(LoadD25ScoringProfile(paths.models, "v2", target))
        now = datetime.now(ZoneInfo("Asia/Shanghai"))
        industry = ReadIndustrySnapshot(paths.reference, now, policy)
        history = SQLiteHistoryTrainingInputSnapshot.open(paths.history, industry_snapshot=industry, sqlite_policy=policy)
        snapshot = history.snapshot
        calendar = snapshot.calendar.open_dates
        if (
            snapshot.training_input_hash != model.binding.input_hash or model.features != settings.d25_feature_ids
            or calendar != model.binding.training_calendar or not industry.observed_at <= now < industry.refresh_after
        ):
            raise ValueError("tree_sample_model_input_mismatch")
        splits = TreeDatePlans(calendar, settings)
        original = splits[-1]
        if (
            original.fitting_dates != model.fitting_dates or original.calibration_dates != model.calibration_dates
            or original.validation_dates != model.assessment.validation_dates
        ):
            raise ValueError("tree_sample_dates_changed")
        progress = _Progress(deadline)
        request = ProfileTrainingRequest(
            paths.history, paths.models, profile, profile.heads, settings, sample_root=samples,
            sample_settings=resources.samples, industry_snapshot=industry, d25_target=target, progress=progress,
        )
        source = _sample_cache_for(snapshot, original, request, sqlite_policy=policy)
        verified_source = verify(source)
        # Build the shortest prefix covering every earlier signal and the shared verification days.
        overlap = original.fitting_dates[:5]
        first = calendar.index(splits[0].fitting_dates[0])
        tail = calendar.index(original.source_cutoff) - calendar.index(original.fitting_dates[-1])
        cutoff = max(first + tail, calendar.index(overlap[-1]) + original.maturity_sessions)
        front = BuildProfileDiagnosticPlan(
            calendar, source_cutoff=calendar[cutoff], fit_sessions=cutoff - first - tail + 1,
            history_sessions=profile.history_sessions, algorithm="lightgbm", v2_window=settings.v2_window,
        )
        if front.fitting_dates[0] != splits[0].fitting_dates[0] or front.validation_dates[-1] < overlap[-1]:
            raise ValueError("tree_sample_prefix_dates_invalid")
        earlier = _sample_cache_for(snapshot, front, replace(request, sample_root=prefix), sqlite_policy=policy)
        if not prefix.exists():
            prefix.mkdir(mode=0o700, parents=True, exist_ok=False)
            with SQLiteTrainingSampleIndex(
                earlier.path, earlier.feature_names, sample_settings=resources.samples, sqlite_policy=policy,
            ) as index:
                BuildTrainingSamples(TrainingSampleBuildRequest(
                    history, snapshot.training_codes, ProductionTrainingWindow(front, calendar), index, profile,
                    progress, d25_target=target,
                ))
                after = SQLiteHistoryTrainingInputSnapshot.open(
                    paths.history, industry_snapshot=industry, sqlite_policy=policy,
                )
                if after.snapshot != snapshot:
                    raise ValueError("tree_sample_history_changed")
                earlier.seal(index)
        verified_earlier = verify(earlier)
        overlap_rows = _verify_overlap(verified_earlier, verified_source, overlap)
        return TreeWindows(
            calendar, splits, overlap[0], verified_earlier, verified_source, snapshot.training_input_hash, overlap_rows,
            settings.fitting,
        )
