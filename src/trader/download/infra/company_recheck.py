"""Bounded checks for issuers flagged by intraday reviews, independent of the full-market journal."""

from __future__ import annotations

import logging
import sqlite3
import threading
from collections import defaultdict
from collections.abc import Callable
from dataclasses import replace
from datetime import datetime, timedelta

from trader.download.domain.company_descriptions import CompanyReviewDescription
from trader.download.domain.company_document_links import CompanyPublishedEvidenceLink
from trader.download.domain.company_event_extraction import CompanyDocumentRiskRelevant
from trader.download.domain.company_events import CompanyDataState, CompanyEvidenceLink, CompanyReviewReason
from trader.download.domain.company_evidence import Disclosure
from trader.download.domain.company_facts import CompanyFacts, NormalizeCompanyReviewReasons
from trader.download.infra.company_disclosure_source import FetchCompanyReviewDisclosures
from trader.download.infra.company_document_link_rows import ReadCompanyDocumentLinks
from trader.download.infra.company_facts_index import CompanyInputReceipt, ReadCompanyPublicationIdentity
from trader.download.infra.company_facts_protocol import CompanyExtractionHash
from trader.download.infra.company_field_publication import CompanyFieldProofRulesHash
from trader.download.infra.company_field_result_rows import ReadCompanyFactsWithFieldResults
from trader.download.infra.company_normalized_index import SQLiteCompanyNormalizedIndex
from trader.download.infra.company_sync_io import CompanySyncIoBudget
from trader.download.infra.sync_projection_export import SyncProjectionExport
from trader.infra.http_contracts import HttpTransport
from trader.infra.process_lock import ProcessLock
from trader.infra.sqlite_connection import SQLiteConnectionOptions, SQLiteSession, SQLiteTransaction
from trader.infra.sqlite_publication import VerifySQLiteFile

_LOG = logging.getLogger(__name__)


def _pending(fact: CompanyFacts, items: list[Disclosure], observed: datetime) -> CompanyFacts:
    reasons = tuple(CompanyReviewReason(
        "risk", "document_pending", item.identity, observed, CompanyReviewDescription("document_pending"),
    ) for item in items)
    return replace(
        fact, published_at=observed,
        review_reasons=NormalizeCompanyReviewReasons((*fact.review_reasons, *reasons), fact.review_reasons),
        announcement_state=CompanyDataState.PARTIAL, pending_document_count=fact.pending_document_count + len(items),
    )


def _publish(
    export: SyncProjectionExport, publisher: SQLiteCompanyNormalizedIndex, codes: tuple[str, ...],
    notices: tuple[Disclosure, ...], cutoff: datetime, check: Callable[[], None],
) -> str:
    """Seal verified directory facts only. A targeted query proves neither a body nor market coverage."""
    paths = export.paths
    options = SQLiteConnectionOptions(read_only=True, query_only=True)
    rules = CompanyFieldProofRulesHash()
    with (ProcessLock(paths.company_raw / "evidence.lock", label="sync company"),
          SQLiteSession(paths.company, options, sqlite_policy=export.sqlite_policy) as formal):
        check()
        VerifySQLiteFile(paths.company, sqlite_policy=export.sqlite_policy, check=check, file_only=True)
        observed = export.clock()
        if observed < cutoff or observed.date() != cutoff.date() or publisher.has_pending_publication():
            raise ValueError("company_recheck_pending_publication")
        with SQLiteTransaction(formal):
            parent = ReadCompanyPublicationIdentity(formal)
            marker = formal.run("SELECT rules_hash FROM company_field_proof_rule WHERE singleton=1").fetchone()
            if (not parent or parent.published_at > cutoff or parent.extraction_hash != CompanyExtractionHash(export.event_policy)
                    or not marker or marker[0] != rules):
                raise ValueError("company_recheck_parent_changed")
            facts, fields = ReadCompanyFactsWithFieldResults(formal, codes)
            if tuple(fact.code for fact in facts) != codes:
                raise ValueError("company_recheck_population_changed")
            links = ReadCompanyDocumentLinks(formal, codes)
            indexed = {(link.code, link.link.evidence_id): link for link in links}
            additions: dict[str, list[Disclosure]] = defaultdict(list)
            for item in notices:
                check()
                if (item.source != "cninfo" or len(item.codes) != 1 or item.codes[0] not in codes
                        or not cutoff.date() - timedelta(days=6) <= item.published_at.date()
                        or item.published_at > cutoff):
                    raise ValueError("company_recheck_notice_outside_scope")
                if not CompanyDocumentRiskRelevant(item.title):
                    continue
                code = item.codes[0]
                existing = indexed.get((code, item.identity))
                if existing is not None:
                    if existing.record_hash != item.digest or existing.source != item.source:
                        raise ValueError("company_recheck_revision_pending")
                    continue
                prior = formal.run(
                    "SELECT record_hash FROM company_input_receipt WHERE source=? AND source_key=? AND code=? "
                    "AND extraction_hash=?",
                    (item.source, item.identity, code, parent.extraction_hash),
                ).fetchall()
                if prior:
                    if any(row[0] != item.digest for row in prior):
                        raise ValueError("company_recheck_revision_pending")
                    continue
                additions[code].append(item)
        if not additions:
            return parent.content_hash.hex()
        selected = tuple(sorted(additions))
        updated = tuple(_pending(fact, additions[fact.code], observed) for fact in facts if fact.code in additions)
        receipts = tuple(CompanyInputReceipt(
            item.source, item.identity, code, item.digest, parent.extraction_hash, None, observed, "directory_observed",
        ) for code in selected for item in additions[code])
        fresh = tuple(CompanyPublishedEvidenceLink(
            code, item.source, item.digest, CompanyEvidenceLink(item.identity, item.title, item.url, item.published_at, False),
        ) for code in selected for item in additions[code])
        check()
        publisher.publish_prepared(
            selected, updated, tuple(row for row in fields if row.code in additions), receipts,
            (*(link for link in links if link.code in additions), *fresh), observed, field_rules_hash=rules,
            sources=tuple((row.source_key, row.source) for row in receipts),
        )
        with SQLiteTransaction(formal):
            current = ReadCompanyPublicationIdentity(formal)
            if (not current or current.content_hash == parent.content_hash
                    or not set(fresh).issubset(ReadCompanyDocumentLinks(formal, selected))):
                raise ValueError("company_recheck_not_published")
            return current.content_hash.hex()


class CompanyRecheck:
    """Enqueue from Sol/Astra, drain on a separate worker. Failures stay local for manual sync."""

    def __init__(
        self, export: SyncProjectionExport, open_http: Callable[[], HttpTransport], sleep: Callable[[float], None],
    ) -> None:
        self._export = export
        self._open_http = open_http
        self._sleep = sleep
        self._lock = threading.Lock()
        self._pending: dict[str, datetime] = {}

    def notice(self, codes: tuple[str, ...], at: datetime) -> None:
        with self._lock:
            for code in codes:
                self._pending[code] = max(at, self._pending.get(code, at))

    def retry_pending(self, eligible: frozenset[str] | None = None) -> None:
        """A manual sync retries one bounded batch. Restarting the dashboard never starts a catch-up job."""
        try:
            pending = self._export.reviews.read()
        except (ValueError, OSError, RuntimeError) as exc:
            _LOG.warning("Company 复查队列读取失败 %s", type(exc).__name__)
            return
        candidates = (code for code in pending if eligible is None or code in eligible)
        codes = sorted(candidates, key=pending.__getitem__)[:48]
        if codes:
            self._check({code: pending[code] for code in sorted(codes)})

    def refresh(self) -> None:
        with self._lock:
            if not self._pending:
                return
            batch = {code: self._pending.pop(code) for code in sorted(self._pending)[:48]}
        try:
            for at in set(batch.values()):
                self._export.reviews.record(tuple(code for code, stamp in batch.items() if stamp == at), at)
        except (ValueError, OSError, RuntimeError) as exc:
            _LOG.warning("Company 复查登记失败 %s", type(exc).__name__)
            with self._lock:
                for code, stamp in batch.items():
                    self._pending[code] = max(stamp, self._pending.get(code, stamp))
            return
        self._check(batch)

    def _check(self, batch: dict[str, datetime]) -> None:
        export = self._export
        cutoff = export.clock()
        if export.cancelled() or any(stamp > cutoff for stamp in batch.values()):
            return
        try:
            if not export.paths.company.is_file() or not export.paths.company_sources.is_file():
                raise ValueError("company_recheck_download_required")
            codes = tuple(batch)
            missing: set[str] = set()
            with self._open_http() as http:
                notices = FetchCompanyReviewDisclosures(
                    http, codes, cutoff, monotonic=export.monotonic, deadline=export.monotonic() + 75,
                    cancelled=export.cancelled, sleeper=self._sleep, unavailable=missing.add,
                )
            if missing:
                codes = tuple(code for code in codes if code not in missing)
                _LOG.warning("巨潮名录未匹配 %d 股，保留待核", len(missing))
            budget = CompanySyncIoBudget(
                deadline=export.monotonic() + 90, monotonic=export.monotonic, cancel_requested=export.cancelled,
            )
            publisher = export.supplement_writer(budget)
            publication = _publish(export, publisher, codes, notices, cutoff, budget.check)
            result = export.export_company(
                publication, has_pending_publication=publisher.has_pending_publication, retain_meta=True,
            )
            export.reviews.confirm({code: batch[code] for code in codes})
            _LOG.info("Company 复查完成 %d 股，核对 %d 份目录记录，更新 %d 个共享文件",
                      len(codes), len(notices), len(result.changed))
        except (ValueError, OSError, RuntimeError, sqlite3.Error) as exc:
            _LOG.warning("Company 复查 %d 股待手动同步 %s", len(batch), type(exc).__name__)


__all__ = ["CompanyRecheck"]
