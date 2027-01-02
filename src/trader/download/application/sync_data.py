"""Sequential data synchronization with independent results and one prepared population."""

from collections.abc import Callable
from concurrent.futures import CancelledError
from dataclasses import dataclass
from datetime import datetime
from typing import Literal

from trader.download.application.download_failure import DownloadFailurePort
from trader.download.domain.company_evidence import CompanyDatabaseIncompatibleError, CompanyDatabaseRole
from trader.download.domain.company_sync import CompanySyncRoundRebuildBlocked, CompanySyncRoundResult
from trader.download.domain.download_failure import DownloadFailureContext, DownloadValidationFailure
from trader.download.domain.history_maintenance import HistoryMaintenanceStatus
from trader.download.domain.prepared_reference import PreparedReference

SyncTarget = Literal["all", "history", "company"]


class SyncDatabaseError(RuntimeError):
    """Database failure translated by a synchronization adapter."""

    def __init__(self, category: str) -> None:
        super().__init__(category)
        self.category = category


def _failure_category(error: BaseException) -> str:
    if isinstance(error, DownloadValidationFailure):
        return str(error)
    if isinstance(error, (SyncDatabaseError, CompanySyncRoundRebuildBlocked)):
        return error.category
    return type(error).__name__


@dataclass(frozen=True)
class SyncTaskResult:
    task: Literal["history", "company"]
    status: Literal["completed", "pending", "failed", "cancelled"]
    reason: str | None = None
    company: CompanySyncRoundResult | None = None
    history: HistoryMaintenanceStatus | None = None
    incompatible_company_database: CompanyDatabaseRole | None = None


@dataclass(frozen=True)
class DownloadExport:
    files: tuple[str, ...]
    changed: tuple[str, ...]
    cutoff: datetime
    company_published_at: datetime
    reference_completed_at: datetime


@dataclass(frozen=True)
class SyncResult:
    tasks: tuple[SyncTaskResult, ...]
    failure: str | None = None
    cancelled: bool = False
    export: DownloadExport | None = None

    @property
    def exit_code(self) -> int:
        if self.cancelled:
            return 130
        return 1 if self.failure or any(task.status != "completed" for task in self.tasks) else 0


@dataclass(frozen=True)
class SyncData:
    prepare: Callable[[], PreparedReference]
    history: Callable[[PreparedReference], HistoryMaintenanceStatus]
    company: Callable[[PreparedReference], CompanySyncRoundResult]
    cancelled: Callable[[], bool]
    failures: DownloadFailurePort | None = None
    export: Callable[[PreparedReference, str], DownloadExport] | None = None

    def execute(self, target: SyncTarget) -> SyncResult:
        if target not in ("all", "history", "company"):
            raise ValueError("sync_target_invalid")
        tasks: list[SyncTaskResult] = []
        try:
            if self.cancelled():
                return SyncResult((), cancelled=True)
            try:
                reference = self.prepare()
                if not reference.eligible_universe:
                    raise ValueError("sync_population_empty")
            except (CancelledError, OSError, RuntimeError, ValueError) as exc:
                if self.cancelled():
                    return SyncResult((), cancelled=True)
                if self.failures is not None:
                    self.failures(DownloadFailureContext("reference_preparation"), exc)
                return SyncResult((), failure=f"preparation_{_failure_category(exc)}")
            selected: tuple[Literal["history", "company"], ...] = (
                ("history", "company") if target == "all" else (target,)
            )
            for task in selected:
                if self.cancelled():
                    return SyncResult(tuple(tasks), cancelled=True)
                try:
                    result = self._execute_task(task, reference)
                    tasks.append(result)
                    if result.status == "cancelled":
                        return SyncResult(tuple(tasks), cancelled=True)
                except CompanyDatabaseIncompatibleError as exc:
                    if self.cancelled():
                        tasks.append(SyncTaskResult(task, "cancelled", incompatible_company_database=exc.database_role))
                        return SyncResult(tuple(tasks), cancelled=True)
                    if self.failures is not None:
                        self.failures(DownloadFailureContext(f"{task}_synchronization"), exc)
                    tasks.append(SyncTaskResult(task, "failed", "CompanyDatabaseIncompatibleError",
                                               incompatible_company_database=exc.database_role))
                except (CancelledError, OSError, RuntimeError, ValueError) as exc:
                    if self.cancelled():
                        tasks.append(SyncTaskResult(task, "cancelled"))
                        return SyncResult(tuple(tasks), cancelled=True)
                    if self.failures is not None:
                        self.failures(DownloadFailureContext(f"{task}_synchronization"), exc)
                    tasks.append(SyncTaskResult(task, "failed", _failure_category(exc)))
            company = tasks[-1].company
            if self.cancelled():
                return SyncResult(tuple(tasks), cancelled=True)
            if self.export is None or company is None or not company.publication_hash or company.budget_exhausted:
                return SyncResult(tuple(tasks))
            # A pending supplier step does not invalidate already published facts.
            # Preserve the original task status and never project uncommitted rows.
            try:
                exported = self.export(reference, company.publication_hash)
            except (CancelledError, OSError, RuntimeError, ValueError, OverflowError) as exc:
                if self.cancelled():
                    return SyncResult(tuple(tasks), cancelled=True)
                if self.failures is not None:
                    self.failures(DownloadFailureContext("shared_export"), exc)
                return SyncResult(tuple(tasks), failure="shared_export_failed")
            return SyncResult(tuple(tasks), export=exported)
        except KeyboardInterrupt:
            return SyncResult(tuple(tasks), cancelled=True)

    def _execute_task(
        self, task: Literal["history", "company"], reference: PreparedReference
    ) -> SyncTaskResult:
        if task == "history":
            history = self.history(reference)
            stopped = history.state == "cancelled" or self.cancelled()
            ready = not history.needs_retry
            return SyncTaskResult(
                task, "cancelled" if stopped else "failed" if history.state in {"failed", "blocked"}
                else "completed" if ready else "pending", reason=history.reason, history=history
            )
        company = self.company(reference)
        stopped = self.cancelled() or company.cancelled
        reason = "task:cancelled" if stopped else company.retry_reason
        return SyncTaskResult(
            task, "cancelled" if stopped else "pending" if reason else "completed",
            reason=reason, company=company,
        )


__all__ = ["DownloadExport", "SyncData", "SyncDatabaseError", "SyncResult", "SyncTarget", "SyncTaskResult"]
