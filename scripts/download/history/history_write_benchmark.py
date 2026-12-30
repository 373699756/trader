"""Repeatable offline first-build and incremental-write measurements outside active data."""

from __future__ import annotations

import argparse
import math
import resource
import time
from _thread import LockType
from collections.abc import Callable
from contextlib import nullcontext
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta
from datetime import time as daytime
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Lock
from zoneinfo import ZoneInfo

from scripts.core.paths import PROJECT_ROOT as TOOL_ROOT
from scripts.core.reporting import EmitReport
from scripts.download.history.history_publication_measurement import (
    HistoryPublicationMeasurement,
    ProfilePublishedHistory,
)
from scripts.infra.database.database_measurement import DatabaseMeasurement
from trader.bootstrap import ExecuteHistorySync
from trader.download.domain.baostock_daily import (
    BaoStockCalendar,
    BaoStockCodeBatch,
    BaoStockCodeDownload,
    BaoStockDailyCell,
    BaoStockDailyFact,
    BaoStockDailySide,
    BaoStockIndustryInterval,
    BaoStockSourceVersions,
)
from trader.download.domain.current_industry import (
    CurrentIndustryMember,
    CurrentIndustryReference,
    CurrentIndustrySnapshot,
)
from trader.download.domain.history_reference import HistoryStEvidence
from trader.download.domain.history_sync import (
    HistoryPipelineProgress,
    HistorySupplierContext,
    HistorySyncConfiguration,
    HistorySyncProgress,
)
from trader.download.domain.prepared_reference import PreparedReference
from trader.download.domain.price_review import PriceReviewRequestBudgetPort
from trader.download.domain.published_history import ProjectHistoryCell, PublishedHistoryWindow
from trader.download.domain.security_master import ListedSecurity
from trader.download.infra.download_settings import LoadHistorySyncConfiguration
from trader.download.infra.history_sync_io import HistorySyncResources
from trader.download.infra.history_write_tuning import (
    HistoryWriteTuning,
)
from trader.download.infra.published_history_snapshot import SQLitePublishedHistorySnapshot
from trader.download.infra.reference_index import SQLiteReferenceIndex
from trader.infra.disk_probe import DiskProbe
from trader.infra.disk_types import DiskKind
from trader.infra.settings.data_paths import DataPaths
from trader.infra.sqlite_connection import (
    SQLiteConnectionOptions,
    SQLiteSession,
    SQLiteTransaction,
)
from trader.infra.sqlite_policy import SQLiteIoPolicy
from trader.infra.sqlite_publication import SqlitePublicationError


def SyntheticIndustrySnapshot(codes: tuple[str, ...], observed_at: datetime) -> CurrentIndustrySnapshot:
    """Assign the deterministic financial classification of synthetic price fixtures."""
    classification = "中国上市公司协会上市公司行业分类标准"
    return CurrentIndustrySnapshot(
        tuple(CurrentIndustryMember(
            code, CurrentIndustryReference(
                "capco:J66货币金融服务", classification, observed_at.date(), "fixture", "fixture",
            ), "货币金融服务",
        ) for code in codes),
        (), observed_at, observed_at + timedelta(days=7), "fixture", classification, "f" * 64,
    )


@dataclass
class HistoryFixtureSupplier:
    days: tuple[date, ...]
    size: int
    requests: list[int] = field(default_factory=list)
    varying_prices: bool = field(default=False, kw_only=True)
    reference_id: str | None = field(default=None, kw_only=True)

    @property
    def sync_at(self) -> datetime:
        return datetime.combine(self.days[-1] + timedelta(days=1), daytime(20, 30), ZoneInfo("Asia/Shanghai"))

    def load_context(self, as_of: date, sessions: int) -> HistorySupplierContext:
        checked_on = self.sync_at.date()
        universe = tuple(
            ListedSecurity(f"{600000 + i}", "fixture", "main", date(1990, 1, 1), None, "fixture")
            for i in range(self.size)
        )
        return HistorySupplierContext(
            BaoStockCalendar(tuple(day for day in self.days if day <= as_of)[-sessions:]),
            universe,
            BaoStockSourceVersions("fixture", "3.10", ()),
            tuple(BaoStockIndustryInterval(item.code, self.days[0], None, "capco:J66货币金融服务", "fixture") for item in universe)
            if self.varying_prices
            else (),
            tuple(HistoryStEvidence(item.code, checked_on, "clear") for item in universe),
            self.reference_id,
        )

    def publish_reference(self, path: Path, sessions: int) -> None:
        context = self.load_context(self.days[-1], sessions)
        reference = PreparedReference(
            context.universe,
            context.st_evidence,
            self.sync_at,
            (*self.days, self.sync_at.date()),
        )
        SQLiteReferenceIndex(path, sqlite_policy=self.sqlite_policy).publish(reference, reference.st_evidence)
        self.reference_id = reference.identity

    def fetch_tencent_window(
        self,
        security: ListedSecurity,
        dates: tuple[date, ...],
        *,
        request_budget: PriceReviewRequestBudgetPort | None = None,
    ) -> PublishedHistoryWindow:
        # Synthetic reads honor review deadlines without consuming physical HTTP requests.
        if request_budget is not None:
            request_budget.check_deadline()
        self.requests.append(len(dates))
        cells = self.fetch_baostock_prices(security, dates).batch.cells
        window = PublishedHistoryWindow(security.code, tuple(ProjectHistoryCell(cell) for cell in cells))
        if request_budget is not None:
            request_budget.check_deadline()
        return window

    def fetch_baostock_prices(self, security: ListedSecurity, dates: tuple[date, ...]) -> BaoStockCodeDownload:
        cells = []
        for day in dates:
            if self.varying_prices:
                cells.append(self._varying_cell(security.code, day))
                continue
            raw = BaoStockDailySide(
                security.code, day, "unadjusted", 10.0, 10.0, 10.0, 10.0, 100.0, 1000.0, 10.0, 0.0, 0.0, "trading"
            )
            qfq = BaoStockDailySide(
                security.code, day, "qfq", 9.0, 9.0, 9.0, 9.0, 100.0, 1000.0, None, None, None, "trading"
            )
            cells.append(BaoStockDailyCell(security.code, day, "complete", raw, qfq))
        return BaoStockCodeDownload(
            BaoStockCodeBatch(security.code, tuple(cells)),
            tuple(BaoStockDailyFact(security.code, day, False) for day in dates),
        )

    def fetch_baostock_window(self, security: ListedSecurity, dates: tuple[date, ...]) -> PublishedHistoryWindow:
        result = self.fetch_baostock_prices(security, dates)
        return PublishedHistoryWindow(security.code, tuple(ProjectHistoryCell(cell) for cell in result.batch.cells))

    def _varying_cell(self, code: str, day: date) -> BaoStockDailyCell:
        stock = int(code)
        offset = (day - date(2018, 1, 1)).days
        base = 10.0 + (stock % 1000) * 0.03
        preclose, close = (
            base
            * math.exp(
                0.08 * math.sin(position / 503 + stock * 0.017)
                + 0.04 * math.sin(position / 97 + stock * 0.11)
                + 0.02 * math.sin(position / 13 + stock * 0.37)
                + 0.006 * math.sin(position / 3 + stock * 0.19)
            )
            for position in (offset - 1, offset)
        )
        opening = preclose * (1.0 + 0.002 * math.sin(offset / 7 + stock * 0.13))
        high = max(opening, close) * 1.003
        low = min(opening, close) * 0.997
        volume = 100_000.0 * (1.0 + (stock % 11) * 0.04 + 0.15 * math.sin(offset / 11 + stock * 0.23))
        raw = BaoStockDailySide(
            code,
            day,
            "unadjusted",
            opening,
            high,
            low,
            close,
            volume,
            volume * (opening + close) / 2,
            preclose,
            (close / preclose - 1.0) * 100,
            0.5 + 0.2 * math.cos(offset / 17 + stock * 0.29),
            "trading",
        )
        qfq = replace(
            raw,
            adjustment="qfq",
            open_price=opening * 0.9,
            high_price=high * 0.9,
            low_price=low * 0.9,
            close_price=close * 0.9,
            preclose=None,
            pct_change=None,
            turnover=None,
        )
        return BaoStockDailyCell(code, day, "complete", raw, qfq)

    sqlite_policy: SQLiteIoPolicy = field(kw_only=True)


@dataclass
class _StageTimes:
    starts: dict[str, float] = field(default_factory=dict)
    ends: dict[str, float] = field(default_factory=dict)
    lock: LockType = field(default_factory=Lock)
    cancel_after: int | None = None
    cancelled: bool = False
    pipeline: HistoryPipelineProgress | None = None

    def publish(self, progress: HistorySyncProgress) -> None:
        if progress.stage not in {"loading_context", "tencent_history", "sealing_partitions", "publishing_snapshot"}:
            return
        with self.lock:
            now = time.monotonic()
            if progress.pipeline is not None:
                self.pipeline = progress.pipeline
            if (
                self.cancel_after is not None
                and progress.stage == "tencent_history"
                and progress.state == "completed"
                and progress.completed_units >= self.cancel_after
            ):
                self.cancelled = True
            if progress.state in {"started", "waiting"}:
                self.starts.setdefault(progress.stage, now)
            if progress.state == "completed":
                self.ends[progress.stage] = now

    def summary(self) -> dict[str, float]:
        result = {
            stage: round(self.ends[stage] - started, 3) for stage, started in self.starts.items() if stage in self.ends
        }
        if "sealing_partitions" in self.starts and "publishing_snapshot" in self.starts:
            result["sealing_partitions"] = round(
                self.starts["publishing_snapshot"] - self.starts["sealing_partitions"], 3
            )
        if self.pipeline is not None:
            result["writer_cumulative"] = round(self.pipeline.write_seconds, 3)
            result["supplier_attempts_cumulative"] = round(self.pipeline.download_seconds, 3)
            result["resume_reads_cumulative"] = round(self.pipeline.read_seconds, 3)
            result["validation_cumulative"] = round(self.pipeline.validation_seconds, 3)
        return result


def _write_bytes() -> int:
    path = Path("/proc/self/io")
    if not path.exists():
        return 0
    return next(int(line.split(":")[1]) for line in path.read_text().splitlines() if line.startswith("write_bytes:"))


def _clock(observed: datetime) -> Callable[[], datetime]:
    return lambda: observed


def _measure_case(
    name: str,
    config: HistorySyncConfiguration,
    supplier: HistoryFixtureSupplier,
    tuning: HistoryWriteTuning | None,
    disk_kind: DiskKind | None, *, sqlite_policy: SQLiteIoPolicy, publication_profile: bool = False,
) -> dict[str, object]:
    supplier.requests.clear()
    now = supplier.sync_at
    supplier.publish_reference(config.reference_root / "company_st.sqlite3", config.sessions)
    started, written = time.monotonic(), _write_bytes()
    stage_times = _StageTimes()
    publication = HistoryPublicationMeasurement() if publication_profile else None
    with DatabaseMeasurement(config.history_root) as measurement, publication if publication is not None else nullcontext():
        result = ExecuteHistorySync(
            config,
            supplier,
            clock=_clock(now),
            progress=stage_times,
            sqlite_policy=sqlite_policy,
            resources=HistorySyncResources(write_tuning=tuning, disk_kind=disk_kind or DiskProbe().inspect(config.history_root).kind),
        )
    sync_seconds = time.monotonic() - started
    rows = 0
    for path in config.history_root.glob("prices_[0-9][0-9][0-9][0-9].sqlite3"):
        with (
            SQLiteSession(path, SQLiteConnectionOptions(read_only=True), sqlite_policy=sqlite_policy) as connection,
            SQLiteTransaction(connection),
        ):
            rows += connection.run("SELECT COUNT(*) FROM daily_price_revision").require_one()[0]
    manifest = SQLitePublishedHistorySnapshot(config.history_root, sqlite_policy=sqlite_policy).manifest()
    return {
        "case": name,
        "seconds": round(time.monotonic() - started, 3),
        "sync_seconds": sync_seconds,
        "postcheck_included_in_seconds": True,
        "physical_write_bytes": _write_bytes() - written,
        "state": result.state,
        "reason": result.reason,
        "requests": len(supplier.requests),
        "requested_rows": sum(supplier.requests),
        "rows": rows,
        "publication_hash": manifest.snapshot_hash if manifest is not None else None,
        "gaps": result.unresolved_price_cells,
        "files_bytes": sum(path.stat().st_size for path in config.history_root.rglob("*") if path.is_file()),
        "phase_seconds": stage_times.summary(),
        "database": measurement.result,
        "publication": publication.report() if publication is not None else None,
    }


def MeasureHistoryWrites(
    size: int, sessions: int, tuning: HistoryWriteTuning | None = None, *, disk_kind: DiskKind | None = None,
    sqlite_policy: SQLiteIoPolicy, publication_profile: bool = False,
) -> dict[str, object]:
    days = tuple(date(2018, 1, 1) + timedelta(days=i) for i in range(sessions))
    supplier = HistoryFixtureSupplier(days, size, sqlite_policy=sqlite_policy)
    results = []
    with TemporaryDirectory(prefix="trader-history-write-") as scratch:
        root = Path(scratch) / "history"
        project_root = TOOL_ROOT
        config = replace(
            LoadHistorySyncConfiguration(project_root, DataPaths(Path(scratch) / "data")),
            history_root=root,
            sessions=sessions,
            reread_sessions=min(5, sessions),
            minimum_free_bytes=0,
        )
        for name, added in (("initial", 0), ("next_day", 1), ("two_weeks", 10), ("same_day", 0)):
            if added:
                supplier.days += tuple(supplier.days[-1] + timedelta(days=i + 1) for i in range(added))
            results.append(_measure_case(
                name, config, supplier, tuning, disk_kind,
                sqlite_policy=sqlite_policy, publication_profile=publication_profile,
            ))
        # Seed committed annual rows without publishing the first snapshot.
        # The measured restart includes disjoint stocks, unlike an empty-file write probe.
        resume_config = replace(config, history_root=Path(scratch) / "resume")
        interrupted = _StageTimes(cancel_after=max(1, size // 2))
        now = supplier.sync_at
        supplier.publish_reference(config.reference_root / "company_st.sqlite3", config.sessions)
        seeded = ExecuteHistorySync(
            resume_config,
            supplier,
            clock=_clock(now),
            cancel_requested=lambda: interrupted.cancelled,
            progress=interrupted,
            sqlite_policy=sqlite_policy,
            resources=HistorySyncResources(write_tuning=HistoryWriteTuning(1, sessions, max_codes=1, max_cells=sessions), disk_kind=disk_kind or DiskProbe().inspect(resume_config.history_root).kind),
        )
        if seeded.state != "cancelled":
            raise RuntimeError("history_write_resume_seed_failed")
        results.append(_measure_case(
            "initial_resume", resume_config, supplier, tuning, disk_kind,
            sqlite_policy=sqlite_policy, publication_profile=publication_profile,
        ))
        disk_kind = disk_kind or DiskProbe().inspect(root).kind
    return {
        "status": "passed"
        if all(item["state"] in {"completed", "already_current"} and not item["gaps"] for item in results)
        else "failed",
        "summary": {
            "fixture": True,
            "stocks": size,
            "sessions": sessions,
            "disk_kind": disk_kind,
            "process_peak_rss_bytes": resource.getrusage(resource.RUSAGE_SELF).ru_maxrss * 1024,
            "write_tuning": (
                {"flush_codes": tuning.flush_codes, "flush_cells": tuning.flush_cells} if tuning else "auto"
            ),
            "cases": results,
        },
    }


def Main() -> int:
    # The fixture supplier is also imported by workers running against another checkout.
    from trader.download.domain.history_sync import MAX_HISTORY_DOWNLOAD_SESSIONS

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baseline-checkout", type=Path)
    parser.add_argument("--comparison-rounds", type=int, default=5)
    parser.add_argument("--size", type=int, default=8)
    parser.add_argument("--sessions", type=int, default=MAX_HISTORY_DOWNLOAD_SESSIONS)
    parser.add_argument("--flush-codes", type=int)
    parser.add_argument("--flush-cells", type=int)
    parser.add_argument("--disk-kind", choices=("ssd", "hdd", "unknown"), default=None)
    parser.add_argument("--publication-profile", action="store_true", help="include intrusive per-phase profiling overhead")
    parser.add_argument(
        "--publication-candidate", choices=("baseline", "exact-month-ranges", "fingerprint-first", "combined"),
        default="baseline", help="isolated published-history sealing candidate; disabled by default",
    )
    parser.add_argument("--publication-profiler", choices=("on", "off"), default="on", help="toggle cProfile only")
    parser.add_argument("--history-root", type=Path, help="published input for isolated re-sealing; requires publication-profile")
    parser.add_argument("--runtime-config", type=Path, default=TOOL_ROOT / "config/runtime.json")
    args = parser.parse_args()
    if args.history_root is None and (args.publication_candidate != "baseline" or args.publication_profiler != "on"):
        parser.error("publication-candidate and publication-profiler require explicit history-root")
    from trader.bootstrap import BuildSQLitePolicy
    from trader.infra.settings import LoadRuntimeSettings
    sqlite_policy = BuildSQLitePolicy(LoadRuntimeSettings(args.runtime_config))
    if args.history_root is not None and not args.publication_profile:
        parser.error("history-root requires publication-profile")
    if args.publication_profile and args.baseline_checkout is not None:
        parser.error("publication-profile cannot be used as a layout comparison")
    if args.history_root is not None:
        try:
            report = ProfilePublishedHistory(
                args.history_root, sqlite_policy=sqlite_policy,
                candidate=args.publication_candidate, profiler=args.publication_profiler == "on",
            )
        except (OSError, RuntimeError, ValueError) as exc:
            reason = str(exc)
            safe_reasons = {
                "history_publication_profile_requires_closed_writers",
                "history_publication_profile_requires_published_snapshot",
                "history_publication_profile_source_changed",
            }
            EmitReport({
                 "status": "failed",
                "summary": {
                    "failure_type": type(exc).__name__,
                    "reason": reason if isinstance(exc, SqlitePublicationError) or reason in safe_reasons
                    else "history_publication_profile_failed",
                    "performance_acceptance": False,
                },
            })
            return 1
        EmitReport(report)
        return 0 if report["status"] == "passed" else 1
    if not 1 <= args.sessions <= MAX_HISTORY_DOWNLOAD_SESSIONS:
        parser.error(f"sessions must be within 1..{MAX_HISTORY_DOWNLOAD_SESSIONS}")
    if args.baseline_checkout is not None:
        from scripts.infra.database.database_layout_comparison import CompareLayouts

        report = CompareLayouts(
            args.baseline_checkout, rounds=args.comparison_rounds, size=args.size, sessions=args.sessions
        )
        EmitReport(report)
        return 0 if report["status"] == "passed" else 1
    if not 1 <= args.size <= 64 or args.sessions < 5:
        parser.error(f"size must be 1..64 and sessions 5..{MAX_HISTORY_DOWNLOAD_SESSIONS}")
    if (args.flush_codes is None) != (args.flush_cells is None):
        parser.error("flush-codes and flush-cells must be set together")
    if args.flush_codes is not None and (not 1 <= args.flush_codes <= 64 or not 1 <= args.flush_cells <= 32768):
        parser.error("flush thresholds must fit the bounded pipeline")
    tuning = (
        HistoryWriteTuning(args.flush_codes, args.flush_cells, 64, 32768)
        if args.flush_codes is not None
        else None
    )
    report = MeasureHistoryWrites(
        args.size, args.sessions, tuning, disk_kind=args.disk_kind,
        sqlite_policy=sqlite_policy, publication_profile=args.publication_profile,
    )
    EmitReport(report)
    return int(report["status"] != "passed")
