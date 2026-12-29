"""Capture one trading day's inputs and isolate each actual fallback before locking its predictions."""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from datetime import date, datetime, time
from pathlib import Path
from tempfile import TemporaryDirectory

from trader.download.infra.reference_index import SQLiteReferenceIndex
from trader.infra.atomic_files.json import SyncDirectory
from trader.infra.clock.shanghai import InShanghaiTime
from trader.infra.process_lock import ProcessLock, ProcessLockError
from trader.infra.serialization.fields import IsSha256Text
from trader.infra.settings.data_paths import DataPaths
from trader.infra.sqlite_connection import SQLiteConnectionOptions, SQLiteSession, SQLiteTransaction
from trader.infra.sqlite_policy import SQLiteIoPolicy
from trader.recommendation.domain.outcomes.prediction_target import PredictionTarget
from trader.recommendation.domain.scoring.profile_identity import SCORING_PROFILE_IDS, ScoringProfileId
from trader.recommendation.infra.persistence.replay_capture import CopyReplayCapture
from trader.training.application.company_replay import (
    CompanyCaptureError,
    CompanyCaptureReport,
    FallbackPredictionRequest,
    FallbackVerification,
)
from trader.training.application.daily_predictions import PredictionGroup
from trader.training.application.research_commands import CompanyCaptureCommand
from trader.training.application.terminal_holdout_execution import ResearchCancelledError
from trader.training.infra.research.company_capture import CaptureCompanyInputs
from trader.training.infra.research.company_replay_evidence import (
    CompanyReplayEvidenceReader,
    FallbackSources,
    PredictionLockName,
)
from trader.training.infra.research.company_replay_history import ReplayDatabaseStamp

_MAX_DATABASE_BYTES = 1024**3
_BACKUP_SECONDS = 180
_SOURCE_ERRORS = (OSError, sqlite3.Error, ValueError, RuntimeError, OverflowError)


class DailyCompanyEvidence:
    """Share one pre-close capture. A later strategy never has to reuse an earlier strategy's database copy."""

    def __init__(
        self, data_root: Path, candidate: Path, config_dir: Path, *, history_root: Path,
        sqlite_policy: SQLiteIoPolicy, now: Callable[[], datetime], monotonic: Callable[[], float],
        cancel_requested: Callable[[], bool],
    ) -> None:
        self._sources = DataPaths(data_root)
        self._candidate = candidate
        self._config = config_dir
        self._history = history_root
        self._policy = sqlite_policy
        self._now = now
        self._monotonic = monotonic
        self._cancel_requested = cancel_requested

    def _check(self) -> None:
        if self._cancel_requested():
            raise ResearchCancelledError("research_cancelled")

    def is_trading_day(self, day: date) -> bool:
        """Use the published calendar even on a closed day with no new observation."""
        self._check()
        try:
            path = self._sources.reference_database
            ReplayDatabaseStamp(path)
            reference = SQLiteReferenceIndex(path, sqlite_policy=self._policy).read()
            self._check()
            if (
                reference is None or reference.checked_at > InShanghaiTime(self._now())
                or not reference.open_dates[0] <= day <= reference.open_dates[-1]
            ):
                raise CompanyCaptureError("candidate_capture_calendar_unavailable")
            return day in reference.open_dates
        except (InterruptedError, CompanyCaptureError):
            raise
        except _SOURCE_ERRORS as exc:
            raise CompanyCaptureError("candidate_capture_calendar_unavailable") from exc

    def _require_directory(self, directory: Path) -> None:
        if (
            directory.resolve() != directory or not self._sources.root.is_absolute() or not self._history.is_absolute()
            or directory.is_relative_to(self._sources.root) or self._sources.root.is_relative_to(directory)
            or self._history.is_relative_to(self._sources.root) or self._sources.root.is_relative_to(self._history)
            or self._history.is_relative_to(directory) or directory.is_relative_to(self._history)
        ):
            raise CompanyCaptureError("candidate_capture_paths_invalid")

    def capture(self, directory: Path) -> CompanyCaptureReport:
        self._check()
        try:
            self._require_directory(directory)
            return CaptureCompanyInputs(
                CompanyCaptureCommand(self._sources.root, self._candidate, directory),
                self._config, self._policy, self._now, self._monotonic, self._cancel_requested,
            )
        except (InterruptedError, CompanyCaptureError):
            raise
        except _SOURCE_ERRORS as exc:
            self._check()
            raise CompanyCaptureError("candidate_capture_inputs_unavailable") from exc

    def lock(self, group: PredictionGroup) -> FallbackVerification:
        """Publish only a complete, independently reconstructed bundle. Failed attempts leave no visible group."""
        self._check()
        try:
            session, profile, target = group.session, group.profile, group.target
            day, directory = session.day, session.directory
            now = InShanghaiTime(self._now())
            if now.date() != day or now.time() < time(15):
                return FallbackVerification("prediction_lock_outside_signal_day")
            bundle = self._bundle(directory, day, profile, target, session.adoption)
            guard = bundle.with_name(f".{bundle.name}.lock")
            if guard.is_symlink() or guard.exists() and (not guard.is_file() or guard.stat().st_nlink != 1):
                return FallbackVerification("prediction_lock_invalid")
            with ProcessLock(guard, label="daily company evidence"):
                if bundle.exists():
                    path = bundle / PredictionLockName(day, profile, target.strategy)
                    if path.is_symlink() or not path.is_file():
                        return FallbackVerification("prediction_lock_missing")
                    return self._review(bundle, group, None)
                with TemporaryDirectory(dir=bundle.parent, prefix=".signal-") as temporary:
                    staging = Path(temporary) / "evidence"
                    staging.mkdir(mode=0o700)
                    gap = self._copy_signal(staging, day, profile, target)
                    if gap:
                        return FallbackVerification(gap)
                    result = self._review(staging, group, None)
                    if result.failure_reason or result.prediction_review is None:
                        return result
                    self._check()
                    current = InShanghaiTime(self._now())
                    if current.date() != day or current < result.prediction_review.locked_at:
                        return FallbackVerification("prediction_lock_outside_signal_day")
                    if bundle.exists() or bundle.resolve() != bundle:
                        return FallbackVerification("prediction_lock_conflict")
                    staging.rename(bundle)
                    SyncDirectory(bundle.parent)
                    SyncDirectory(directory)
                    return result
        except InterruptedError:
            raise
        except ProcessLockError:
            return FallbackVerification("prediction_lock_busy")
        except TimeoutError:
            return FallbackVerification("prediction_snapshot_timeout")
        except _SOURCE_ERRORS:
            self._check()
            return FallbackVerification("prediction_snapshot_unavailable")

    def check(self, group: PredictionGroup, lock_sha256: str) -> FallbackVerification:
        """Reopen only the saved signal and the independent history after the original window matures."""
        self._check()
        try:
            if not IsSha256Text(lock_sha256):
                return FallbackVerification("prediction_lock_mismatch")
            session = group.session
            bundle = self._bundle(session.directory, session.day, group.profile, group.target, session.adoption)
            if not bundle.is_dir():
                return FallbackVerification("prediction_lock_missing")
            return self._review(bundle, group, lock_sha256)
        except InterruptedError:
            raise
        except _SOURCE_ERRORS:
            self._check()
            return FallbackVerification("prediction_evidence_unavailable")

    def _bundle(
        self, directory: Path, day: date, profile: ScoringProfileId, target: PredictionTarget, pin: str,
    ) -> Path:
        self._require_directory(directory)
        if profile not in SCORING_PROFILE_IDS or not IsSha256Text(pin):
            raise ValueError("prediction_scope_invalid")
        inputs = directory / "inputs" / day.isoformat()
        bundle = directory / "signals" / f"{day.isoformat()}-{profile}-{target.strategy.value}"
        if inputs.resolve(strict=True) != inputs or bundle.is_symlink() or bundle.resolve() != bundle:
            raise ValueError("prediction_path_invalid")
        return bundle

    def _review(self, root: Path, group: PredictionGroup, pin: str | None) -> FallbackVerification:
        session = group.session
        reader = CompanyReplayEvidenceReader(
            root, sqlite_policy=self._policy, cancel_requested=self._cancel_requested,
            fallback_sources=FallbackSources(session.directory, self._history, group),
        )
        audit = reader.inspect_input(session.day, group.profile, group.target)
        if audit.committed_at is not None and audit.committed_at > InShanghaiTime(self._now()):
            return FallbackVerification("fallback_commit_in_future")
        return reader.verify_fallback(audit, group.target, session.adoption, FallbackPredictionRequest(self._now, pin))

    def _copy_signal(
        self, root: Path, day: date, profile: ScoringProfileId, target: PredictionTarget,
    ) -> str | None:
        # A WAL backup includes committed pages even if the running publisher has not checkpointed yet.
        paths = DataPaths(root)
        deadline = self._monotonic() + _BACKUP_SECONDS

        def check_copy() -> None:
            self._check()
            if self._monotonic() >= deadline:
                raise TimeoutError("prediction_snapshot_timeout")

        for destination, missing in (
            (paths.recommendation(profile) / "freeze.sqlite3", "freeze_missing"),
            (paths.research(profile) / "traces" / f"{day.isoformat()}.sqlite3", "research_trace_missing"),
        ):
            source = self._sources.root / destination.relative_to(root)
            if not source.is_file():
                return missing
            self._backup(source, destination, deadline)
        # Resolve the local parent's attachment from the copied trace. Never scan the active replay directory.
        reader = CompanyReplayEvidenceReader(root, sqlite_policy=self._policy, cancel_requested=self._cancel_requested)
        audit = reader.inspect_input(day, profile, target)
        if audit.commit_kind is None:
            return audit.failure_reasons[0] if audit.failure_reasons else "freeze_unavailable"
        if audit.commit_kind != "close_fallback":
            return "fallback_record_required"
        if not audit.replay_digest:
            return audit.replay_issue or (audit.failure_reasons[0] if audit.failure_reasons else "replay_inputs_not_recorded")
        try:
            CopyReplayCapture(
                self._sources.research(profile), paths.research(profile), day, audit.replay_digest, check=check_copy,
            )
        except FileNotFoundError:
            return "replay_capture_missing"
        check_copy()
        for path in (paths.recommendation(profile), paths.research(profile), root / "recommendation", root / "research"):
            SyncDirectory(path)
        return None

    def _backup(self, source: Path, destination: Path, deadline: float) -> None:
        def clock() -> float:
            self._check()
            return self._monotonic()

        self._check()
        ReplayDatabaseStamp(source)
        destination.parent.mkdir(mode=0o700, parents=True)
        with (
            SQLiteSession(source, SQLiteConnectionOptions(read_only=True), sqlite_policy=self._policy) as reader,
            SQLiteTransaction(reader),
            SQLiteSession(destination, sqlite_policy=self._policy) as copy,
        ):
            pages = reader.run("PRAGMA page_count").require_one()[0]
            size = reader.run("PRAGMA page_size").require_one()[0]
            if not 0 < pages * size <= _MAX_DATABASE_BYTES:
                raise ValueError("prediction_snapshot_size_invalid")
            reader.backup_to(copy, deadline=deadline, monotonic=clock)
            # Leave no WAL or SHM creation for verification of the immutable group.
            if copy.run("PRAGMA journal_mode=DELETE").require_one()[0] != "delete":
                raise ValueError("prediction_snapshot_journal_invalid")
        SyncDirectory(destination.parent)


__all__ = ["DailyCompanyEvidence"]
