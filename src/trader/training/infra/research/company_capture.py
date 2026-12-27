"""Capture local inputs before discovery without changing the running recommender."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
from collections.abc import Callable
from contextlib import ExitStack
from datetime import datetime, time
from pathlib import Path
from tempfile import TemporaryDirectory

from trader.download.infra.company_facts_reader import SQLiteCompanyEvidenceReader
from trader.download.infra.current_industry_publication import CurrentIndustryCache
from trader.download.infra.reference_index import SQLiteReferenceIndex
from trader.infra.atomic_files.json import SyncDirectory
from trader.infra.clock.shanghai import InShanghaiTime
from trader.infra.regular_file import OpenRegularFile
from trader.infra.serialization.sealing import PublishImmutable
from trader.infra.settings.data_paths import DataPaths
from trader.infra.sqlite_policy import SQLiteIoPolicy
from trader.infra.sqlite_publication import VerifySQLiteFile
from trader.recommendation.domain.publication.model_use import PredictionDates
from trader.recommendation.domain.publication.models import Strategy
from trader.recommendation.domain.scoring.profile_identity import SCORING_PROFILE_IDS
from trader.recommendation.infra.market_data.published_company_research import PublishedCompanyResearch
from trader.recommendation.infra.scoring.company_replay_publications import VerifyCapturedCompanyPair
from trader.recommendation.infra.scoring.company_replay_runtime import (
    LoadCompanyReplayRuntimeSettings,
    VerifyCompanyReplayModels,
)
from trader.recommendation.infra.settings.loading import LoadProfileStrategySettings
from trader.training.application.company_replay import CompanyCaptureError, CompanyCaptureReport
from trader.training.application.research_commands import CompanyCaptureCommand
from trader.training.application.terminal_holdout_execution import ResearchCancelledError
from trader.training.domain.model_publication import ModelPublicationIdentity
from trader.training.infra.research.company_replay_reference import SelectReplaySecurities

_CONFIG_FILES = (
    "runtime", "cache", "delivery", "scheduler", "market_data", "performance", "sqlite", "deepseek",
    "strategy", "selection", "filter", "scoring", "risk", "long", "features", "training", "long_watchlist",
    "history_quotes", "download", "research", "cost",
)
_MIB = 1024**2


def CaptureCompanyInputs(
    command: CompanyCaptureCommand,
    config_dir: Path,
    sqlite_policy: SQLiteIoPolicy,
    now: Callable[[], datetime],
    monotonic: Callable[[], float],
    cancel_requested: Callable[[], bool],
) -> CompanyCaptureReport:
    """Observe and adopt a real candidate in isolation. Never accept a caller-supplied business date."""
    started = InShanghaiTime(now())
    deadline = monotonic() + 180

    def stopped() -> bool:
        return cancel_requested() or monotonic() >= deadline

    def check() -> None:
        if cancel_requested():
            raise ResearchCancelledError("research_cancelled")
        current = InShanghaiTime(now())
        if monotonic() >= deadline:
            raise CompanyCaptureError("candidate_capture_deadline")
        if not started <= current < datetime.combine(started.date(), time(15), started.tzinfo):
            raise CompanyCaptureError("candidate_capture_outside_window")

    check()
    sources = DataPaths(command.data_root)
    parent = command.output_dir / "inputs"
    destination = parent / started.date().isoformat()
    if (
        parent.resolve() != parent.absolute() or destination.exists() or destination.is_symlink()
        or command.candidate.samefile(sources.company)
    ):
        raise CompanyCaptureError("candidate_capture_paths_invalid")
    parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with TemporaryDirectory(dir=parent, prefix=".capture-") as temporary, ExitStack() as readers:
        root = Path(temporary) / "day"
        root.mkdir(mode=0o700)
        databases = (
            (sources.reference_database, root / "reference.sqlite3"),
            (sources.reference / "industry.sqlite3", root / "industry.sqlite3"),
            (sources.company, root / "current" / "company_published.sqlite3"),
            (command.candidate, root / "candidate" / "company_published.sqlite3"),
        )
        for source, copy in databases:
            _require_checkpoint(source)
            _copy(source, copy, 1024 * _MIB, readers, check)
            if copy.name == "company_published.sqlite3":
                _copy(Path(f"{source}.sha256"), Path(f"{copy}.sha256"), 4096, readers, check)
                VerifySQLiteFile(copy, sqlite_policy=sqlite_policy, check=check, file_only=True)
        for section in _CONFIG_FILES:
            name = f"{section}.json"
            _copy(config_dir / name, root / "config" / name, 16 * _MIB, readers, check)
        for profile in SCORING_PROFILE_IDS:
            for strategy in ("tomorrow", "d25"):
                for filename in ("metadata.json", "model.json"):
                    relative = Path(profile) / strategy / filename
                    _copy(sources.models / relative, root / "models" / relative, 160 * _MIB, readers, check)
        try:
            report = _adopt(root, sqlite_policy, now, monotonic, stopped, check)
        except sqlite3.Error as exc:
            raise CompanyCaptureError("candidate_capture_database_unreadable") from exc
        for source, _ in databases:
            _require_checkpoint(source)
        # Verify all descriptors together, including files copied before the preload started.
        readers.close()
        check()
        if destination.exists() or destination.is_symlink() or parent.resolve() != parent.absolute():
            raise CompanyCaptureError("candidate_capture_output_conflict")
        root.rename(destination)
        SyncDirectory(parent)
        return report


def _require_checkpoint(path: Path) -> None:
    wal = Path(f"{path}-wal")
    journal = Path(f"{path}-journal")
    if journal.exists() or journal.is_symlink() or wal.is_symlink() or (wal.exists() and wal.stat().st_size):
        raise CompanyCaptureError("candidate_capture_pending_transaction")


def _copy(source: Path, target: Path, maximum: int, readers: ExitStack, check: Callable[[], None]) -> None:
    check()
    if source.resolve(strict=True) != source.absolute():
        raise CompanyCaptureError("candidate_capture_indirect_source")
    stream = readers.enter_context(OpenRegularFile(source, maximum_bytes=maximum, check=check))
    target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with target.open("xb") as output:
        while block := stream.read(_MIB):
            output.write(block)
        if not output.tell():
            raise CompanyCaptureError("candidate_capture_empty_source")
        output.flush()
        os.fsync(output.fileno())


def _adopt(
    root: Path, sqlite_policy: SQLiteIoPolicy, now: Callable[[], datetime], monotonic: Callable[[], float],
    stopped: Callable[[], bool], check: Callable[[], None],
) -> CompanyCaptureReport:
    at = InShanghaiTime(now())
    observation = SQLiteReferenceIndex(root / "reference.sqlite3", sqlite_policy=sqlite_policy).read_as_of(at)
    if (
        observation is None or not observation.reference.industry_version
        or observation.completed_at.date() != at.date() or observation.completed_at > at
        or at.date() not in observation.reference.open_dates
    ):
        raise CompanyCaptureError("candidate_capture_reference_missing")
    reference = observation.reference
    industries = CurrentIndustryCache(root / "industry.sqlite3", sqlite_policy=sqlite_policy)
    rows = industries.read_reference_rows(reference.checked_at)
    if not rows or any(row.data_version != reference.industry_version for row in rows):
        raise CompanyCaptureError("candidate_capture_industry_mismatch")
    runtime = LoadCompanyReplayRuntimeSettings(root / "config" / "runtime.json")
    strategies = LoadProfileStrategySettings(runtime.strategy_config_path, SCORING_PROFILE_IDS)
    policy = strategies[0].company_scoring
    age = strategies[0].long_research.financial_max_age_days
    if policy.enabled or any(
        item.company_scoring != policy or item.long_research.financial_max_age_days != age for item in strategies
    ):
        raise CompanyCaptureError("candidate_capture_policy_mismatch")
    codes = tuple(item.code for item in SelectReplaySecurities(reference))
    check()
    candidate = root / "candidate" / "company_published.sqlite3"
    reader = SQLiteCompanyEvidenceReader(candidate, event_policy=policy.events, sqlite_policy=sqlite_policy)
    research = PublishedCompanyResearch(
        reader, wall_clock=now, open_dates=lambda: reference.open_dates, monotonic=monotonic,
        company_policy=policy, financial_max_age_days=age, preload_settings=runtime.pipeline.company_preload,
        config_version=runtime.config_version, financial_scoring_reader=reader,
    )
    research.initialize(codes, cancelled=stopped)
    check()
    adoption = research.replay_adoption()
    status = research.status()
    if (
        adoption is None or status.last_error or status.entries != len(codes)
        or not at <= adoption.observed_at <= adoption.adopted_at <= InShanghaiTime(now())
    ):
        raise CompanyCaptureError("candidate_capture_preload_incomplete")
    try:
        original = VerifyCapturedCompanyPair(root, adoption, policy.events, sqlite_policy, stopped)
    except ValueError as exc:
        raise CompanyCaptureError("candidate_capture_publication_mismatch") from exc
    decoded_models: list[ModelPublicationIdentity] = []
    for strategy in strategies:
        try:
            decoded_models.extend(VerifyCompanyReplayModels(root, strategy, at, check))
        except CompanyCaptureError:
            raise
        except ValueError as exc:
            raise CompanyCaptureError("candidate_capture_model_mismatch") from exc
    check()
    payload = json.dumps({
        "publication": adoption.publication, "observed_at": adoption.observed_at.isoformat(),
        "adopted_at": adoption.adopted_at.isoformat(),
    }, sort_keys=True, separators=(",", ":")).encode()
    if not PublishImmutable(candidate.with_name("adoption.json"), payload, before_publish=check):
        raise CompanyCaptureError("candidate_capture_receipt_conflict")
    return CompanyCaptureReport(
        at.date(), adoption.observed_at, adoption.adopted_at, adoption.publication,
        hashlib.sha256(payload).hexdigest(), status.entries,
        reference.open_dates[-1], PredictionDates(Strategy.TOMORROW, at.date(), reference.open_dates),
        PredictionDates(Strategy.D25, at.date(), reference.open_dates),
        reference_identity=reference.identity,
        current_company_identity=original.identity,
        decoded_models=tuple(decoded_models),
    )


__all__ = ["CaptureCompanyInputs"]
