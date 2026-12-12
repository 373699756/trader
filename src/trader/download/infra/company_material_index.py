"""Explicit bounded directory and document writes; no company job or formal publication."""

from __future__ import annotations

import gzip
import json
import sqlite3
import zlib
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import replace
from datetime import date, datetime, timedelta
from functools import partial
from pathlib import Path
from zoneinfo import ZoneInfo

from trader.download.infra.company_sync_io import CompanySyncIoBudget
from trader.download.domain.company_announcement_numbers import ExtractCompanyAnnouncementNumbers
from trader.download.domain.company_event_extraction import ExtractCompanyLinkCandidate
from trader.download.domain.company_events import CompanyEventPolicy
from trader.download.domain.company_evidence import (
    CompanyDocument, CompanyDocumentExtraction, CompanyInputValidationFailure, CompanyOcrDiagnostic,
    Disclosure, DisclosureCoverageMismatchError, DisclosurePage, DisclosurePartition, DisclosurePartitionRetry,
    DisclosureQuery, DisclosureSecurity, DocumentRetry, EvidenceMarket, Market,
)
from trader.download.domain.download_failure import DownloadFailureConfiguration, DownloadFailureRecord
from trader.download.domain.company_sync import CompanySyncRoundScope
from trader.download.infra.company_announcement_links import WriteCompanyAnnouncementNumbers
from trader.download.infra.company_announcement_preparation import IsCompanyAnnouncementDirectoryComplete
from trader.download.infra.company_contract_link_rules import WriteCompanyContractLinkRules
from trader.download.infra.company_disclosure_queries import (
    DISCLOSURE_PAGE_DRIFT, ActivateDisclosureQueryPolicy, CommitDisclosureQueryPage, DeferDisclosurePartition, DisclosureQueryKey,
    ReadDisclosureQueries, ReconcileDisclosureQueries, RestartDisclosureQuery, SeedDisclosureQueries,
    ValidateDisclosureQueryPage,
)
from trader.download.infra.company_document_files import CompanyDocumentFiles
from trader.download.infra.company_document_recovery import RepairCompanyDocumentFiles
from trader.download.infra.company_evidence_sql import COMPANY_MATERIAL_STATEMENTS
from trader.download.infra.company_material_cleanup import ReleaseCompanyMaterialFiles
from trader.download.infra.company_source_schema import COMPANY_SOURCE_SCHEMA
from trader.download.infra.company_fact_inputs import DecodeCompanyDisclosure
from trader.download.infra.company_facts_index import ReadCompanyPublicationIdentity, SQLiteCompanyFactsIndex
from trader.download.infra.company_field_recovery import RecoverRequiredCompanyText
from trader.download.infra.company_retained_field_material import ReadRetainedCompanyFieldMaterial
from trader.download.infra.company_financial_input_use import ReadUnusedCompanyFinancialInputs
from trader.download.infra.company_financial_publication import CompanyFinancialConfirmationCodes
from trader.download.infra.company_link_codec import EncodeCompanyLink
from trader.download.infra.company_pipeline_queries import (
    CheckDisclosureQueryContract, IndexCompanyDocument, MarkCompanyDirty, MarkCompanyMarketDirty, PrepareCompanyPipelineQueries,
    ReplaceCompanyMaterialPopulation,
)
from trader.download.infra.company_raw_files import CompanyRawFiles
from trader.download.infra.company_sync_inputs import CompanyRecoveredInput, RecordRecoveredCompanyInput
from trader.download.infra.download_failure_diagnostics import WriteDownloadFailure
from trader.infra.serialization.canonical_codec import CanonicalDigest
from trader.infra.sqlite_connection import EnsureSQLiteSchema, SQLiteConnection, SQLiteConnectionOptions, SQLiteSchema, SQLiteSession, SQLiteTransaction
from trader.infra.sqlite_policy import SQLiteIoPolicy


class SQLiteCompanyMaterialIndex:
    def __init__(
        self,
        path: Path,
        *,
        facts: SQLiteCompanyFactsIndex,
        documents: CompanyDocumentFiles,
        event_policy: CompanyEventPolicy,
        sqlite_policy: SQLiteIoPolicy,
        raw_files: CompanyRawFiles | None = None,
        cancel_requested: Callable[[], bool] | None = None,
        io_budget: CompanySyncIoBudget | None = None,
    ) -> None:
        if path.resolve() == facts.path.resolve() or path.exists() and facts.path.exists() and path.samefile(facts.path):
            raise ValueError("company_material_paths_must_differ")
        self.path, self._facts, self.facts_path = path, facts, facts.path
        self._documents, self._raw_files = documents, raw_files
        self.raw_root = documents.root.parent
        self._event_policy, self._sqlite_policy, self._cancel_requested = event_policy, sqlite_policy, cancel_requested
        self._io_budget = io_budget

    def pending_registered_documents(self, codes: tuple[str, ...], cutoff: datetime) -> int:
        """Count the frozen population's registered single-issuer notices awaiting analysis."""
        window = ((cutoff.date() - timedelta(days=365)).isoformat(), cutoff.isoformat())
        total = 0
        with self._session(self.path, SQLiteConnectionOptions(read_only=True),
            sqlite_policy=self._sqlite_policy) as connection, SQLiteTransaction(connection):
            if codes and self.facts_path.is_file():
                with self._session(self.facts_path, SQLiteConnectionOptions(read_only=True),
                    sqlite_policy=self._sqlite_policy) as formal, SQLiteTransaction(formal):
                    unused = ReadUnusedCompanyFinancialInputs(connection, formal, codes, cutoff,
                        self._facts.extraction_hash, cancel_requested=self._cancel_requested)
                if unused:
                    total -= int(connection.run("""SELECT COUNT(*) FROM json_each(?) ids
                        JOIN disclosures d ON d.id=ids.value WHERE d.source='cninfo' AND d.body_checked=0
                        AND d.published_at BETWEEN ? AND ?""", (json.dumps(sorted(unused)), *window)).require_one()[0])
            for offset in range(0, len(codes), 512):
                batch = codes[offset : offset + 512]
                slots = ",".join("?" for _ in batch)
                row = connection.run(f"""
                    SELECT COUNT(*) FROM disclosure_codes c
                    CROSS JOIN disclosures d ON d.id=c.disclosure_id
                    JOIN company_document_requirements required ON required.disclosure_id=d.id
                    WHERE d.source='cninfo' AND d.kind='announcement' AND d.body_checked=0
                      AND d.published_at BETWEEN ? AND ? AND c.code IN ({slots})
                      AND (SELECT COUNT(*) FROM disclosure_codes AS members WHERE members.disclosure_id=d.id)=1
                    """, (*window, *batch)).require_one()
                total += int(row[0])
        return total

    @contextmanager
    def _session(self, path: Path, options: SQLiteConnectionOptions | None = None, *,
        sqlite_policy: SQLiteIoPolicy, cancel_requested: Callable[[], bool] | None = None) -> Iterator[SQLiteConnection]:
        actual_options = SQLiteConnectionOptions() if options is None else options
        if self._io_budget is not None:
            with self._io_budget.session(path, actual_options, sqlite_policy=sqlite_policy, cancel_requested=cancel_requested) as connection:
                yield connection
        else:
            with SQLiteSession(path, actual_options, sqlite_policy=sqlite_policy, cancel_requested=cancel_requested) as connection:
                yield connection

    def initialize(self) -> None:
        self._check_cancelled()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as connection:
            EnsureSQLiteSchema(connection, COMPANY_SOURCE_SCHEMA, allow_create=True, exact=True)
            if connection.run("PRAGMA journal_mode=WAL").require_one()[0] != "wal":
                raise RuntimeError("company_material_journal_unavailable")
            with SQLiteTransaction(connection, immediate=True):
                ActivateDisclosureQueryPolicy(connection)
                PrepareCompanyPipelineQueries(connection)

    @contextmanager
    def keep_wal_open(self) -> Iterator[None]:
        """Avoid a last-connection checkpoint per operation without holding a read snapshot."""
        self._check_cancelled()
        # Do not wrap the completed round in a second budget check on context exit.
        with SQLiteSession(self.path, sqlite_policy=self._sqlite_policy) as connection:
            if connection.run("PRAGMA journal_mode").require_one()[0] != "wal":
                raise RuntimeError("company_material_journal_unavailable")
            yield

    def validate_material(self) -> None:
        """Explicitly validate retained originals, preserving unavailable original dependencies."""
        RepairCompanyDocumentFiles(self._connect, self._documents, self._check_cancelled)

    def validate_existing(self) -> None:
        if self.path.exists():
            with self._session(self.path, SQLiteConnectionOptions(read_only=True), sqlite_policy=self._sqlite_policy) as connection:
                EnsureSQLiteSchema(connection, COMPANY_SOURCE_SCHEMA, exact=True)

    def clean_material(self, cutoff: datetime) -> None:
        """Run physical maintenance independently of any formal publication."""
        self._check_cancelled()
        if cutoff.utcoffset() is None:
            raise ValueError("company_material_time_invalid")
        ReleaseCompanyMaterialFiles(self._connect, self._facts, self._documents, self._raw_files,
                                    cutoff, sqlite_policy=self._sqlite_policy)

    def register_disclosures(self, rows: Sequence[Disclosure]) -> int:
        if not 1 <= len(rows) <= 500:
            raise ValueError("company_material_batch_invalid")
        with self._connect() as connection, SQLiteTransaction(connection, immediate=True):
            return self._write_disclosures(connection, rows)

    def set_population(self, codes: tuple[str, ...]) -> None:
        if codes != tuple(sorted(set(codes))) or any(len(code) != 6 or not code.isascii() or not code.isdigit() for code in codes):
            raise ValueError("company_material_population_invalid")
        with self._connect() as connection, SQLiteTransaction(connection, immediate=True):
            ReplaceCompanyMaterialPopulation(connection, codes)

    def register_partition(
        self,
        partition: DisclosurePartition,
        observed_at: datetime,
        *,
        retain_started_edge: bool = False,
        daily: bool = False,
    ) -> None:
        """Seed uncovered dates only. Daily discovery and annual backfill share existing cursors."""
        if observed_at.utcoffset() is None or partition.start < observed_at.date() - timedelta(days=365) or partition.end > observed_at.date():
            raise ValueError("company_material_partition_window_invalid")
        with self._connect() as connection, SQLiteTransaction(connection, immediate=True):
            if partition.start == observed_at.date() - timedelta(days=365) and partition.end == observed_at.date() - timedelta(days=1):
                edges = _unstarted_edges(connection, partition.market, partition.start)
                if edges is None:
                    if not retain_started_edge:
                        raise ValueError("company_material_window_requires_prior_cursor")
                    edges = ()  # The earlier owner's accepted prefix is still required to finish this interval.
                for key in edges:
                    connection.run("DELETE FROM disclosure_query_contracts WHERE market=? AND start_date=? AND end_date=?", key)
                    connection.run("DELETE FROM partitions WHERE market=? AND start_date=? AND end_date=?", key)
                _reopen_intraday_coverage(connection, partition.market, partition.start, partition.end)
            if partition.start == partition.end == observed_at.date():
                _reopen_intraday_coverage(
                    connection,
                    partition.market,
                    partition.start,
                    partition.end,
                    before=observed_at,
                )
            self._add_partition(connection, partition.market, partition.start, partition.end, daily=daily)

    def recheck_prior_intraday(self, markets: tuple[Market, ...], day: date, *, since: date | None = None) -> None:
        """Withdraw provisional prior-day coverage before the new scope checks fields."""
        with self._connect() as connection, SQLiteTransaction(connection, immediate=True):
            for market in markets:
                _reopen_intraday_coverage(connection, market, since or day - timedelta(days=365), day - timedelta(days=1))

    def can_retain_backfill(self, markets: tuple[Market, ...], previous_day: date, next_day: date) -> bool:
        with self._session(self.path, SQLiteConnectionOptions(read_only=True), sqlite_policy=self._sqlite_policy) as connection, SQLiteTransaction(connection):
            for market in markets:
                key = (market, previous_day.isoformat(), previous_day.isoformat())
                if connection.run("""SELECT 1 FROM partitions p JOIN coverage c USING(market,start_date,end_date)
                    WHERE market=? AND start_date=? AND end_date=? AND p.is_complete=1""", key).fetchone() is None:
                    return False
                if _unstarted_edges(connection, market, next_day - timedelta(days=365)) is None:
                    return False
        return True

    def pending_partitions(self, partition: DisclosurePartition, *, include_left_edge: bool = False) -> tuple[DisclosurePartition, ...]:
        with self._connect() as connection:
            bound = "end_date>=?" if include_left_edge else "start_date>=?"
            rows = connection.run("SELECT start_date,end_date,next_page,expected_rows,received_rows FROM partitions "
                                  f"WHERE market=? AND {bound} AND end_date<=? AND is_complete=0 ORDER BY end_date DESC,start_date", _key(partition))
            return tuple(DisclosurePartition(partition.market, date.fromisoformat(row[0]), date.fromisoformat(row[1]), row[2], row[3], row[4]) for row in rows)

    def _check_cancelled(self) -> None:
        if self._io_budget is not None:
            self._io_budget.check()
        if self._cancel_requested is not None and self._cancel_requested():
            raise InterruptedError("company_sync_cancelled")

    @contextmanager
    def _connect(self, *, accepted_document: bool = False) -> Iterator[SQLiteConnection]:
        if not accepted_document:
            self._check_cancelled()
        try:
            with self._session(
                self.path,
                SQLiteConnectionOptions(foreign_keys=True),
                cancel_requested=None if accepted_document else self._cancel_requested, sqlite_policy=self._sqlite_policy,
            ) as connection:
                yield connection
        except sqlite3.Error as exc:
            if str(exc) == "interrupted" and self._cancel_requested is not None and self._cancel_requested():
                raise InterruptedError("company_sync_cancelled") from exc
            raise RuntimeError("company_evidence_persistence_unavailable") from exc

    def _add_partition(
        self,
        connection: SQLiteConnection,
        market: str,
        start: date,
        end: date,
        *,
        daily: bool = False,
    ) -> None:
        # Seed only dates with no durable owner. Existing child ranges prevent
        # restart/audit from recreating their already covered parent range.
        ranges = connection.run(
            "SELECT start_date,end_date FROM partitions WHERE market=? AND start_date<=? AND end_date>=? ORDER BY start_date,end_date",
            (market, end.isoformat(), start.isoformat()),
        ).fetchall()
        gaps: list[tuple[date, date]] = []
        cursor = start
        for row in ranges:
            left, right = date.fromisoformat(row[0]), date.fromisoformat(row[1])
            if left > cursor:
                gaps.append((cursor, left - timedelta(days=1)))
            cursor = max(cursor, right + timedelta(days=1))
        if cursor <= end:
            gaps.append((cursor, end))
        if daily:
            days = (first + timedelta(days=i) for first, last in gaps for i in range((last - first).days + 1))
            gaps = [(day, day) for day in days]
        if gaps:
            connection.run_many(
                "INSERT INTO partitions(market,start_date,end_date) VALUES(?,?,?)",
                ((market, first.isoformat(), last.isoformat()) for first, last in gaps),
            )

    def split_partition(self, partition: DisclosurePartition, observed_at: datetime) -> tuple[DisclosurePartition, ...]:
        if partition.start == partition.end:
            raise ValueError("cninfo_single_day_page_limit")
        middle = partition.start + (partition.end - partition.start) // 2
        children = (
            replace(partition, end=middle, page=1, expected_rows=None, received_rows=0),
            replace(partition, start=middle + timedelta(days=1), page=1, expected_rows=None, received_rows=0),
        )
        with self._connect() as connection, SQLiteTransaction(connection, immediate=True):
            connection.run("DELETE FROM partitions WHERE market=? AND start_date=? AND end_date=?", _key(partition))
            for item in children:
                self._add_partition(connection, item.market, item.start, item.end)
                connection.run(
                    "UPDATE partitions SET next_page=1,expected_rows=NULL,received_rows=0,is_complete=0 "
                    "WHERE market=? AND start_date>=? AND end_date<=? AND is_complete=1 AND checked_at<?",
                    (*_key(item), observed_at.date().isoformat()),
                )
            connection.run("DELETE FROM partition_rows WHERE market=? AND start_date=? AND end_date=?", _key(partition))
            connection.run("DELETE FROM coverage WHERE market=? AND start_date=? AND end_date=?", _key(partition))
            rows = connection.run(
                "SELECT * FROM partitions WHERE market=? AND start_date>=? AND end_date<=? AND is_complete=0 ORDER BY start_date",
                _key(partition),
            ).fetchall()
        return tuple(
            DisclosurePartition(
                partition.market,
                date.fromisoformat(row["start_date"]),
                date.fromisoformat(row["end_date"]),
                row["next_page"],
                row["expected_rows"],
                row["received_rows"],
            )
            for row in rows
        )

    def commit_page(self, partition: DisclosurePartition, page: DisclosurePage, observed_at: datetime) -> int:
        return self._commit_page(partition, page, observed_at, reset_invalid_cursor=True)

    def recover_directory_page(
        self,
        partition: DisclosurePartition,
        page: DisclosurePage,
        observed_at: datetime,
        state_hash: str,
    ) -> bool:
        """Restore the exact unsettled page, including acceptance before its journal acknowledgement."""
        if partition.query is not None:
            return False
        with self._connect() as connection:
            row = connection.run("""SELECT next_page,expected_rows,received_rows,is_complete,checked_at,
                EXISTS(SELECT 1 FROM disclosure_queries q WHERE q.market=p.market AND q.start_date=p.start_date
                    AND q.end_date=p.end_date AND q.failure='cninfo_query_coverage_mismatch'),
                EXISTS(SELECT 1 FROM disclosure_queries q WHERE q.market=p.market
                    AND q.start_date=p.start_date AND q.end_date=p.end_date) FROM partitions p
                WHERE market=? AND start_date=? AND end_date=?""", _key(partition)).fetchone()
            if row is None:
                return False
            next_page, expected, received, complete, checked_at, rechecking, split = row
            reconcile = split and not complete and not rechecking
            if reconcile:
                if partition.page != 1 or ReadDisclosureQueries(connection, partition) != ():
                    return False
                prior = replace(partition, expected_rows=expected, received_rows=received)
            elif next_page == partition.page and not complete:
                prior = replace(partition, expected_rows=expected, received_rows=received)
            elif (
                next_page == partition.page + 1 and received >= len(page.rows) and expected == page.total
                and bool(complete) == (not page.has_more) and checked_at == observed_at.isoformat()
            ):
                prior = replace(
                    partition, expected_rows=None if partition.page == 1 else expected,
                    received_rows=received - len(page.rows),
                )
                if CanonicalDigest(prior) != state_hash:
                    return False
                if complete:
                    # Final acceptance drops its temporary page membership.
                    # The exact coverage record and retained source identities
                    # then prove this transaction under the company write lock.
                    if connection.run(
                        "SELECT 1 FROM coverage WHERE market=? AND start_date=? AND end_date=? AND checked_at=?",
                        (*_key(partition), observed_at.isoformat()),
                    ).fetchone() is None:
                        return False
                    return all(
                        connection.run("""SELECT 1 FROM disclosures d JOIN disclosure_codes c ON c.disclosure_id=d.id
                            WHERE d.source='cninfo' AND d.source_key=? AND c.code=? AND d.record_hash=?""",
                            (item.identity, code, item.digest)).fetchone() is not None
                        for item in page.rows for code in item.codes
                    )
                return all(
                    connection.run("""SELECT 1 FROM partition_rows p JOIN disclosures d ON d.source='cninfo' AND d.source_key=p.source_key
                        WHERE p.market=? AND p.start_date=? AND p.end_date=? AND p.source_key=? AND p.code=? AND d.record_hash=?""",
                        (*_key(partition), item.identity, code, item.digest)).fetchone() is not None
                    for item in page.rows for code in item.codes
                )
            else:
                return False
        if CanonicalDigest(prior) != state_hash:
            return False
        try:
            if reconcile:
                self.commit_query_coverage(prior, page, observed_at)
            else:
                self._commit_page(prior, page, observed_at, reset_invalid_cursor=False)
        except CompanyInputValidationFailure:
            return False
        return True

    def _commit_page(
        self,
        partition: DisclosurePartition,
        page: DisclosurePage,
        observed_at: datetime,
        *,
        reset_invalid_cursor: bool,
        recheck_parent: bool = False,
    ) -> int:
        if partition.page_size != 30 or partition.filter_identity != "all_announcements":
            raise ValueError("company_query_contract_unverified")
        if partition.query is not None:
            try:
                with self._connect() as connection, SQLiteTransaction(connection, immediate=True):
                    CheckDisclosureQueryContract(connection, partition)
                    ValidateDisclosureQueryPage(connection, partition, page)
                    changes = self._write_disclosures(connection, page.rows)
                    CommitDisclosureQueryPage(connection, partition, page)
                return changes
            except CompanyInputValidationFailure:
                if reset_invalid_cursor:
                    self.restart_partition(partition)
                raise
        self._validate_page(partition, page, reset_invalid_cursor=reset_invalid_cursor)
        received = partition.received_rows + len(page.rows)
        with self._connect() as connection, SQLiteTransaction(connection, immediate=True):
            CheckDisclosureQueryContract(connection, partition)
            if recheck_parent:
                connection.run("""UPDATE disclosure_queries SET failure='cninfo_query_coverage_mismatch'
                    WHERE market=? AND start_date=? AND end_date=?""", _key(partition))
            if partition.page == 1:
                connection.run("DELETE FROM partition_rows WHERE market=? AND start_date=? AND end_date=?", _key(partition))
            changes = self._write_disclosures(connection, page.rows)
            for item in page.rows:
                for code in item.codes:
                    connection.run(
                        "INSERT OR IGNORE INTO partition_rows VALUES(?,?,?,?,?)",
                        (*_key(partition), item.identity, code),
                    )
            connection.run(
                "UPDATE partitions SET next_page=?,expected_rows=?,received_rows=?,is_complete=?,checked_at=?,failure='' "
                "WHERE market=? AND start_date=? AND end_date=?",
                (
                    partition.page + 1,
                    page.total,
                    received,
                    int(not page.has_more),
                    observed_at.isoformat(),
                    *_key(partition),
                ),
            )
            connection.run(
                "DELETE FROM partition_retries WHERE market=? AND start_date=? AND end_date=? AND scope=?",
                DisclosureQueryKey(partition),
            )
            # Removed/corrected listings are recognized only after a complete date slice, never after a failed page.
            if not page.has_more:
                self._finish_partition(connection, partition, observed_at)
        return changes

    def _finish_partition(
        self, connection: SQLiteConnection, partition: DisclosurePartition, observed_at: datetime
    ) -> None:
        window = DisclosurePartition(partition.market, observed_at.date() - timedelta(days=365), observed_at.date())
        was_complete = IsCompanyAnnouncementDirectoryComplete(connection, window, observed_at)
        connection.run("INSERT OR REPLACE INTO coverage VALUES(?,?,?,?)", (*_key(partition), observed_at.isoformat()))
        stale = connection.run(
            "SELECT d.id,c.code FROM disclosures d JOIN disclosure_codes c ON c.disclosure_id=d.id "
            "WHERE d.source='cninfo' AND d.kind='announcement' AND d.published_at>=? AND d.published_at<? "
            "AND NOT EXISTS(SELECT 1 FROM partition_rows p WHERE p.market=? AND p.start_date=? AND p.end_date=? "
            "AND p.source_key=d.source_key AND p.code=c.code)",
            (partition.start.isoformat(), (partition.end + timedelta(days=1)).isoformat(), *_key(partition)),
        ).fetchall()
        for row in stale:
            if EvidenceMarket(row["code"]) == partition.market:
                connection.run("DELETE FROM disclosure_codes WHERE disclosure_id=? AND code=?", tuple(row))
                # A shared notice can become usable by a single remaining issuer.
                remaining = connection.run("SELECT code FROM disclosure_codes WHERE disclosure_id=?", (row["id"],))
                MarkCompanyDirty(connection, (row["code"], *(code for code, in remaining)))
        if was_complete != IsCompanyAnnouncementDirectoryComplete(connection, window, observed_at):
            MarkCompanyMarketDirty(connection, partition.market)
        else:
            MarkCompanyDirty(connection, tuple(code for code in CompanyFinancialConfirmationCodes(connection, observed_at)
                                               if EvidenceMarket(code) == partition.market))
        # Rechecks start a fresh generation; completed page membership has no remaining consumer.
        connection.run("DELETE FROM partition_rows WHERE market=? AND start_date=? AND end_date=?", _key(partition))
        connection.run("DELETE FROM disclosure_query_rows WHERE market=? AND start_date=? AND end_date=?", _key(partition))
        connection.run("""UPDATE disclosure_queries SET failure='' WHERE market=? AND start_date=? AND end_date=?
            AND failure='cninfo_query_coverage_mismatch'""", _key(partition))

    def disclosure_queries(
        self, partition: DisclosurePartition, *, include_completed: bool = False
    ) -> tuple[DisclosurePartition, ...] | None:
        with self._connect() as connection:
            if not include_completed and connection.run("""SELECT 1 FROM disclosure_queries WHERE market=? AND start_date=?
                AND end_date=? AND failure='cninfo_query_coverage_mismatch' LIMIT 1""", _key(partition)).fetchone():
                return None
            return ReadDisclosureQueries(connection, replace(partition, query=None), include_completed=include_completed)

    def refresh_disclosure_query(self, partition: DisclosurePartition, page: DisclosurePage) -> int | None:
        if partition.query is None or partition.page != 1:
            raise ValueError("company_query_probe_invalid")
        key = DisclosureQueryKey(partition)
        with self._connect() as connection, SQLiteTransaction(connection, immediate=True):
            changed = partition.expected_rows != page.total or any(
                connection.run(
                    "SELECT 1 FROM disclosure_query_rows WHERE market=? AND start_date=? AND end_date=? "
                    "AND scope=? AND record_key=? LIMIT 1",
                    (*key, json.dumps([item.identity, item.codes], separators=(",", ":"))),
                ).fetchone() is None for item in page.rows
            )
            if not changed:
                return None
            fresh = replace(partition, received_rows=0, expected_rows=None)
            ValidateDisclosureQueryPage(connection, fresh, page)
            RestartDisclosureQuery(connection, fresh)
            changes = self._write_disclosures(connection, page.rows)
            CommitDisclosureQueryPage(connection, fresh, page)
            MarkCompanyMarketDirty(connection, partition.market)
        return changes

    def disclosure_members(self, partition: DisclosurePartition) -> tuple[DisclosureSecurity, ...]:
        with self._connect() as connection:
            queries = ReadDisclosureQueries(connection, replace(partition, query=None), include_completed=True)
        return tuple(member for item in queries or () if item.query for member in item.query.securities)

    def split_query(
        self, partition: DisclosurePartition, queries: tuple[DisclosureQuery, ...]
    ) -> tuple[DisclosurePartition, ...]:
        if not queries:
            raise CompanyInputValidationFailure("cninfo_query_unsplittable")
        if len({query.key for query in queries}) != len(queries) or (
            partition.query is not None and any(query.key == partition.query.key for query in queries)
        ):
            raise CompanyInputValidationFailure("cninfo_query_split_invalid")
        with self._connect() as connection, SQLiteTransaction(connection, immediate=True):
            if partition.query is None and connection.run("""SELECT 1 FROM disclosure_queries WHERE market=? AND start_date=?
                AND end_date=? AND failure='cninfo_query_coverage_mismatch' LIMIT 1""", _key(partition)).fetchone():
                # The bounded parent has itself drifted beyond the provider's
                # page ceiling. Resume the retained child contracts.
                connection.run("""UPDATE disclosure_queries SET failure='',next_page=1,expected_rows=NULL,
                    received_rows=0,is_complete=0 WHERE market=? AND start_date=? AND end_date=?""", _key(partition))
                connection.run("DELETE FROM disclosure_query_rows WHERE market=? AND start_date=? AND end_date=?", _key(partition))
                return ReadDisclosureQueries(connection, partition) or ()
            SeedDisclosureQueries(connection, partition, queries)
            pending = ReadDisclosureQueries(connection, replace(partition, query=None))
        if pending is None:
            raise RuntimeError("company_disclosure_queries_missing")
        return pending

    def commit_query_coverage(
        self, partition: DisclosurePartition, page: DisclosurePage, observed_at: datetime
    ) -> bool:
        # A failed parent check does not invalidate successfully saved child pages.
        # Keep them available for targeted issuer repair or a later verification.
        try:
            with self._connect() as connection, SQLiteTransaction(connection, immediate=True):
                ReconcileDisclosureQueries(connection, partition, page)
                connection.run(
                    "UPDATE partitions SET is_complete=1,next_page=1,expected_rows=?,received_rows=?,checked_at=?,failure='' "
                    "WHERE market=? AND start_date=? AND end_date=?",
                    (page.total, page.total, observed_at.isoformat(), *_key(partition)),
                )
                self._finish_partition(connection, partition, observed_at)
                connection.run("DELETE FROM partition_retries WHERE market=? AND start_date=? AND end_date=?", _key(partition))
            return True
        except DisclosureCoverageMismatchError as exc:
            if partition.page == 1 and page.total <= 100 * partition.page_size:
                # The checked children describe an earlier supplier population.
                # Read this one bounded parent from the response already in hand.
                # Keep every child row until a complete directory proves membership.
                self._commit_page(replace(partition, expected_rows=None, received_rows=0), page, observed_at,
                                  reset_invalid_cursor=False, recheck_parent=True)
                return not page.has_more
            if exc.refresh_required:
                # A smaller source set or changed sample really invalidates the
                # saved generation. Preserve its historical issuer membership.
                with self._connect() as connection, SQLiteTransaction(connection, immediate=True):
                    connection.run(
                        "UPDATE disclosure_queries SET next_page=1,expected_rows=NULL,received_rows=0,is_complete=0 "
                        "WHERE market=? AND start_date=? AND end_date=?",
                        _key(partition),
                    )
                    connection.run(
                        "DELETE FROM disclosure_query_rows WHERE market=? AND start_date=? AND end_date=?", _key(partition)
                    )
            raise

    def partition_retry(self, partition: DisclosurePartition, *, drift_retry_by: datetime | None = None) -> DisclosurePartitionRetry | None:
        with self._connect() as connection:
            row = connection.run(
                "SELECT r.retry_at,CASE WHEN r.scope='' THEN p.failure ELSE q.failure END "
                "FROM partition_retries r JOIN partitions p "
                "ON p.market=r.market AND p.start_date=r.start_date AND p.end_date=r.end_date "
                "LEFT JOIN disclosure_queries q ON q.market=r.market AND q.start_date=r.start_date "
                "AND q.end_date=r.end_date AND q.scope=r.scope "
                "WHERE r.market=? AND r.start_date=? AND r.end_date=? AND r.scope=?",
                DisclosureQueryKey(partition),
            ).fetchone()
            if row is None:
                return None
            if row[1] is None:
                raise ValueError("company_disclosure_retry_invalid")
            retry_at = datetime.fromisoformat(row[0])
            if (partition.query is None and row[1] in DISCLOSURE_PAGE_DRIFT and drift_retry_by is not None
                and retry_at > drift_retry_by and connection.run(
                    """SELECT 1 FROM disclosure_queries WHERE market=? AND start_date=? AND end_date=?
                    AND is_complete=1 AND failure='cninfo_query_coverage_mismatch' LIMIT 1""", _key(partition)
                ).fetchone()):
                DeferDisclosurePartition(connection, partition, drift_retry_by)
                retry_at = drift_retry_by
            return DisclosurePartitionRetry(retry_at, row[1])

    def defer_partition(self, partition: DisclosurePartition, retry_after: datetime) -> None:
        with self._connect() as connection, SQLiteTransaction(connection, immediate=True):
            DeferDisclosurePartition(connection, partition, retry_after)

    def _validate_page(self, partition: DisclosurePartition, page: DisclosurePage, *, reset_invalid_cursor: bool = True) -> None:
        if partition.expected_rows is not None and partition.expected_rows != page.total:
            if reset_invalid_cursor:
                self.restart_partition(partition)
            raise CompanyInputValidationFailure("cninfo_partition_changed")
        received = partition.received_rows + len(page.rows)
        if not page.has_more and received != page.total:
            if reset_invalid_cursor:
                self.restart_partition(partition)
            raise CompanyInputValidationFailure("cninfo_page_truncated")
        if page.has_more and received >= page.total:
            if reset_invalid_cursor:
                self.restart_partition(partition)
            raise CompanyInputValidationFailure("cninfo_page_count_inconsistent")
        links = tuple((item.identity, code) for item in page.rows for code in item.codes)
        duplicate = len(links) != len(set(links))
        if partition.page > 1:
            with self._connect() as connection:
                duplicate = duplicate or any(
                    connection.run(
                        "SELECT 1 FROM partition_rows WHERE market=? AND start_date=? AND end_date=? AND source_key=? AND code=?",
                        (*_key(partition), identity, code),
                    ).fetchone()
                    is not None
                    for identity, code in links
                )
        if duplicate:
            if reset_invalid_cursor:
                self.restart_partition(partition)
            raise CompanyInputValidationFailure("cninfo_duplicate_page_links")

    def restart_partition(self, partition: DisclosurePartition) -> None:
        with self._connect() as connection, SQLiteTransaction(connection, immediate=True):
            if partition.query is not None:
                RestartDisclosureQuery(connection, partition)
                return
            connection.run(
                "UPDATE partitions SET next_page=1,expected_rows=NULL,received_rows=0,is_complete=0 "
                "WHERE market=? AND start_date=? AND end_date=?",
                _key(partition),
            )

    def partition_failure(self, partition: DisclosurePartition, failure: str) -> None:
        with self._connect() as connection, SQLiteTransaction(connection, immediate=True):
            if partition.query is not None:
                connection.run(
                    "UPDATE disclosure_queries SET failure=? WHERE market=? AND start_date=? AND end_date=? AND scope=?",
                    (failure, *DisclosureQueryKey(partition)),
                )
            connection.run(
                "UPDATE partitions SET failure=? WHERE market=? AND start_date=? AND end_date=?", (failure, *_key(partition))
            )
            MarkCompanyMarketDirty(connection, partition.market)

    def _write_disclosures(self, connection: SQLiteConnection, rows: Sequence[Disclosure]) -> int:
        existing: dict[tuple[str, str], str] = {}
        previous_codes: dict[tuple[str, str], set[str]] = {}
        for offset in range(0, len(rows), 128):
            batch = rows[offset:offset + 128]
            placeholders = ",".join("(?,?)" for _ in batch)
            parameters = tuple(value for item in batch for value in (item.source, item.identity))
            for row in connection.run(
                f"WITH requested(source,source_key) AS (VALUES {placeholders}) "
                "SELECT d.source,d.source_key,d.record_hash,c.code FROM requested r "
                "JOIN disclosures d ON d.source=r.source AND d.source_key=r.source_key "
                "LEFT JOIN disclosure_codes c ON c.disclosure_id=d.id",
                parameters,
            ):
                key = (str(row[0]), str(row[1]))
                existing[key] = str(row[2])
                if row[3] is not None:
                    previous_codes.setdefault(key, set()).add(str(row[3]))
        affected = tuple(
            item
            for item in rows
            if existing.get((item.source, item.identity)) != item.digest
        )
        # A new association on an unchanged record also invalidates single-issuer evidence.
        prior_issuers: set[str] = set()
        for item in rows:
            key = (item.source, item.identity)
            prior = previous_codes.get(key)
            if prior and (existing[key] != item.digest or not prior.issuperset(item.codes)):
                prior_issuers.update(prior)
        MarkCompanyDirty(connection, tuple(prior_issuers))
        changes = connection.run_many(
            "INSERT INTO disclosures(source,source_key,kind,title,published_at,url,record_hash) VALUES(?,?,?,?,?,?,?) "
            "ON CONFLICT(source,source_key) DO UPDATE SET title=excluded.title,published_at=excluded.published_at,"
            "url=excluded.url,record_hash=excluded.record_hash,body_hash=NULL,body_retained=0,body_checked=0 WHERE record_hash<>excluded.record_hash",
            (
                (
                    item.source,
                    item.identity,
                    item.kind,
                    item.title,
                    item.published_at.isoformat(),
                    item.url,
                    item.digest,
                )
                for item in rows
            ),
        ).rowcount
        links = connection.run_many(
            "INSERT OR IGNORE INTO disclosure_codes(code,disclosure_id) "
            "SELECT ?,id FROM disclosures WHERE source=? AND source_key=?",
            ((code, item.source, item.identity) for item in rows for code in item.codes),
        ).rowcount
        connection.run_many(
            "DELETE FROM document_extractions WHERE disclosure_id=(SELECT id FROM disclosures "
            "WHERE source=? AND source_key=?) AND record_hash<>(SELECT record_hash FROM disclosures "
            "WHERE id=document_extractions.disclosure_id)",
            ((item.source, item.identity) for item in affected),
        )
        IndexCompanyDocument(connection, affected)
        MarkCompanyDirty(connection, tuple({code for item in (rows if links else affected) for code in item.codes}))
        return changes

    def document_stage(self, item: Disclosure, stage: str) -> None:
        local = self._raw_files.local(item) if self._raw_files is not None else None
        with self._connect(accepted_document=True) as connection, SQLiteTransaction(connection, immediate=True):
            connection.run(
                "INSERT INTO document_tasks(source,source_key,record_hash,stage,path,payload_hash,size) VALUES(?,?,?,?,?,?,?) "
                "ON CONFLICT(source,source_key,record_hash) DO UPDATE SET stage=excluded.stage,"
                "path=COALESCE(excluded.path,path),payload_hash=COALESCE(excluded.payload_hash,payload_hash),size=COALESCE(excluded.size,size)",
                (item.source, item.identity, item.digest, stage, str(local.path.relative_to(self.raw_root)) if local else None,
                 local.payload_hash if local else None, local.size if local else None),
            )

    def record_failure(self, record: DownloadFailureRecord, *, configuration: DownloadFailureConfiguration) -> None:
        with self._connect(accepted_document=True) as connection, SQLiteTransaction(connection, immediate=True):
            WriteDownloadFailure(connection, record, configuration)

    def recover_required_text(self, source_key: str, text: str, observed_at: datetime) -> bool:
        self._check_cancelled()
        reserve = partial(self._raw_files.reserve, self._documents.root, analysis=True) if self._raw_files is not None else None
        with self._connect() as collected, SQLiteTransaction(collected, immediate=True), self._session(
            self.facts_path, SQLiteConnectionOptions(read_only=True), sqlite_policy=self._sqlite_policy,
            cancel_requested=self._cancel_requested,
        ) as formal:
            return RecoverRequiredCompanyText(
                collected, formal, source_key, text, observed_at, self._facts.extraction_hash,
                self._documents, self._check_cancelled, reserve,
            )

    def accept_required_document(
        self, scope: CompanySyncRoundScope, item: Disclosure, body_hash: bytes, payload_hash: bytes,
        *, text: str | None = None,
    ) -> bool:
        """Accept the exact required original and queue its field reproof in one source transaction."""
        self._check_cancelled()
        if len(item.codes) != 1 or item.codes[0] not in scope.codes:
            return False
        code = item.codes[0]
        reserve = partial(self._raw_files.reserve, self._documents.root, analysis=True) if self._raw_files is not None else None
        with self._connect() as collected, SQLiteTransaction(collected, immediate=True), self._session(
            self.facts_path, SQLiteConnectionOptions(read_only=True), sqlite_policy=self._sqlite_policy,
            cancel_requested=self._cancel_requested,
        ) as formal, SQLiteTransaction(formal):
            row = collected.run("""SELECT d.*,c.code FROM disclosures d JOIN disclosure_codes c ON c.disclosure_id=d.id
                JOIN document_extractions x ON x.disclosure_id=d.id AND x.record_hash=d.record_hash
                WHERE d.source=? AND d.source_key=? AND d.record_hash=? AND c.code=? AND x.payload_hash=?
                AND EXISTS(SELECT 1 FROM company_material_dependencies m WHERE m.disclosure_id=d.id AND m.code=c.code
                    AND m.record_hash=d.record_hash AND m.body_hash=? AND (d.body_hash IS NULL OR d.body_hash=m.body_hash)
                    AND m.extraction_hash=?)""",
                (item.source, item.identity, item.digest, code, payload_hash, body_hash, self._facts.extraction_hash)).fetchone()
            if row is None or DecodeCompanyDisclosure(row) != item:
                return False
            if text is None and (not row["body_retained"] or not row["body_checked"] or row["body_hash"] != body_hash):
                return False
            try:
                if text is None:
                    text = self._documents.read(body_hash, check=self._check_cancelled)
                restored = RecoverRequiredCompanyText(
                    collected, formal, item.identity, text, scope.cutoff, self._facts.extraction_hash,
                    self._documents, self._check_cancelled, reserve,
                )
            except (FileNotFoundError, EOFError, ValueError, gzip.BadGzipFile, zlib.error):
                return False
            RecordRecoveredCompanyInput(collected, scope.identity, CompanyRecoveredInput(code, item.source, item.identity,
                item.digest, body_hash), material_restored=restored)
            return True

    def recover_published_field_material(
        self, retained_source: Path, scope: CompanySyncRoundScope, *, check: Callable[[], None],
    ) -> int:
        """Recover explicitly selected prior field sources and queue normal reproof under the company writer lock."""
        retained_source = retained_source.expanduser().absolute()
        if (not retained_source.is_file() or any(path.is_symlink() for path in (retained_source, *retained_source.parents))
            or retained_source.samefile(self.path) or retained_source.samefile(self.facts_path)):
            raise ValueError("company_retained_source_path_invalid")
        options = SQLiteConnectionOptions(read_only=True, query_only=True)
        count = 0
        with (self._session(retained_source, options, sqlite_policy=self._sqlite_policy) as retained,
              SQLiteTransaction(retained), self._session(self.facts_path, options, sqlite_policy=self._sqlite_policy) as formal,
              SQLiteTransaction(formal), self._connect() as collected, SQLiteTransaction(collected, immediate=True)):
            # Use current material and citation tables only. Structured-source cursors and
            # prior field conclusions stay in the explicitly supplied offline copy.
            EnsureSQLiteSchema(retained, SQLiteSchema(COMPANY_MATERIAL_STATEMENTS))
            if ReadCompanyPublicationIdentity(retained) is None:
                return 0
            head = ReadCompanyPublicationIdentity(formal)
            if head is None or head.extraction_hash != self._facts.extraction_hash:
                return 0
            codes = frozenset(row[0] for row in collected.run("SELECT code FROM company_population")).intersection(scope.codes)
            identity = scope.identity
            for item, digest in ReadRetainedCompanyFieldMaterial(retained, formal, codes, scope.cutoff, head.extraction_hash, check):
                current = collected.run("""SELECT d.*,c.code FROM disclosures d
                    LEFT JOIN disclosure_codes c ON c.disclosure_id=d.id WHERE d.source=? AND d.source_key=?""",
                    (item.source, item.identity),
                ).fetchall()
                code = item.codes[0]
                if current:
                    row = current[0]
                    if (len(current) != 1 or row["code"] != code or DecodeCompanyDisclosure(row) != item
                        or row["body_hash"] not in (None, digest)
                        or row["body_hash"] == digest and row["body_checked"] and row["body_retained"]):
                        continue
                elif collected.run("""SELECT 1 FROM coverage WHERE market=? AND ? BETWEEN start_date AND end_date LIMIT 1""",
                    (EvidenceMarket(code), item.published_at.date().isoformat())).fetchone() is not None:
                    continue
                try:
                    body = self._documents.read(digest, check=check)
                except (FileNotFoundError, EOFError, ValueError, gzip.BadGzipFile, zlib.error):
                    continue
                issuers = ExtractCompanyAnnouncementNumbers(body).issuer_codes
                if issuers and code not in issuers:
                    continue
                self._write_disclosures(collected, (item,))
                collected.run("""UPDATE disclosures SET body_hash=?,body_checked=1,body_retained=1
                    WHERE source=? AND source_key=? AND record_hash=?""", (digest, item.source, item.identity, item.digest))
                MarkCompanyDirty(collected, (code,))
                RecordRecoveredCompanyInput(collected, identity, CompanyRecoveredInput(code, item.source, item.identity, item.digest, digest),
                    material_restored=True)
                count += 1
            check()
        return count

    def commit_document(
        self, item: Disclosure, extraction: CompanyDocumentExtraction, extracted_at: datetime, *, cutoff: datetime | None = None,
    ) -> bool:
        self._check_cancelled()
        if extracted_at.utcoffset() is None:
            raise ValueError("company_material_time_invalid")
        # A result already accepted by the main thread is drained on cancellation.
        with self._connect(accepted_document=True) as connection:
            existing = connection.run(
                "SELECT id FROM disclosures WHERE source=? AND source_key=? AND record_hash=? AND body_checked=0",
                (item.source, item.identity, item.digest),
            ).fetchone()
        if existing is None:
            return False
        numbers = ExtractCompanyAnnouncementNumbers(extraction.text)
        candidate = ExtractCompanyLinkCandidate(CompanyDocument(item, extraction.text, True), cutoff or extracted_at, self._event_policy)
        reserve = partial(self._raw_files.reserve, self._documents.root, analysis=True) if self._raw_files is not None else None
        # Pin the prepared file, without holding its lock across a SQLite wait.
        with (
            self._documents.prepare(extraction.text, reserve=reserve) as digest,
            self._connect(accepted_document=True) as connection,
            SQLiteTransaction(connection, immediate=True),
        ):
            # A concurrent version/result change cannot acquire a reference or receipt.
            existing = connection.run(
                "SELECT id FROM disclosures WHERE source=? AND source_key=? AND record_hash=? AND body_checked=0",
                (item.source, item.identity, item.digest),
            ).fetchone()
            if existing is None:
                return False
            WriteCompanyAnnouncementNumbers(connection, existing[0], item.digest, digest, numbers)
            connection.run(
                "DELETE FROM document_link_candidates WHERE source=? AND source_key=? AND record_hash=? AND extraction_hash=?",
                (item.source, item.identity, item.digest, self._facts.extraction_hash),
            )
            if candidate is not None:
                connection.run("INSERT OR REPLACE INTO document_link_candidates VALUES(?,?,?,?,?)",
                               (item.source, item.identity, item.digest, self._facts.extraction_hash, EncodeCompanyLink(candidate)))
            changed = connection.run(
                "UPDATE disclosures SET body_hash=?,body_checked=1,body_retained=1 WHERE source=? AND source_key=? AND record_hash=? AND body_checked=0",
                (digest, item.source, item.identity, item.digest),
            ).rowcount
            if not changed:
                return False
            WriteCompanyContractLinkRules(connection, item, digest, self._facts.extraction_hash, candidate)
            connection.run(
                "INSERT OR REPLACE INTO document_extractions(disclosure_id,record_hash,payload_hash,method,policy_id,quality,extracted_at) "
                "SELECT id,record_hash,?,?,?,?,? FROM disclosures WHERE source=? AND source_key=? AND record_hash=?",
                (
                    extraction.payload_hash,
                    extraction.method,
                    extraction.policy_id,
                    extraction.quality,
                    extracted_at.astimezone(ZoneInfo("Asia/Shanghai")).isoformat(),
                    item.source,
                    item.identity,
                    item.digest,
                ),
            )
            connection.run(
                "DELETE FROM document_retries WHERE disclosure_id IN "
                "(SELECT id FROM disclosures WHERE source=? AND source_key=? AND record_hash=?)",
                (item.source, item.identity, item.digest),
            )
            MarkCompanyDirty(
                connection,
                tuple(
                    row[0]
                    for row in connection.run(
                        "SELECT c.code FROM disclosure_codes c JOIN disclosures d ON d.id=c.disclosure_id WHERE d.source=? AND d.source_key=?",
                        (item.source, item.identity),
                    )
                ),
            )
        self.document_stage(item, "analyzed")
        return True

    def document_retry(self, item: Disclosure, policy: str) -> DocumentRetry | None:
        with self._connect() as connection:
            row = connection.run(
                "SELECT r.failure,r.retry_at FROM document_retries r JOIN disclosures d ON d.id=r.disclosure_id "
                "WHERE d.source=? AND d.source_key=? AND d.record_hash=? AND r.record_hash=d.record_hash AND r.retry_policy_id=?",
                (item.source, item.identity, item.digest, policy),
            ).fetchone()
        return DocumentRetry(row[0], datetime.fromisoformat(row[1])) if row else None

    def document_ocr_timeouts(self, item: Disclosure, policy: str) -> int:
        with self._connect() as connection:
            row = connection.run(
                "SELECT r.ocr_timeout_attempts FROM document_retries r JOIN disclosures d ON d.id=r.disclosure_id "
                "WHERE d.source=? AND d.source_key=? AND d.record_hash=? AND r.record_hash=d.record_hash AND r.ocr_policy_id=?",
                (item.source, item.identity, item.digest, policy),
            ).fetchone()
        return int(row[0]) if row else 0

    def document_failure(
        self,
        item: Disclosure,
        policy: str,
        failure: str,
        attempted_at: datetime,
        retry_after: datetime,
        payload_hash: bytes | None = None,
        diagnostic: CompanyOcrDiagnostic | None = None,
        ocr_policy: str = "",
    ) -> None:
        encoded = json.dumps({
            "phase": diagnostic.phase, "page": diagnostic.page, "pages": diagnostic.pages,
            "characters": diagnostic.characters, "confidence": diagnostic.confidence,
            "segmentation_mode": diagnostic.segmentation_mode,
        }, separators=(",", ":"), allow_nan=False) if diagnostic is not None else None
        timeout = int(failure in {"disclosure_document_ocr_timeout", "disclosure_document_ocr_timeout_exhausted"})
        if self._raw_files is not None:
            self._raw_files.retain_failure(item, failure, policy, attempted_at.isoformat(), diagnostic)
        with self._connect() as connection, SQLiteTransaction(connection, immediate=True):
            connection.run(
                "INSERT INTO document_tasks(source,source_key,record_hash,stage) VALUES(?,?,?,'failed') "
                "ON CONFLICT(source,source_key,record_hash) DO UPDATE SET stage='failed'",
                (item.source, item.identity, item.digest),
            )
            connection.run(
                "INSERT INTO document_retries(disclosure_id,record_hash,retry_policy_id,failure,attempted_at,retry_at,attempts,payload_hash,ocr_diagnostic,ocr_policy_id,ocr_timeout_attempts) "
                "SELECT id,record_hash,?,?,?,?,1,?,?,?,? FROM disclosures WHERE source=? AND source_key=? AND record_hash=? "
                "ON CONFLICT(disclosure_id) DO UPDATE SET record_hash=excluded.record_hash,retry_policy_id=excluded.retry_policy_id,failure=excluded.failure,"
                "attempted_at=excluded.attempted_at,retry_at=excluded.retry_at,payload_hash=excluded.payload_hash,"
                "ocr_diagnostic=excluded.ocr_diagnostic,ocr_policy_id=excluded.ocr_policy_id,"
                "ocr_timeout_attempts=CASE WHEN document_retries.record_hash=excluded.record_hash "
                "AND document_retries.ocr_policy_id=excluded.ocr_policy_id THEN document_retries.ocr_timeout_attempts+excluded.ocr_timeout_attempts "
                "ELSE excluded.ocr_timeout_attempts END,"
                "attempts=CASE WHEN document_retries.record_hash=excluded.record_hash THEN document_retries.attempts+1 ELSE 1 END",
                (
                    policy,
                    failure,
                    attempted_at.isoformat(),
                    retry_after.isoformat(),
                    payload_hash,
                    encoded,
                    ocr_policy,
                    timeout,
                    item.source,
                    item.identity,
                    item.digest,
                ),
            )


def _reopen_intraday_coverage(
    connection: SQLiteConnection,
    market: Market,
    start: date,
    end: date,
    *,
    before: datetime | None = None,
) -> None:
    # A split is a recovery strategy for a single enumeration. A completed
    # intraday sample needs a new market query at the next observation.
    limit = before.isoformat() if before is not None else (end + timedelta(days=1)).isoformat()
    rows = connection.run("""SELECT c.market,c.start_date,c.end_date FROM coverage c
        JOIN partitions p USING(market,start_date,end_date) WHERE c.market=? AND c.start_date=c.end_date
        AND c.end_date BETWEEN ? AND ? AND substr(c.checked_at,1,10)=c.end_date AND p.is_complete=1
        AND c.checked_at<?""",
        (market, start.isoformat(), end.isoformat(), limit)).fetchall()
    for row in rows:
        key = (row[0], row[1], row[2])
        connection.run("""UPDATE partitions SET next_page=1,expected_rows=NULL,received_rows=0,
            is_complete=0,checked_at=NULL,failure='' WHERE market=? AND start_date=? AND end_date=?""", key)
        connection.run("""DELETE FROM disclosure_query_contracts
            WHERE market=? AND start_date=? AND end_date=? AND scope<>''""", key)
        for table in ("partition_rows", "disclosure_queries", "partition_retries", "coverage"):
            connection.run(f"DELETE FROM {table} WHERE market=? AND start_date=? AND end_date=?", key)
    if rows:
        MarkCompanyMarketDirty(connection, market)


def _unstarted_edges(connection: SQLiteConnection, market: Market, start: date) -> tuple[tuple[str, str, str], ...] | None:
    day = start.isoformat()
    keys = []
    for row in connection.run("""SELECT market,start_date,end_date,next_page,expected_rows,received_rows,failure
        FROM partitions WHERE market=? AND start_date<? AND end_date>=? AND is_complete=0""", (market, day, day)):
        key = (row[0], row[1], row[2])
        if tuple(row)[3:] != (1, None, 0, "") or any(connection.run(
            f"SELECT 1 FROM {table} WHERE market=? AND start_date=? AND end_date=? LIMIT 1", key).fetchone()
            for table in ("partition_rows", "disclosure_queries", "partition_retries", "coverage")):
            return None
        keys.append(key)
    return tuple(keys)


def _key(partition: DisclosurePartition) -> tuple[str, str, str]:
    return partition.market, partition.start.isoformat(), partition.end.isoformat()


__all__ = ["SQLiteCompanyMaterialIndex"]
