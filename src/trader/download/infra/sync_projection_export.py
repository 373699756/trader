"""Export sealed Company facts and the reference observation used by the same download."""

import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime

from trader.download.application.sync_data import DownloadExport
from trader.download.domain.company_events import CompanyEventPolicy
from trader.download.domain.prepared_reference import PreparedReference
from trader.download.infra.company_facts_index import SQLiteCompanyFactsIndex
from trader.download.infra.company_normalized_index import SQLiteCompanyNormalizedIndex
from trader.download.infra.company_review_projection import ReadCompanyReviewInputs
from trader.download.infra.company_review_queue import CompanyReviewQueue
from trader.download.infra.company_shared_projection import ReadCompanyProjection
from trader.download.infra.company_sync_io import CompanySyncIoBudget
from trader.download.infra.reference_shared_projection import ReadReferenceProjection
from trader.download.infra.share_inputs import ReadShareReference
from trader.download.infra.shared_projection_stage import DownloadProjectionFiles
from trader.infra.process_lock import ProcessLock
from trader.infra.settings.data_paths import DataPaths
from trader.infra.share_files import ReadShareDownload, UpdateShare
from trader.infra.sqlite_policy import SQLiteIoPolicy


@dataclass(frozen=True, slots=True)
class SyncProjectionExport:
    paths: DataPaths
    sqlite_policy: SQLiteIoPolicy
    event_policy: CompanyEventPolicy
    include_positives: bool
    clock: Callable[[], datetime]
    monotonic: Callable[[], float]
    cancelled: Callable[[], bool]

    @property
    def reviews(self) -> CompanyReviewQueue:
        return CompanyReviewQueue(self.paths.company.parent / "review_pending.json")

    def supplement_writer(self, budget: CompanySyncIoBudget) -> SQLiteCompanyNormalizedIndex:
        """Manual and targeted additions share the same sealed storage, without running material cleanup."""
        facts = SQLiteCompanyFactsIndex(
            self.paths.company, event_policy=self.event_policy, sqlite_policy=self.sqlite_policy,
            adoption_clock=self.clock, cancel_requested=budget.stopped, io_budget=budget,
        )
        return SQLiteCompanyNormalizedIndex(
            self.paths.company_sources, facts, event_policy=self.event_policy, sqlite_policy=self.sqlite_policy,
            cancel_requested=budget.stopped, io_budget=budget, clean_material=lambda: None,
        )

    def export(self, prepared: PreparedReference, publication: str) -> DownloadExport:
        return self._export(prepared, publication, None)

    def export_company(
        self, publication: str, *, has_pending_publication: Callable[[], bool], retain_meta: bool = False,
    ) -> DownloadExport:
        """Only a targeted intraday check can reuse the exact already distributed reference."""
        return self._export(None, publication, has_pending_publication, retain_meta=retain_meta)

    def _export(
        self, prepared: PreparedReference | None, publication: str, has_pending_publication: Callable[[], bool] | None,
        *, retain_meta: bool = False,
    ) -> DownloadExport:
        deadline = self.monotonic() + 180

        def stopped() -> bool:
            return self.cancelled() or self.monotonic() >= deadline

        def check() -> None:
            if self.cancelled():
                raise InterruptedError("download_export_cancelled")
            if self.monotonic() >= deadline:
                raise TimeoutError("download_export_timeout")

        check()
        # Reacquire the producer's lock after journal closure. A concurrent sync
        # that advanced the publication in the meantime must not supply this batch.
        with ProcessLock(self.paths.company_raw / "evidence.lock", label="sync company"):
            if has_pending_publication is not None and has_pending_publication():
                raise ValueError("download_export_company_pending")
            now = self.clock()
            company = ReadCompanyProjection(
                self.paths.company, event_policy=self.event_policy, include_positives=self.include_positives,
                sqlite_policy=self.sqlite_policy, cancel_requested=stopped,
                reviews=ReadCompanyReviewInputs(self.paths, self.sqlite_policy, unlock_days=self.event_policy.unlock_days, check=check),
            )
            if company.publication != publication or company.review_cutoff > now:
                raise ValueError("download_export_company_changed")
            prior = ReadShareDownload(self.paths.share, check=check) if retain_meta else None
            if prior is not None:
                observation = ReadShareReference(prior).observation
                files = (*DownloadProjectionFiles(company.files, ()),
                         *(item for item in prior.files if item.path.startswith("meta/")))
            else:
                reference = ReadReferenceProjection(
                    self.paths.reference_database, cutoff=now, sqlite_policy=self.sqlite_policy, cancel_requested=stopped,
                )
                observation = reference.snapshot.observation
                if prepared is not None and observation.reference.identity != prepared.identity:
                    raise ValueError("download_export_reference_changed")
                files = DownloadProjectionFiles(company.files, reference.files)
            if observation.completed_at > now:
                raise ValueError("download_export_future_reference")
            cutoff = max(company.review_cutoff, observation.completed_at)
            changed = UpdateShare(self.paths.share, files, cutoff, check=check)
            if prepared is not None:
                try:
                    self.reviews.confirm(dict(company.checked))
                except (OSError, ValueError, RuntimeError) as exc:
                    logging.getLogger(__name__).warning("Company 已导出，复查登记仍待确认 %s", type(exc).__name__)
            return DownloadExport(
                files=(*(item.path for item in files), "manifest.json"), changed=changed, cutoff=cutoff,
                company_published_at=company.cutoff, reference_completed_at=observation.completed_at,
            )


__all__ = ["SyncProjectionExport"]
