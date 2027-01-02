"""Export sealed Company facts and the reference observation used by the same download."""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime

from trader.download.application.sync_data import DownloadExport
from trader.download.domain.company_events import CompanyEventPolicy
from trader.download.domain.prepared_reference import PreparedReference
from trader.download.infra.company_shared_projection import ReadCompanyProjection
from trader.download.infra.reference_shared_projection import ReadReferenceProjection, ReferenceManifestMetadata
from trader.download.infra.shared_projection_file import DownloadManifest
from trader.download.infra.shared_projection_stage import DownloadProjectionFiles, StageDownloadProjection
from trader.infra.process_lock import ProcessLock
from trader.infra.settings.data_paths import DataPaths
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
            if observation.reference.identity != prepared.identity:
                raise ValueError("download_export_reference_changed")
            cutoff = max(company.cutoff, observation.completed_at)
            files = DownloadProjectionFiles(company.files, reference.files)
            manifest = DownloadManifest(files, cutoff, ReferenceManifestMetadata(reference.snapshot))
            changed = StageDownloadProjection(
                self.paths.root / "shared", company.files, reference.files, manifest, check=check,
            )
            return DownloadExport(
                files=(*(item.name for item in files), manifest.name), changed=changed, cutoff=cutoff,
                company_published_at=company.cutoff, reference_completed_at=observation.completed_at,
            )


__all__ = ["SyncProjectionExport"]
