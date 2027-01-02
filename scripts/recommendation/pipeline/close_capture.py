"""Exercise the four real research writers with eight synthetic close observations."""

from __future__ import annotations

import argparse
import hashlib
import json
import sqlite3
import time
from contextlib import ExitStack
from dataclasses import asdict, dataclass, replace
from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory

from scripts.core.paths import ExternalPath
from trader.bootstrap import BuildSQLitePolicy
from trader.entrypoints import performance
from trader.infra.cache import BoundedLruCache
from trader.infra.process_memory import ReadPerformanceMemory
from trader.infra.settings import RuntimeSettings
from trader.infra.settings.data_paths import DataPaths
from trader.infra.share_files import ReadShare, UpdateShare
from trader.infra.shutdown import ShutdownDeadline
from trader.recommendation.application.pipeline.final_selection.freeze_projection import ScoredLocalProjection
from trader.recommendation.application.pipeline.freeze_publish.freeze_events import (
    BuildFreezeCommitted,
    FreezeObservation,
)
from trader.recommendation.application.pipeline.freeze_publish.freeze_observers import AsyncFreezeObserver
from trader.recommendation.domain.publication.freeze_identity import ScoredFreeze
from trader.recommendation.domain.publication.models import Strategy
from trader.recommendation.domain.scoring.profile_identity import SCORING_PROFILE_IDS, ScoringProfileId
from trader.recommendation.infra.performance import pipeline_workload
from trader.recommendation.infra.performance.model_workload import PerformanceProfileWorkload
from trader.recommendation.infra.persistence import replay_capture
from trader.recommendation.infra.persistence.freeze_trace_index import ResearchTraceLimits, SQLiteFreezeTraceIndex
from trader.recommendation.infra.scoring.company_replay_runtime import LoadCompanyReplayRuntimeSettings
from trader.recommendation.infra.settings.loading import LoadStrategySettings
from trader.training.application.research_audit import PrepareResearchAuditFactory, ReplayCapture
from trader.training.infra.research import company_capture

_STRATEGIES = (Strategy.TOMORROW, Strategy.D25)
_Pending = tuple[AsyncFreezeObserver[FreezeObservation], FreezeObservation]


class _Rejected(ValueError):
    """A bounded failure code safe to include in a diagnostic report."""


@dataclass(frozen=True)
class _Sample:
    wall: float
    cpu: float
    rss: int
    peak: int
    read: int | None
    written: int | None

    def since(self, start: _Sample) -> dict[str, float | int | None]:
        return {
            "wall_ms": round((self.wall - start.wall) * 1000, 2),
            "cpu_ms": round((self.cpu - start.cpu) * 1000, 2),
            "rss_before_bytes": start.rss,
            "rss_after_bytes": self.rss,
            "process_peak_rss_bytes": self.peak,
            "read_bytes": self.read - start.read if self.read is not None and start.read is not None else None,
            "write_bytes": (
                self.written - start.written if self.written is not None and start.written is not None else None
            ),
        }


def _sample() -> _Sample:
    memory = ReadPerformanceMemory()
    read: int | None
    written: int | None
    try:
        fields = dict(line.split(":", 1) for line in Path("/proc/self/io").read_text(encoding="ascii").splitlines())
        read, written = int(fields["read_bytes"]), int(fields["write_bytes"])
    except (OSError, KeyError, ValueError):
        read = written = None
    return _Sample(
        time.perf_counter(),
        time.process_time(),
        memory.current_rss_bytes,
        memory.peak_rss_bytes,
        read,
        written,
    )


def _snapshot(inputs: Path, scratch: Path) -> RuntimeSettings:
    # Validate the source batch together, then isolate only the eight scoring heads.
    deadline = ShutdownDeadline.start(180.0)

    def check() -> None:
        if deadline.expired:
            raise _Rejected("input_copy_timeout")

    with ExitStack() as readers:
        for name in company_capture._CONFIG_FILES:
            relative = Path("config") / f"{name}.json"
            company_capture._copy(inputs / relative, scratch / relative, 16 * 1024**2, readers, check)
        batch = ReadShare(DataPaths(inputs / "data").share, check=check)
        if batch is None:
            raise _Rejected("missing_shared_models")
        models = tuple(item for item in batch.files if item.path.startswith("models/"))
        if len(models) != 2 * len(SCORING_PROFILE_IDS) * len(_STRATEGIES):
            raise _Rejected("incomplete_shared_models")
        UpdateShare(DataPaths(scratch / "data").share, models, batch.cutoff, check=check)
    settings = LoadCompanyReplayRuntimeSettings(scratch / "config/runtime.json")
    if settings.project_root != scratch or settings.data_paths.root != scratch / "data":
        raise _Rejected("configuration_outside_copy")
    return settings


def _score(
    model: PerformanceProfileWorkload, settings: RuntimeSettings, cache: BoundedLruCache[object],
) -> tuple[ScoredLocalProjection, ...]:
    strategy = LoadStrategySettings(settings.strategy_config_path, scoring_profile=model.profile.profile_id)
    close = model.features[0].observed_at.replace(hour=15, minute=0, second=0, microsecond=0)
    state = pipeline_workload._ProfileReplay(
        pipeline_workload.PipelineReplayWorkload(
            replace(model, config_version=f"{settings.config_version}+{strategy.strategy_version}"), strategy,
        ),
        cache,
        pipeline_workload._ReplayClock(close),
        factor_reuse=False,
        scoring_candidate="baseline",
        industry_prediction=None,
    )
    state.change("quote_time")
    state.run()
    if tuple(item.local.strategy for item in state.projections) != _STRATEGIES:
        raise _Rejected("missing_strategy")
    results = []
    for projection in state.projections:
        native = projection.native_input
        requested = frozenset(native.requested_codes)
        directed = tuple(quote for quote in state.quotes if quote.code in requested)
        if (
            not projection.input_quality.publishable or not projection.production_authority
            or native.evaluated_at != close or native.preview_context is not None
            or len(native.market_features) != len(state.quotes) or not requested
            or len(directed) != len(requested) or len(native.candidate_features) != len(requested)
        ):
            raise _Rejected(f"{model.profile.profile_id}_{native.strategy.value}_incomplete_projection")
        results.append(replace(
            projection,
            discovery_at=close,
            discovery_version=state.version,
            replay_market_quotes=state.quotes,
            replay_directed_quotes=directed,
        ))
    return tuple(results)


@dataclass(frozen=True)
class _Expected:
    local: ScoredFreeze
    capture: ReplayCapture


@dataclass(frozen=True)
class _Profile:
    name: ScoringProfileId
    root: Path
    heads: tuple[_Expected, ...]
    traces: SQLiteFreezeTraceIndex
    observer: AsyncFreezeObserver[FreezeObservation]


def _profile(
    settings: RuntimeSettings,
    paths: DataPaths,
    name: ScoringProfileId,
    projections: tuple[ScoredLocalProjection, ...],
    pending: list[_Pending],
) -> _Profile:
    root = paths.research(name)
    queue_size = settings.pipeline.event_queue_size
    traces = SQLiteFreezeTraceIndex(
        root,
        limits=ResearchTraceLimits(events_per_trade_date=max(2048, queue_size * 4)),
        sqlite_policy=BuildSQLitePolicy(settings),
    )
    observer = AsyncFreezeObserver[FreezeObservation](
        (traces.record,),
        capacity=max(1, min(16, queue_size)),
        thread_name=f"synthetic-close-{name}",
        prepare=FreezeObservation.materialize,
    )
    heads = []
    for projection in projections:
        if projection.discovery_at is None or projection.discovery_version is None:
            raise _Rejected("discovery_missing")
        pending.append((observer, _observation(projection)))
        expected = ReplayCapture(
            projection.native_input,
            projection.local.sequence,
            projection.discovery_at,
            projection.discovery_version,
            None,
            None,
            projection.replay_market_quotes,
            projection.replay_directed_quotes,
        )
        heads.append(_Expected(projection.local, expected))
    return _Profile(
        name,
        root,
        tuple(heads),
        traces,
        observer,
    )


def _observation(projection: ScoredLocalProjection) -> FreezeObservation:
    build = PrepareResearchAuditFactory(projection)
    return FreezeObservation(
        BuildFreezeCommitted(projection.local), None, audit_factory=partial(build, projection.local),
    )


def _deliver(
    profiles: tuple[_Profile, ...], pending: list[_Pending], timeout: float, report: dict[str, object],
) -> bool:
    for profile in profiles:
        profile.traces.initialize()
    try:
        for profile in profiles:
            profile.observer.start()
        ready = _sample()
        # Offer both heads to every queue before waiting for any one writer.
        accepted = tuple(observer.offer(event) for observer, event in pending)
        pending.clear()
        offered = _sample()
        deadline = ShutdownDeadline.start(300.0)
        drained = tuple(profile.observer.wait_idle(deadline.remaining_seconds()) for profile in profiles)
        finished = _sample()
    finally:
        stop = ShutdownDeadline.start(timeout)
        stopped = tuple(profile.observer.stop(deadline=stop).completed for profile in profiles)
    statuses = tuple(profile.observer.status() for profile in profiles)
    report.update(
        enqueue=offered.since(ready),
        enqueue_through_drain=finished.since(ready),
        queues={profile.name: asdict(status) for profile, status in zip(profiles, statuses, strict=True)},
        drained=all(drained),
        stopped=all(stopped),
    )
    if not all(stopped):
        raise _Rejected("observer_still_running")
    return all(accepted) and all(drained) and all(
        status.completed_count == status.accepted_count == 2
        and not status.consumer_failure_count and not status.rejected_count and not status.depth
        for status in statuses
    )


def _verify(profile: _Profile, expected: _Expected) -> tuple[str, int]:
    local = expected.local
    event = profile.traces.get(local.version, trade_date=local.trade_date)
    if event is None or event.research_audit is None or event.event.freeze_hash != local.content_hash:
        raise _Rejected("missing_or_inconsistent_event")
    if event.replay_issue or not event.replay_digest:
        raise _Rejected(event.replay_issue or "missing_attachment")
    restored = replay_capture.ReadReplayCapture(profile.root, local.trade_date, event.replay_digest)
    if restored != expected.capture:
        raise _Rejected("attachment_content_mismatch")
    path = replay_capture._file(profile.root, local.trade_date, event.replay_digest)
    return event.replay_digest, path.stat().st_size


def _read_back(profiles: tuple[_Profile, ...], report: dict[str, object]) -> bool:
    started = _sample()
    digests: set[str] = set()
    heads: list[dict[str, object]] = []
    files = 0
    attachment_bytes = 0
    sizes = {}
    for profile in profiles:
        attachments = tuple(path.stat().st_size for path in (profile.root / "replay").glob("*.bin") if path.is_file())
        files += len(attachments)
        attachment_bytes += sum(attachments)
        sizes[profile.name] = {
            "files": len(attachments),
            "attachment_bytes": sum(attachments),
            "trace_and_sidecar_bytes": sum(
                path.stat().st_size for path in (profile.root / "traces").iterdir() if path.is_file()
            ),
        }
        for expected in profile.heads:
            head: dict[str, object] = {
                "profile": profile.name,
                "strategy": expected.local.strategy.value,
                "market_rows": len(expected.capture.market_quotes),
                "directed_rows": len(expected.capture.directed_quotes),
                "selected": sum(item.selected for item in expected.local.items),
            }
            try:
                digest, size = _verify(profile, expected)
            except _Rejected as exc:
                head["failure"] = str(exc)
            except (OSError, sqlite3.Error, RuntimeError, TypeError, ValueError) as exc:
                head["failure"] = type(exc).__name__
            else:
                digests.add(digest)
                head.update(sha256=digest, attachment_bytes=size)
            heads.append(head)
    report.update(
        heads=heads,
        files=files,
        attachment_bytes=attachment_bytes,
        profile_sizes=sizes,
        verified=len(digests),
        readback=_sample().since(started),
    )
    return files == len(digests) == len(heads) == 8


def _run(inputs: Path, output: Path, rows: int | None, report: dict[str, object]) -> bool:
    for directory in (inputs, output):
        if ExternalPath(directory, "directory") != directory or directory.resolve() != directory:
            raise _Rejected("indirect_directory")
    if inputs.is_relative_to(output) or output.is_relative_to(inputs) or not inputs.is_dir():
        raise _Rejected("independent_inputs_required")
    output.mkdir(mode=0o700)
    with TemporaryDirectory(dir=output, prefix=".fixture-") as temporary:
        settings = _snapshot(inputs, Path(temporary))
        maximum = settings.performance_budgets.workload.market_rows
        count = maximum if rows is None else rows
        if not 1 <= count <= min(maximum, 12000):
            raise _Rejected("invalid_population")
        prepared = performance._prepare_profiles(settings, SCORING_PROFILE_IDS, settings.config_path, replay_rows=count)
        report.update(
            config_version=settings.config_version,
            source_sha256=performance._source_digest(Path(performance.__file__).resolve().parents[2]),
            models=performance._project_profile_loads(prepared.profiles),
            market_rows=count,
            configured_market_rows=maximum,
            disk_medium=settings.disk_medium,
            process_peak_budget_bytes=settings.performance_budgets.memory.process_peak_rss_bytes,
            attachment_limit_bytes=replay_capture._MAX_COMPRESSED_BYTES,
            profile_day_limit_bytes=replay_capture._MAX_DAY_BYTES,
        )
        if tuple(item.profile.profile_id for item in prepared.workloads) != SCORING_PROFILE_IDS:
            raise _Rejected("model_unavailable")
        scoring = _sample()
        cache = BoundedLruCache[object](settings.market_data.cache_policy)
        try:
            scored = tuple(_score(item, settings, cache) for item in prepared.workloads)
        finally:
            cache.stop()
        del cache, prepared
        audit = _sample()
        report["scoring_and_history"] = audit.since(scoring)
        pending: list[_Pending] = []
        paths = DataPaths(output)
        profiles = tuple(
            _profile(
                settings,
                paths,
                name,
                projections,
                pending,
            )
            for name, projections in zip(SCORING_PROFILE_IDS, scored, strict=True)
        )
        # Keep only the original inputs and local results needed for exact readback.
        del scored
        report["audit_preparation"] = _sample().since(audit)
        delivered = _deliver(profiles, pending, settings.pipeline.shutdown_timeout_seconds, report)
        verified = _read_back(profiles, report)
        report["capture_complete"] = delivered and verified
        return delivered and verified


def Main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--inputs", required=True, type=Path,
                        help="external root containing config/ and data/share/ with manifest.json and all eight model pairs")
    parser.add_argument("--output-dir", required=True, type=Path, help="new external directory for synthetic traces")
    parser.add_argument("--rows", type=int, help="bounded fixture size, defaults to the configured market population")
    args = parser.parse_args()
    start = _sample()
    report: dict[str, object] = {
        "scope": "synthetic_quotes_external_model_copies_local_research_writers",
        "model_origin_verified": False,
        "production_authority": False,
        "formal_freeze": False,
        "company_and_reference_evidence": False,
        "release_acceptance": False,
        "worker_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
    }
    try:
        passed = _run(args.inputs, args.output_dir, args.rows, report)
    except _Rejected as exc:
        passed = False
        report["failure"] = str(exc)
    except (OSError, ImportError, sqlite3.Error, TypeError, RuntimeError, ValueError) as exc:
        passed = False
        report["failure"] = type(exc).__name__
    end = _sample()
    report["overall"] = end.since(start)
    budget = report.get("process_peak_budget_bytes")
    if isinstance(budget, int):
        report["within_peak_budget"] = end.peak <= budget
        passed = passed and end.peak <= budget
    print(json.dumps({"status": "passed" if passed else "failed", "summary": report}, allow_nan=False))
    return 0 if passed else 1


__all__ = ["Main"]
