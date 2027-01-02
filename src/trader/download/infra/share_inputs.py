"""Pin one verified download publication across reference, industry and Company consumers."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from threading import Lock
from time import monotonic

from trader.download.application.company_exclusions import CompanyExclusionPort
from trader.download.domain.company_document_links import CompanyDocumentLinkSnapshot
from trader.download.domain.company_events import CompanyEventPolicy
from trader.download.domain.company_exclusions import CompanyExclusion
from trader.download.domain.company_facts import CompanyFacts
from trader.download.domain.company_review_hints import CompanyReviewHint
from trader.download.domain.company_source_records import CompanyFinancialScoringObservation, CompanyResearchFinancial
from trader.download.domain.prepared_reference import PreparedReference
from trader.download.infra.company_share_reader import CompanyShareReader, ReadCompanyShare
from trader.download.infra.reference_shared_projection import ReferenceSnapshot, ValidateReferenceProjection
from trader.infra.market_data.observations import SourceObservation
from trader.infra.serialization.shared_manifest import COMPANY_FILES, REFERENCE_FILES
from trader.infra.share_files import ReadShareDownload, ReadShareIdentity, ShareSnapshot


def ReadShareReference(snapshot: ShareSnapshot) -> ReferenceSnapshot:
    """Recover one reference at its own cutoff even when a model was published later."""
    if snapshot.download_cutoff is None:
        raise ValueError("share_download_missing")
    return ValidateReferenceProjection(
        {name: snapshot.content("meta/" + name) for name in REFERENCE_FILES}, cutoff=snapshot.download_cutoff,
    )


@dataclass(frozen=True, slots=True)
class _Identities:
    files: str | None
    reference: str | None
    company: str


@dataclass(frozen=True, slots=True)
class _Publication:
    reference: ReferenceSnapshot
    company: CompanyShareReader


class PublishedShareInputs:
    """Load lazily. A later publication can signal a restart but never supply individual rows."""

    def __init__(
        self, root: Path, event_policy: CompanyEventPolicy, include_positives: bool, clock: Callable[[], datetime],
        *, timer: Callable[[], float] = monotonic,
    ) -> None:
        self._root = root
        self._event_policy = event_policy
        self._include_positives = include_positives
        self._clock = clock
        self._timer = timer
        self._lock = Lock()
        self._fixed: _Publication | None = None
        self._observed: _Identities | None = None

    def _capture(self, cancel_requested: Callable[[], bool] | None) -> _Identities:
        deadline = self._timer() + 180.0

        def stopped() -> bool:
            if self._timer() >= deadline:
                raise TimeoutError("share_observation_timeout")
            return cancel_requested is not None and cancel_requested()

        def check() -> None:
            if stopped():
                raise InterruptedError("share_observation_cancelled")

        check()
        previous = self._observed
        if previous is not None and ReadShareIdentity(self._root, check=check) == previous.files:
            check()
            return previous
        snapshot = ReadShareDownload(self._root, check=check)
        current = None
        if snapshot is None or snapshot.download_cutoff is None:
            observed = _Identities(snapshot.identity if snapshot is not None else None, None, "")
        else:
            if snapshot.download_cutoff > self._clock():
                raise ValueError("share_download_after_clock")
            reference = ReadShareReference(snapshot)
            check()
            company = ReadCompanyShare(
                {name: snapshot.content("company/" + name) for name in COMPANY_FILES},
                cutoff=snapshot.download_cutoff, event_policy=self._event_policy,
                include_positives=self._include_positives, cancel_requested=stopped,
            )
            if max(company.review_cutoff, reference.observation.completed_at) != snapshot.download_cutoff:
                raise ValueError("share_download_cutoff_mismatch")
            observed = _Identities(snapshot.identity, reference.observation.reference.identity, company.publication_version())
            current = _Publication(reference, company)
        check()
        if self._observed is None:
            self._fixed = current
        self._observed = observed
        return observed

    def _publication(self, cancel_requested: Callable[[], bool] | None = None) -> _Publication | None:
        with self._lock:
            if self._observed is None:
                self._capture(cancel_requested)
            if cancel_requested is not None and cancel_requested():
                raise InterruptedError("share_read_cancelled")
            return self._fixed

    def read(self) -> PreparedReference | None:
        current = self._publication()
        return current.reference.observation.reference if current else None

    def identity(self, *, cancel_requested: Callable[[], bool] | None = None) -> str | None:
        with self._lock:
            return self._capture(cancel_requested).reference

    def read_industries(self, checked_at: datetime) -> tuple[SourceObservation, ...]:
        current = self._publication()
        if current is None:
            return ()
        if current.reference.observation.reference.checked_at != checked_at:
            raise ValueError("share_reference_time_mismatch")
        return current.reference.industry_rows

    @property
    def exclusions(self) -> tuple[CompanyExclusion, ...]:
        current = self._publication()
        return current.company.exclusions if current else ()

    def publication_identity(self, *, cancel_requested: Callable[[], bool] | None = None) -> str:
        with self._lock:
            return self._capture(cancel_requested).company

    def publication_version(self) -> str:
        current = self._publication()
        return current.company.publication_version() if current else ""

    def visit(
        self, codes: Sequence[str], consume: Callable[[CompanyFacts], None],
        *, cancel_requested: Callable[[], bool] | None = None,
    ) -> None:
        current = self._publication(cancel_requested)
        if current is not None:
            current.company.visit(codes, consume, cancel_requested=cancel_requested)

    def read_document_links(
        self, codes: Sequence[str], *, cancel_requested: Callable[[], bool] | None = None,
    ) -> CompanyDocumentLinkSnapshot:
        current = self._publication(cancel_requested)
        if current is None:
            return CompanyDocumentLinkSnapshot("", ())
        return current.company.read_document_links(codes, cancel_requested=cancel_requested)

    def read_financial_scoring_observations(
        self, codes: Sequence[str], *, as_of: datetime, cancel_requested: Callable[[], bool] | None = None,
    ) -> tuple[CompanyFinancialScoringObservation, ...]:
        current = self._publication(cancel_requested)
        if current is None:
            return ()
        return current.company.read_financial_scoring_observations(codes, as_of=as_of, cancel_requested=cancel_requested)

    @property
    def published_at(self) -> datetime | None:
        current = self._publication()
        return current.company.published_at if current else None

    def read_review_hints(self, codes: tuple[str, ...], *, as_of: datetime) -> tuple[CompanyReviewHint, ...]:
        current = self._publication()
        return current.company.read_review_hints(codes, as_of=as_of) if current else ()

    def read_research_financials(
        self, codes: tuple[str, ...], *, as_of: datetime,
    ) -> tuple[CompanyResearchFinancial, ...]:
        current = self._publication()
        return current.company.read_research_financials(codes, as_of=as_of) if current else ()


def _merge(
    first: Sequence[CompanyExclusion], second: Sequence[CompanyExclusion],
) -> tuple[CompanyExclusion, ...]:
    merged: dict[tuple[str, int, int, str], CompanyExclusion] = {}
    for item in (*first, *second):
        key = item.code, item.reason, item.source, item.source_key
        if merged.setdefault(key, item) != item:
            raise ValueError("company_exclusion_evidence_conflict")
    return tuple(merged[key] for key in sorted(merged))


@dataclass(frozen=True, slots=True)
class ShareExclusions:
    """Merge permanent evidence by business identity. Only local observations are writable."""

    source: PublishedShareInputs
    local: CompanyExclusionPort

    def read_exclusions(self) -> tuple[CompanyExclusion, ...]:
        return _merge(self.source.exclusions, self.local.read_exclusions())

    def record_exclusions(self, facts: Sequence[CompanyExclusion]) -> int:
        if not facts:
            return 0
        published = self.source.exclusions
        existing = frozenset(published)
        additions = tuple(item for item in _merge(published, facts) if item not in existing)
        return self.local.record_exclusions(additions) if additions else 0


__all__ = ["PublishedShareInputs", "ReadShareReference", "ShareExclusions"]
