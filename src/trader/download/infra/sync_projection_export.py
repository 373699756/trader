"""Export sealed Company facts and the reference observation used by the same download."""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime

from trader.download.application.sync_data import DownloadExport
from trader.download.domain.company_events import CompanyEventPolicy
from trader.download.domain.prepared_reference import PreparedReference
from trader.download.infra.company_shared_projection import ReadCompanyProjection
from trader.download.infra.reference_shared_projection import ReadReferenceProjection
from trader.download.infra.shared_projection_stage import DownloadProjectionFiles
from trader.infra.process_lock import ProcessLock
from trader.infra.settings.data_paths import DataPaths
from trader.infra.share_files import UpdateShare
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

    def export(self, prepared: PreparedReference, publication: str) -> DownloadExport:
        return self._export(prepared, publication, None)

    def export_company(self, publication: str, *, has_pending_publication: Callable[[], bool]) -> DownloadExport:
        """After manual adoption bind the new facts to today's completed reference, without a download."""
        return self._export(None, publication, has_pending_publication)

    def _export(
        self, prepared: PreparedReference | None, publication: str, has_pending_publication: Callable[[], bool] | None,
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
            )
            if company.publication != publication or company.cutoff > now:
                raise ValueError("download_export_company_changed")
            reference = ReadReferenceProjection(
                self.paths.reference_database, cutoff=now, sqlite_policy=self.sqlite_policy, cancel_requested=stopped,
            )
            observation = reference.snapshot.observation
            if prepared is not None and observation.reference.identity != prepared.identity:
                raise ValueError("download_export_reference_changed")
            cutoff = max(company.cutoff, observation.completed_at)
            files = DownloadProjectionFiles(company.files, reference.files)
            changed = UpdateShare(self.paths.share, files, cutoff, check=check)
            return DownloadExport(
                files=(*(item.path for item in files), "manifest.json"), changed=changed, cutoff=cutoff,
                company_published_at=company.cutoff, reference_completed_at=observation.completed_at,
            )


__all__ = ["SyncProjectionExport"]
