"""Inspect published inputs and prepare independently verified external copies."""

from __future__ import annotations

import math
import shutil
import sys
import time
from collections import Counter
from datetime import datetime
from datetime import time as daytime
from pathlib import Path
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo

from scripts.core.paths import PROJECT_ROOT as TOOL_ROOT

if TYPE_CHECKING:
    from trader.infra.sqlite_policy import SQLiteIoPolicy


def PrepareTrainingHistoryCopy(
    source: Path,
    destination: Path,
    *,
    timeout_seconds: float,
    sqlite_policy: SQLiteIoPolicy,
) -> dict[str, object]:
    """Back up a published input and its references into a new external directory."""
    from trader.infra.atomic_files.json import AtomicWriteJson
    from trader.infra.sqlite_connection import SQLiteConnectionOptions, SQLiteSession
    from trader.infra.sqlite_publication import PublishSQLiteFile, VerifySQLiteFile
    from trader.infra.settings.data_paths import DataPaths
    from trader.bootstrap import ReadIndustrySnapshot
    from trader.training.infra.history.history_training_input import SQLiteHistoryTrainingInputSnapshot

    project = TOOL_ROOT
    if destination.is_symlink():
        raise ValueError("training_history_copy_destination_invalid")
    source, destination = source.resolve(strict=True), destination.resolve()
    if (destination.exists() or destination.is_relative_to(project) or project.is_relative_to(destination)
            or destination.is_relative_to(source) or source.is_relative_to(destination)
            or not math.isfinite(timeout_seconds) or timeout_seconds <= 0):
        raise ValueError("training_history_copy_destination_invalid")
    started = time.monotonic()
    RequireHistoryCopyReference(source, sqlite_policy)
    source_reference = DataPaths(source.parent).reference
    target_reference = DataPaths(destination).reference
    observed_at = datetime.now(ZoneInfo("Asia/Shanghai"))
    industry = ReadIndustrySnapshot(source_reference, observed_at, sqlite_policy)
    snapshot = SQLiteHistoryTrainingInputSnapshot.open(source, industry_snapshot=industry, sqlite_policy=sqlite_policy).snapshot
    files = ((source / "catalog.sqlite3", Path("history/catalog.sqlite3")), *(
        (path, Path("history") / path.name) for path in sorted(source.glob("prices_*.sqlite3"))
    ), *((source_reference / name, target_reference.relative_to(destination) / name)
         for name in ("company_st.sqlite3", "industry.sqlite3")))
    if len(files) < 4 or any(path.is_symlink() or not path.is_file() for path, _relative in files):
        raise ValueError("training_history_copy_source_incomplete")
    required = sum(path.stat().st_size for path, _relative in files)
    existing = destination.parent
    while not existing.exists():
        existing = existing.parent
    if shutil.disk_usage(existing).free < required * 2 + 1024**3:
        raise ValueError("training_history_copy_space_insufficient")
    deadline = started + timeout_seconds
    source_files = PublishedInputSignature(source)

    def check_deadline() -> None:
        if time.monotonic() >= deadline:
            raise TimeoutError("training_history_copy_timed_out")

    for path, relative in files:
        if relative.parent == Path("history"):
            VerifySQLiteFile(path, sqlite_policy=sqlite_policy, check=check_deadline)
    destination.mkdir(parents=True, exist_ok=False)
    receipts = 0
    for number, (path, relative) in enumerate(files, 1):
        check_deadline()
        target = destination / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        pending = target.with_suffix(".pending")
        with (
            SQLiteSession(path, SQLiteConnectionOptions(read_only=True, timeout_seconds=5),
                          sqlite_policy=sqlite_policy) as original,
            SQLiteSession(pending, SQLiteConnectionOptions(timeout_seconds=5), sqlite_policy=sqlite_policy) as replica,
        ):
            original.backup_to(replica, deadline=deadline, monotonic=time.monotonic)
        pending.replace(target)
        if relative.parent == Path("history"):
            PublishSQLiteFile(target, sqlite_policy=sqlite_policy, check=check_deadline)
            receipts += 1
        print(f"训练历史副本 | 已备份 {number}/{len(files)} 个数据库", file=sys.stderr, flush=True)
    RequireHistoryCopyReference(destination / "history", sqlite_policy)
    RequireHistoryCopyReference(source, sqlite_policy)
    copied_industry = ReadIndustrySnapshot(target_reference, observed_at, sqlite_policy)
    after_industry = ReadIndustrySnapshot(source_reference, observed_at, sqlite_policy)
    copied = SQLiteHistoryTrainingInputSnapshot.open(
        destination / "history", industry_snapshot=industry, sqlite_policy=sqlite_policy,
    ).snapshot
    after = SQLiteHistoryTrainingInputSnapshot.open(source, industry_snapshot=industry, sqlite_policy=sqlite_policy).snapshot
    if (copied != snapshot or after != snapshot or copied_industry != industry or after_industry != industry
            or source_files != PublishedInputSignature(source)):
        raise ValueError("training_history_copy_source_changed")
    check_deadline()
    report: dict[str, object] = {
        "snapshot_hash": snapshot.snapshot_hash,
        "training_input_hash": snapshot.training_input_hash,
        "industry_snapshot_hash": snapshot.industry_snapshot.content_hash,
        "industry_publication_hash": snapshot.industry_snapshot.publication_hash,
        "source_identity_hash": snapshot.source_identity_hash,
        "source_cutoff": snapshot.source_cutoff.isoformat(),
        "source_codes": len(snapshot.training_codes),
        "files": len(files),
        "bytes": sum((destination / relative).stat().st_size for _path, relative in files),
        "seconds": time.monotonic() - started,
        "source_data_writes": 0,
        "source_identity_unchanged": True,
        "source_files_unchanged": True,
        "publication_receipts": receipts,
        "copy_method": "sqlite_online_backup; verified_source; copied_file_receipts; catalog_and_reference_identity_verified",
    }
    AtomicWriteJson(destination / "copy-summary.json", report)
    return report


def RequireHistoryCopyReference(history: Path, sqlite_policy: SQLiteIoPolicy) -> None:
    from trader.infra.settings.data_paths import DataPaths
    from trader.infra.sqlite_connection import SQLiteConnectionOptions, SQLiteSession

    catalog = history / "catalog.sqlite3"
    reference = DataPaths(history.parent).reference_database
    if catalog.is_symlink() or reference.is_symlink() or reference.parent.is_symlink():
        raise ValueError("training_history_copy_reference_invalid")
    with SQLiteSession(catalog, SQLiteConnectionOptions(read_only=True), sqlite_policy=sqlite_policy) as connection:
        row = connection.run("SELECT reference_file FROM schema_contract WHERE singleton=1").fetchone()
    if row is None or not isinstance(row[0], str):
        raise ValueError("training_history_copy_reference_invalid")
    binding = Path(row[0])
    if (binding.is_absolute() or binding != Path("..") / reference.relative_to(history.parent)
            or (history / binding).resolve() != reference.resolve()
            or not reference.resolve().is_relative_to(history.parent)):
        raise ValueError("training_history_copy_reference_invalid")


def InspectHistoryInputs(history: Path, runtime_config: Path, *, sqlite_policy: SQLiteIoPolicy) -> dict[str, object]:
    from trader.download.application.read_published_history import ReadPublishedHistoryUseCase
    from trader.download.infra.published_history_snapshot import SQLitePublishedHistorySnapshot
    from trader.infra.settings import LoadRuntimeSettings
    from trader.recommendation.infra.market_data.published_history_cache import PublishedHistoryCache
    from trader.recommendation.infra.market_data.shared_history_projection import SharedHistoryProjection

    started = time.monotonic()
    settings = LoadRuntimeSettings(runtime_config)
    source = ReadPublishedHistoryUseCase(SQLitePublishedHistorySnapshot(history, sqlite_policy=sqlite_policy))
    manifest = source.manifest()
    if manifest is None:
        raise ValueError("history_manifest_unavailable")
    cache = PublishedHistoryCache(
        source,
        lookback_sessions=251,
        monotonic=time.monotonic,
        open_dates=lambda: manifest.calendar_dates,
        learned_rank_inputs=True,
        projection_owner=SharedHistoryProjection(
            source, monotonic=time.monotonic, settings=settings.pipeline.history_preload,
        ),
    )
    cache.initialize(cancelled=lambda: False)
    as_of = datetime.combine(manifest.data_cutoff, daytime(20, 0), ZoneInfo("Asia/Shanghai"))
    inputs = cache.completed_model_inputs(manifest.universe_codes, as_of)
    features = {item.code: item.learned_rank_values for item in inputs if item.learned_rank_values}
    reasons = Counter(item.quality.failure or "ready" for item in inputs)
    status = cache.status()
    return {
        "status": "passed" if features else "degraded",
        "summary": {
            "profile": "v1",
            "source_codes": len(manifest.universe_codes),
            "input_ready_codes": len(features),
            "processed_codes": status.maintenance_completed_units,
            "history_scan_count": status.history_scan_count,
            "history_window_count": status.history_window_count,
            "history_quality": dict(reasons),
            "estimated_history_codes": status.estimated_history_codes,
            "suspended_history_codes": status.suspended_history_codes,
            "failure": status.maintenance_reason,
            "seconds": round(time.monotonic() - started, 3),
            "source_identity": manifest.snapshot_hash,
            "signal_date": manifest.data_cutoff.isoformat(),
            "source_data_writes": 0,
            "network_calls": 0,
            "model_predictions": 0,
        },
    }


def PublishedInputSignature(history: Path) -> tuple[tuple[str, int, int, int, int, int], ...]:
    from trader.infra.settings.data_paths import DataPaths

    data_paths = DataPaths(history.parent)
    files = (
        history / "catalog.sqlite3", *sorted(history.glob("prices_*.sqlite3")),
        data_paths.reference_database, data_paths.reference / "industry.sqlite3",
    )
    paths = tuple(
        path for file in files
        for path in (file, file.with_name(file.name + "-wal"), file.with_name(file.name + ".sha256"))
        if path.exists() or path.is_symlink()
    )
    if any(path.is_symlink() or not path.is_file() for path in paths):
        raise ValueError("training_alignment_published_input_invalid")
    return tuple(
        (
            path.relative_to(history.parent).as_posix(), stamp.st_dev, stamp.st_ino,
            stamp.st_size, stamp.st_mtime_ns, stamp.st_ctime_ns,
        )
        for path in paths for stamp in (path.stat(),)
        if not path.name.endswith("-wal") or stamp.st_size > 0
    )
