"""Public summary projection for the explicit sync command."""

from typing import Literal

from trader.download.application.progress_message import ProgressState
from trader.download.application.sync_data import DownloadExport, SyncResult, SyncTaskResult
from trader.download.entrypoints.history_maintenance_projection import ProjectHistoryMaintenanceStatus


def _status(result: SyncResult) -> Literal["cancelled", "failed", "completed", "pending"]:
    if result.cancelled:
        return "cancelled"
    if result.failure is not None or any(task.status == "failed" for task in result.tasks):
        return "failed"
    return "completed" if result.exit_code == 0 else "pending"


def ProjectDownloadExport(export: DownloadExport) -> dict[str, object]:
    return {
        "root": "share/",
        "cutoff": export.cutoff.isoformat(),
        "company_published_at": export.company_published_at.isoformat(),
        "reference_completed_at": export.reference_completed_at.isoformat(),
        "files": export.files,
        "changed": export.changed,
    }


def ProjectSyncResult(result: SyncResult) -> dict[str, object]:
    summary: dict[str, object] = {
        "status": _status(result),
        "failure": result.failure,
        "tasks": [_task(task) for task in result.tasks],
    }
    if result.export is not None:
        summary["export"] = ProjectDownloadExport(result.export)
    return summary


def FormatSyncExport(result: SyncResult) -> str | None:
    """Report the local export separately from the state of the source databases."""
    if result.failure == "shared_export_failed":
        return "共享文件导出失败，请勿将资料目录下的 share/ 用作本轮结果。"
    export = result.export
    if export is None:
        return None
    return (
        f"资料目录下的 share/ 已核验，共 {len(export.files)} 个文件，更新 {len(export.changed)} 个。"
        f"导出截止 {export.cutoff.isoformat(timespec='seconds')}，"
        f"公司正式发布时间 {export.company_published_at.isoformat(timespec='seconds')}，"
        f"参考完成时间 {export.reference_completed_at.isoformat(timespec='seconds')}。"
    )


def ProjectSyncTerminalState(result: SyncResult) -> ProgressState:
    """Distinguish a stopped company round from progress still waiting on work."""
    status = _status(result)
    if status == "cancelled":
        return "取消"
    if status == "failed":
        return "失败"
    if status == "completed":
        return "完成"
    companies = tuple(task.company for task in result.tasks if task.company is not None and task.status == "pending")
    if not companies:
        return "等待"
    steps = tuple(family.result for company in companies for family in company.families)
    if any(item.unknown_attempts or item.result.failure == "source_attempt_unconfirmed"
           for company in companies for item in company.families):
        return "阻塞"
    if any(company.budget_exhausted for company in companies):
        return "暂停"
    if not steps or any(step.can_continue or step.failure or step.pending_count is None for step in steps):
        return "待继续"
    return "待补证"


def _task(task: SyncTaskResult) -> dict[str, object]:
    summary: dict[str, object] = {"task": task.task, "status": task.status, "reason": task.reason}
    if task.incompatible_company_database is not None:
        summary["incompatible_company_store"] = task.incompatible_company_database.value
    if task.history is not None:
        summary["history"] = ProjectHistoryMaintenanceStatus(task.history)
    if task.company is not None:
        company = task.company
        summary.update(
            {
                "round_id": company.round_id,
                "observed_at": company.scope.cutoff.isoformat(),
                "requested_codes": len(company.scope.codes),
                "processing_complete": company.processing_complete,
                "business_complete": company.business_complete,
                "inputs_settled": company.inputs_settled,
                "partial_evidence": company.partial_evidence,
                "needs_retry": company.needs_retry,
                "paused": company.paused,
                "budget_exhausted": company.budget_exhausted,
                "publication_hash": company.publication_hash,
                "families": [
                    {
                        "family": item.family.value,
                        "steps": item.steps,
                        "accepted_inputs": item.accepted_inputs,
                        "request_slots_consumed": item.source_calls,
                        "unknown_attempts": item.unknown_attempts,
                        "replaced_attempts": item.replaced_attempts,
                        "observed_attempts": item.source_calls - item.unknown_attempts - item.replaced_attempts
                        if item.source_calls is not None and item.unknown_attempts is not None else None,
                        "processing_complete": item.result.processed_scope_complete,
                        "business_complete": item.result.business_complete,
                        "can_continue": item.result.can_continue,
                        "pending_count": item.result.pending_count,
                        "retry_after_seconds": item.result.retry_after_seconds,
                        "changed_codes": len(item.result.changed_codes),
                        "gaps": item.result.gaps,
                        "failure": item.result.failure,
                    }
                    for item in company.families
                ],
            }
        )
        latest = company.latest
        if latest is not None:
            gaps = latest.document_gaps
            summary["latest"] = {
                "ready": latest.ready,
                "requested_cutoff": latest.requested_cutoff.isoformat(),
                "financial_observed_stocks": latest.financial_observed_stocks,
                "financial_published_stocks": latest.financial_published_stocks,
                "financial_conflict_stocks": latest.financial_conflict_stocks,
                "financial_conflict_codes": latest.financial_conflict_codes,
                "financial_unverified_codes": gaps.financial_unverified_codes if gaps is not None else None,
                "financial_unmatched_codes": gaps.financial_unmatched_codes if gaps is not None else None,
                "document_download_pending": gaps.download_pending if gaps is not None else None,
                "document_extraction_pending": gaps.extraction_pending if gaps is not None else None,
                "financial_skipped_rows": latest.financial_skipped_rows,
                "financial_missing_values": latest.financial_missing_values,
                "announcement_complete": latest.announcement_complete,
                "pledge_accepted_pages": latest.pledge.accepted_pages if latest.pledge is not None else None,
                "unlock_accepted_pages": latest.unlock.accepted_pages if latest.unlock is not None else None,
            }
    return summary


__all__ = [
    "FormatSyncExport",
    "ProjectDownloadExport",
    "ProjectSyncResult",
    "ProjectSyncTerminalState",
]
