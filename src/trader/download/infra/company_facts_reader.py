"""Read the compact company publication without loading source bodies."""

from __future__ import annotations

import sqlite3
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from typing import cast

from trader.download.application.company_round_progress import (
    CompanyEventFieldCoverage,
    CompanyFieldOutcomeCounts,
    CompanyFormalCoverage,
)
from trader.download.domain.company_document_links import CompanyDocumentLinkSnapshot, CompanyRiskReceipt
from trader.download.domain.company_events import CompanyDataState, CompanyEventPolicy, RepurchasePurpose
from trader.download.domain.company_facts import CompanyFacts
from trader.download.domain.company_field_results import CompanyFieldName, CompanyFieldSnapshot
from trader.download.domain.company_source_records import CompanyFinancialField, CompanyFinancialScoringObservation
from trader.download.infra.company_document_link_rows import ReadCompanyDocumentLinks
from trader.download.infra.company_evidence_adoption import (
    COMPANY_FINANCIAL_ADOPTION,
    COMPANY_RISK_ADOPTION,
    ProjectCompanyEvidenceAdoptions,
)
from trader.download.infra.company_fact_rows import ReadCompanyFactRows
from trader.download.infra.company_facts_index import ReadCompanyPublicationIdentity
from trader.download.infra.company_facts_protocol import (
    DATA_STATES,
    EVIDENCE_SOURCES,
    REPURCHASE_PURPOSES,
    REVIEW_REASONS,
    REVIEW_SCOPES,
    CompanyExtractionHash,
    CompanyIdentifier,
    CompanyInteger,
    EncodeCompanyDate,
    EncodeCompanyTime,
    RequireCompanyTime,
)
from trader.download.infra.company_facts_schema import COMPANY_FACTS_SCHEMA
from trader.download.infra.company_field_publication import CompanyFieldProofRulesHash
from trader.download.infra.company_field_result_rows import ReadCompanyFieldResults
from trader.download.infra.company_financial_observations import (
    CountCompanyFinancialScoringObservations,
    ReadCompanyFinancialScoringSelection,
)
from trader.download.infra.company_sync_io import CompanySyncIoBudget
from trader.infra.sqlite_connection import (
    EnsureSQLiteSchema,
    SQLiteConnection,
    SQLiteConnectionOptions,
    SQLiteSession,
    SQLiteTransaction,
)
from trader.infra.sqlite_policy import SQLiteIoPolicy
from trader.infra.sqlite_publication import VerifiedSQLitePublication, VerifySQLiteFile

_FINANCIAL_FIELDS: tuple[CompanyFinancialField, ...] = (
    "basic_eps", "book_value_per_share", "revenue_growth_pct", "net_profit_growth_pct",
    "core_profit_growth_pct", "roe_pct", "parent_net_profit", "core_net_profit",
)


class SQLiteCompanyEvidenceReader:
    """Only the published, indexed projection is visible to recommendation."""

    def __init__(
        self, path: Path, *, event_policy: CompanyEventPolicy, sqlite_policy: SQLiteIoPolicy,
        io_budget: CompanySyncIoBudget | None = None,
    ) -> None:
        self._sqlite_policy = sqlite_policy
        self._io_budget = io_budget
        self.path = path
        self._extraction_hash = CompanyExtractionHash(event_policy)
        self._unlock_days = event_policy.unlock_days
        self._file_verification: VerifiedSQLitePublication | None = None

    @contextmanager
    def _session(self, *, cancel_requested: Callable[[], bool] | None = None) -> Iterator[SQLiteConnection]:
        if self._io_budget is not None:
            with self._io_budget.session(self.path, SQLiteConnectionOptions(read_only=True),
                sqlite_policy=self._sqlite_policy, cancel_requested=cancel_requested) as connection:
                yield connection
        else:
            with SQLiteSession(self.path, SQLiteConnectionOptions(read_only=True),
                sqlite_policy=self._sqlite_policy, cancel_requested=cancel_requested) as connection:
                yield connection

    def _publication_version(self, connection: SQLiteConnection, *, check: Callable[[], None] | None = None) -> str:
        if check is not None:
            check()
        EnsureSQLiteSchema(connection, COMPANY_FACTS_SCHEMA, exact=True)
        identity = ReadCompanyPublicationIdentity(connection)
        if check is not None:
            check()
        if identity is None:
            return ""
        self._file_verification = VerifySQLiteFile(
            self.path,
            sqlite_policy=self._sqlite_policy,
            previous=self._file_verification,
            check=check,
        )
        if identity.extraction_hash != self._extraction_hash:
            raise ValueError("company_publication_identity_mismatch")
        return identity.content_hash.hex()

    def read_document_links(
        self, codes: Sequence[str], *, cancel_requested: Callable[[], bool] | None = None,
    ) -> CompanyDocumentLinkSnapshot:
        """Preload links from the same formal owner; never inspect collection state."""
        def check() -> None:
            if cancel_requested is not None and cancel_requested():
                raise InterruptedError("company_document_link_read_cancelled")

        check()
        if not self.path.exists():
            return CompanyDocumentLinkSnapshot("", ())
        try:
            with self._session(cancel_requested=cancel_requested) as connection:
                with SQLiteTransaction(connection):
                    version = self._publication_version(connection, check=check)
                    links = ReadCompanyDocumentLinks(connection, codes) if version else ()
                    receipts = self._risk_receipts(connection, codes, check) if links else ()
                    check()
                    return CompanyDocumentLinkSnapshot(version, links, receipts)
        except sqlite3.Error as exc:
            if cancel_requested is not None and cancel_requested():
                raise InterruptedError("company_document_link_read_cancelled") from exc
            raise RuntimeError("company_evidence_links_unavailable") from exc

    def _risk_receipts(
        self, connection: SQLiteConnection, codes: Sequence[str], check: Callable[[], None],
    ) -> tuple[CompanyRiskReceipt, ...]:
        """Date hard risks independently only when every original has an exact checked receipt."""
        requested = tuple(sorted(set(codes)))
        sources = ",".join("(?,?)" for _ in EVIDENCE_SOURCES)
        bindings = tuple(value for pair in EVIDENCE_SOURCES.items() for value in pair)
        receipts: list[CompanyRiskReceipt] = []
        for offset in range(0, len(requested), 512):
            check()
            batch = requested[offset:offset + 512]
            slots = ",".join("?" for _ in batch)
            for row in connection.run(f"""
                WITH sources(name, id) AS (VALUES {sources})
                SELECT e.code, e.event_key,
                       max(e.last_disclosed_at, e.effective_at, max(r.published_at), coalesce(max(a.published_at), 0))
                FROM company_risk_event e
                JOIN company_risk_evidence l ON l.risk_id=e.id
                JOIN company_evidence_ref ref ON ref.id=l.evidence_id
                LEFT JOIN sources s ON s.id=ref.source
                LEFT JOIN company_document_link d ON d.code=e.code AND d.source=s.name
                    AND d.evidence_id=ref.source_key AND d.body_checked=1
                LEFT JOIN company_input_receipt r ON r.code=d.code AND r.source=d.source AND r.source_key=d.evidence_id
                    AND r.record_hash=d.record_hash AND r.extraction_hash=? AND r.outcome='valid'
                    AND length(r.body_hash)=32 AND r.published_at>=d.published_at
                LEFT JOIN company_input_receipt a ON a.code=r.code AND a.source=r.source AND a.source_key=r.source_key
                    AND a.record_hash=r.record_hash AND a.body_hash=r.body_hash AND a.policy_id GLOB ?
                WHERE e.level=4 AND e.code IN ({slots})
                GROUP BY e.id HAVING count(*)=count(r.published_at)
                ORDER BY e.code, e.event_key
            """, (*bindings, self._extraction_hash, COMPANY_RISK_ADOPTION + "*", *batch)):
                receipts.append(CompanyRiskReceipt(
                    CompanyIdentifier(row[0]), CompanyIdentifier(row[1]), RequireCompanyTime(row[2]),
                ))
        return tuple(receipts)

    def read(self, codes: Sequence[str]) -> tuple[CompanyFacts, ...]:
        snapshots: list[CompanyFacts] = []
        self.visit(codes, snapshots.append)
        return tuple(snapshots)

    def read_financial_scoring_observations(
        self,
        codes: Sequence[str],
        *,
        as_of: datetime,
        cancel_requested: Callable[[], bool] | None = None,
    ) -> tuple[CompanyFinancialScoringObservation, ...]:
        """Read supplier scoring observations from the sealed formal publication."""
        def check_cancelled() -> None:
            if cancel_requested is not None and cancel_requested():
                raise InterruptedError("company_financial_scoring_read_cancelled")

        check_cancelled()
        if as_of.utcoffset() is None:
            raise ValueError("company_financial_scoring_cutoff_invalid")
        if not self.path.exists():
            return ()
        requested = tuple(sorted(set(codes)))
        try:
            with self._session(cancel_requested=cancel_requested) as connection, SQLiteTransaction(connection):
                if not self._publication_version(connection, check=check_cancelled):
                    return ()
                observations: list[CompanyFinancialScoringObservation] = []
                for offset in range(0, len(requested), 512):
                    check_cancelled()
                    observations.extend(ReadCompanyFinancialScoringSelection(
                        connection, requested[offset : offset + 512], as_of, self._extraction_hash,
                    ).readable)
                check_cancelled()
                return tuple(observations)
        except sqlite3.Error as exc:
            if cancel_requested is not None and cancel_requested():
                raise InterruptedError("company_financial_scoring_read_cancelled") from exc
            raise RuntimeError("company_financial_scoring_unreadable") from exc

    def read_fields(
        self, codes: Sequence[str], *, cancel_requested: Callable[[], bool] | None = None,
    ) -> CompanyFieldSnapshot:
        """Return only published field conclusions with their pinned fact identity."""
        def check_cancelled() -> None:
            if cancel_requested is not None and cancel_requested():
                raise InterruptedError("company_field_read_cancelled")

        check_cancelled()
        if not self.path.exists():
            return CompanyFieldSnapshot("", ())
        try:
            with self._session(cancel_requested=cancel_requested) as connection:
                with SQLiteTransaction(connection):
                    version = self._publication_version(connection, check=check_cancelled)
                    results = ReadCompanyFieldResults(connection, codes) if version else ()
                    if results:
                        self._require_current_field_rules(connection)
                    check_cancelled()
                    return CompanyFieldSnapshot(version, results)
        except sqlite3.Error as exc:
            if cancel_requested is not None and cancel_requested():
                raise InterruptedError("company_field_read_cancelled") from exc
            raise RuntimeError("company_fields_unreadable") from exc

    @staticmethod
    def _require_current_field_rules(connection: SQLiteConnection) -> None:
        marker = connection.run("SELECT rules_hash FROM company_field_proof_rule WHERE singleton=1").fetchone()
        if marker is None or marker[0] != CompanyFieldProofRulesHash():
            raise ValueError("company_field_rules_unreproved")

    def read_field_counts(
        self,
        *,
        codes: Sequence[str] = (),
        as_of: datetime | None = None,
        scoring_as_of: datetime | None = None,
        cancel_requested: Callable[[], bool] | None = None,
    ) -> CompanyFieldOutcomeCounts | None:
        """Count conclusions and pending documents from the same formal snapshot."""
        def check_cancelled() -> None:
            if cancel_requested is not None and cancel_requested():
                raise InterruptedError("company_field_read_cancelled")

        check_cancelled()
        if not self.path.exists():
            return None
        try:
            with self._session(cancel_requested=cancel_requested) as connection, SQLiteTransaction(connection):
                version = self._publication_version(connection, check=check_cancelled)
                if not version:
                    return None
                total, verified, present, pending, undisclosed, inapplicable, documents = connection.run("""
                    SELECT COUNT(*),
                      COUNT(CASE WHEN state='verified' THEN 1 END),
                      COUNT(CASE WHEN state='present_unverified' THEN 1 END),
                      COUNT(CASE WHEN applicable=1 AND state NOT IN ('verified', 'present_unverified', 'not_disclosed') THEN 1 END),
                      COUNT(CASE WHEN state='not_disclosed' THEN 1 END),
                      COUNT(CASE WHEN applicable=0 THEN 1 END),
                      (SELECT COALESCE(SUM(pending_docs), 0) FROM company_facts)
                    FROM company_field_result
                    """).require_one()
                if total:
                    self._require_current_field_rules(connection)
                coverage = self._coverage(
                    connection, codes, as_of, check_cancelled, scoring_as_of=scoring_as_of,
                ) if as_of is not None else None
                check_cancelled()
                return CompanyFieldOutcomeCounts(
                    version,
                    CompanyInteger(verified),
                    CompanyInteger(present),
                    CompanyInteger(pending),
                    CompanyInteger(undisclosed),
                    CompanyInteger(inapplicable),
                    CompanyInteger(documents),
                    coverage,
                )
        except sqlite3.Error as exc:
            if cancel_requested is not None and cancel_requested():
                raise InterruptedError("company_field_read_cancelled") from exc
            raise RuntimeError("company_fields_unreadable") from exc

    def _coverage(
        self, connection: SQLiteConnection, codes: Sequence[str], as_of: datetime, check: Callable[[], None],
        *, scoring_as_of: datetime | None = None,
    ) -> CompanyFormalCoverage:
        requested = tuple(sorted(set(codes)))
        if as_of.utcoffset() is None or len(requested) > 12_000:
            raise ValueError("company_coverage_scope_invalid")
        complete, partial = (DATA_STATES[state] for state in (CompanyDataState.COMPLETE, CompanyDataState.PARTIAL))
        target_day = EncodeCompanyDate(as_of.date())
        horizon = EncodeCompanyDate(as_of.date() + timedelta(days=self._unlock_days))
        cutoff = EncodeCompanyTime(as_of)
        # The terminal freezes the business window but observes formal commits at the actual read time.
        visible_at = EncodeCompanyTime(scoring_as_of if scoring_as_of is not None else as_of)
        annual_start = EncodeCompanyDate(as_of.date() - timedelta(days=365))
        failures = tuple(REVIEW_REASONS[name] for name in (
            "source_unavailable", "access_denied", "rate_limited", "timeout", "schema_invalid",
            "coverage_mismatch", "filter_ignored", "source_changed", "extraction_unsupported",
        ))
        totals = [0] * (15 + len(_FINANCIAL_FIELDS))
        other_totals: dict[CompanyFieldName, list[int]] = {}
        reduction_totals: dict[CompanyFieldName, list[int]] = {}
        for offset in range(0, len(requested), 512):
            check()
            batch = requested[offset : offset + 512]
            slots = ",".join("?" for _ in batch)
            row = connection.run(f"""
                WITH failed AS (
                    SELECT code, MAX(scope=?) AS financial, MAX(scope=?) AS pledge, MAX(scope=?) AS unlock,
                      MAX(scope=?) AS risk FROM company_review WHERE detected_at<=?
                      AND reason IN ({','.join('?' for _ in failures)}) AND code IN ({slots}) GROUP BY code
                ), late AS (
                    SELECT DISTINCT code FROM company_input_receipt WHERE published_at>?
                      AND (policy_id GLOB ? OR policy_id GLOB ?) AND code IN ({slots})
                ), scoped AS (
                    SELECT f.finance_state=? AS finance_complete,
                      late.code IS NULL AND f.disclosed_at<=? AND f.report_date<=? AS scoring_report,
                      late.code IS NULL AND l.disclosed_at<=? AND l.report_date<=? AS latest_report,
                      f.eps, f.bps, f.revenue_growth_pct, f.profit_growth_pct, f.core_profit_growth_pct, f.roe_pct,
                      f.parent_profit AS scoring_parent_profit, f.core_profit AS scoring_core_profit,
                      l.parent_profit AS latest_parent_profit, l.core_profit AS latest_core_profit,
                      f.pledge_state=? AND f.pledge_date<=? AS pledge, f.pledge_pct,
                      f.unlock_state=? AND f.unlock_checked_at<=? AND f.unlock_end_date>=? AS unlock,
                      f.unlock_state=? AND f.published_at<=? AND late.code IS NULL AS unlock_partial,
                      EXISTS(SELECT 1 FROM company_unlock u WHERE u.code=f.code
                        AND u.unlock_date BETWEEN ? AND ?) AS scheduled,
                      f.announcement_state=? AND f.announcement_start_date<=? AND f.announcement_end_date>=?
                        AND f.pending_docs=0 AS announcement_complete, f.announcement_state=? AND late.code IS NULL AS announcement_partial,
                      late.code IS NULL AND EXISTS(SELECT 1 FROM company_risk_event r WHERE r.code=f.code AND r.first_disclosed_at<=?) AS risk,
                      failed.financial AS financial_failed, failed.pledge AS pledge_failed,
                      failed.unlock AS unlock_failed, failed.risk AS risk_failed,
                      f.published_at<=? AND late.code IS NULL AS adopted
                    FROM company_facts f LEFT JOIN company_latest_financial l ON l.code=f.code
                    LEFT JOIN failed ON failed.code=f.code LEFT JOIN late ON late.code=f.code
                    WHERE f.code IN ({slots})
                ), visible AS (
                    SELECT scoped.*,
                      CASE WHEN latest_report THEN latest_parent_profit WHEN scoring_report THEN scoring_parent_profit END AS parent_profit,
                      CASE WHEN latest_report THEN latest_core_profit WHEN scoring_report THEN scoring_core_profit END AS core_profit
                    FROM scoped
                )
                SELECT COUNT(CASE WHEN adopted AND finance_complete AND scoring_report THEN 1 END),
                  COUNT(CASE WHEN parent_profit IS NOT NULL AND core_profit IS NOT NULL THEN 1 END),
                  COUNT(CASE WHEN adopted AND pledge AND pledge_pct>0 THEN 1 END),
                  COUNT(CASE WHEN adopted AND pledge AND pledge_pct=0 THEN 1 END),
                  COUNT(CASE WHEN adopted AND unlock AND scheduled THEN 1 END),
                  COUNT(CASE WHEN adopted AND unlock AND NOT scheduled THEN 1 END),
                  COUNT(CASE WHEN adopted AND announcement_complete THEN 1 END),
                  COUNT(CASE WHEN announcement_partial THEN 1 END),
                  COUNT(CASE WHEN risk THEN 1 END),
                  COUNT(CASE WHEN unlock_partial AND scheduled THEN 1 END),
                  COUNT(CASE WHEN adopted AND announcement_complete AND risk THEN 1 END),
                  COUNT(CASE WHEN adopted AND financial_failed AND NOT COALESCE(finance_complete AND scoring_report,0) THEN 1 END),
                  COUNT(CASE WHEN adopted AND pledge_failed AND NOT COALESCE(pledge AND pledge_pct IS NOT NULL,0) THEN 1 END),
                  COUNT(CASE WHEN adopted AND unlock_failed AND NOT COALESCE(unlock,0) THEN 1 END),
                  COUNT(CASE WHEN adopted AND risk_failed AND NOT COALESCE(announcement_complete,0) THEN 1 END),
                  COUNT(CASE WHEN scoring_report THEN eps END), COUNT(CASE WHEN scoring_report THEN bps END),
                  COUNT(CASE WHEN scoring_report THEN revenue_growth_pct END),
                  COUNT(CASE WHEN scoring_report THEN profit_growth_pct END),
                  COUNT(CASE WHEN scoring_report THEN core_profit_growth_pct END),
                  COUNT(CASE WHEN scoring_report THEN roe_pct END), COUNT(parent_profit), COUNT(core_profit)
                FROM visible
                """, (
                    REVIEW_SCOPES["financial"], REVIEW_SCOPES["pledge"], REVIEW_SCOPES["unlock"], REVIEW_SCOPES["risk"],
                    cutoff, *failures, *batch, visible_at, COMPANY_FINANCIAL_ADOPTION + "*", COMPANY_RISK_ADOPTION + "*", *batch,
                    complete, cutoff, target_day, cutoff, target_day, complete, target_day,
                    complete, cutoff, horizon, partial, cutoff, target_day, horizon, complete, annual_start, target_day,
                    partial, cutoff, cutoff, *batch,
                )).require_one()
            for index, value in enumerate(row):
                totals[index] += CompanyInteger(value)

            for field_row in connection.run(f"""
                WITH event_fields AS (
                    SELECT code, event_key, field, state, applicable,
                      field IN ('start_date','end_date','planned_pct','completion_disclosed_at') AS reduction
                    FROM company_field_result WHERE code IN ({slots})
                )
                SELECT e.reduction, e.field,
                  COUNT(CASE WHEN e.state='verified' THEN 1 END),
                  COUNT(CASE WHEN e.state='present_unverified' THEN 1 END),
                  COUNT(CASE WHEN e.applicable=1 AND e.state NOT IN ('verified','present_unverified','not_disclosed') THEN 1 END),
                  COUNT(CASE WHEN e.state='not_disclosed' THEN 1 END),
                  COUNT(CASE WHEN e.applicable=0 THEN 1 END),
                  COUNT(CASE WHEN e.applicable=1 AND (CASE e.field
                    WHEN 'start_date' THEN plan.start_date
                    WHEN 'end_date' THEN plan.end_date
                    WHEN 'planned_pct' THEN plan.planned_pct
                    WHEN 'completion_disclosed_at' THEN plan.completion_disclosed_at
                    WHEN 'actual_pct' THEN p.actual_pct
                    WHEN 'repurchase_purpose' THEN NULLIF(p.repurchase_purpose, ?)
                    WHEN 'contract_amount' THEN p.contract_amount
                    WHEN 'annual_revenue' THEN p.annual_revenue
                    WHEN 'revenue_report_date' THEN p.revenue_report_date
                    WHEN 'revenue_disclosed_at' THEN p.revenue_disclosed_at
                    WHEN 'contract_revenue_pct' THEN p.contract_revenue_pct
                    WHEN 'amount_basis' THEN NULLIF(p.amount_basis, 0)
                  END) IS NULL THEN 1 END)
                FROM event_fields e
                LEFT JOIN company_risk_event r ON e.reduction AND r.code=e.code AND r.event_key=e.event_key
                LEFT JOIN company_reduction_plan plan ON plan.risk_id=r.id
                LEFT JOIN company_positive_event p ON NOT e.reduction AND p.code=e.code AND p.event_key=e.event_key
                WHERE COALESCE(r.last_disclosed_at,p.last_disclosed_at)<=?
                GROUP BY e.reduction, e.field
                """, (*batch, REPURCHASE_PURPOSES[RepurchasePurpose.UNKNOWN], cutoff)):
                totals_by_field = reduction_totals if CompanyInteger(field_row[0]) else other_totals
                # The validated schema restricts this column to CompanyFieldName.
                field = cast(CompanyFieldName, field_row[1])
                field_totals = totals_by_field.setdefault(field, [0] * 6)
                for index, value in enumerate(field_row[2:]):
                    field_totals[index] += CompanyInteger(value)

        (financial_complete, latest_profit_values, pledge_with_value, pledge_without_event,
         unlock_with_event, unlock_without_event, announcement_complete, announcement_partial,
         verified_risk_stocks, unlock_partial_with_event, complete_with_risk, financial_failed, pledge_failed,
         unlock_failed, announcement_failed, *financial_counts) = totals
        financial_scoring_stocks = CountCompanyFinancialScoringObservations(
            connection, requested, scoring_as_of, self._extraction_hash,
        ) if scoring_as_of is not None else None
        return CompanyFormalCoverage(
            stocks=len(requested),
            financial_complete=financial_complete,
            financial_scoring_stocks=financial_scoring_stocks,
            latest_profit_values=latest_profit_values,
            pledge_with_value=pledge_with_value,
            pledge_without_event=pledge_without_event,
            unlock_with_event=unlock_with_event,
            unlock_without_event=unlock_without_event,
            unlock_partial_with_event=unlock_partial_with_event,
            announcement_complete=announcement_complete,
            announcement_partial=announcement_partial,
            verified_risk_stocks=verified_risk_stocks,
            announcement_complete_with_risk=complete_with_risk,
            financial_failed=financial_failed,
            pledge_failed=pledge_failed,
            unlock_failed=unlock_failed,
            announcement_failed=announcement_failed,
            financial_fields=tuple(zip(_FINANCIAL_FIELDS, financial_counts, strict=True)),
            other_field_counts=tuple(
                (field, CompanyEventFieldCoverage(*counts)) for field, counts in sorted(other_totals.items())
            ),
            reduction_field_counts=tuple(
                (field, CompanyEventFieldCoverage(*counts)) for field, counts in sorted(reduction_totals.items())
            ),
        )

    def publication_identity(self, *, cancel_requested: Callable[[], bool] | None = None) -> str:
        """Observe the committed identity without verifying or loading the fact payload."""
        if cancel_requested is not None and cancel_requested():
            raise InterruptedError("company_observation_cancelled")
        if not self.path.exists():
            return ""
        try:
            with self._session(cancel_requested=cancel_requested) as connection:
                EnsureSQLiteSchema(connection, COMPANY_FACTS_SCHEMA, exact=True)
                identity = ReadCompanyPublicationIdentity(connection)
                if cancel_requested is not None and cancel_requested():
                    raise InterruptedError("company_observation_cancelled")
                if identity is None:
                    return ""
                if identity.extraction_hash != self._extraction_hash:
                    raise ValueError("company_publication_identity_mismatch")
                return identity.content_hash.hex()
        except sqlite3.Error as exc:
            if cancel_requested is not None and cancel_requested():
                raise InterruptedError("company_observation_cancelled") from exc
            raise RuntimeError("company_publication_unreadable") from exc

    def publication_version(self) -> str:
        if not self.path.exists():
            return ""
        try:
            with self._session() as connection:
                return self._publication_version(connection)
        except sqlite3.Error as exc:
            raise RuntimeError("company_snapshot_unreadable") from exc

    def visit(
        self,
        codes: Sequence[str],
        consume: Callable[[CompanyFacts], None],
        *,
        cancel_requested: Callable[[], bool] | None = None,
    ) -> None:
        def check_cancelled() -> None:
            if cancel_requested is not None and cancel_requested():
                raise InterruptedError("company_preload_cancelled")

        check_cancelled()
        if not self.path.exists():
            return
        captured: list[CompanyFacts] = []
        try:
            with self._session(cancel_requested=cancel_requested) as connection:
                with SQLiteTransaction(connection):
                    if not self._publication_version(connection, check=check_cancelled):
                        return
                    for offset in range(0, len(codes), 512):
                        check_cancelled()
                        batch = tuple(codes[offset : offset + 512])
                        captured.extend(ReadCompanyFactRows(connection, batch))
                    visible = ProjectCompanyEvidenceAdoptions(connection, captured, self._extraction_hash)
                    check_cancelled()
        except sqlite3.Error as exc:
            if cancel_requested is not None and cancel_requested():
                raise InterruptedError("company_preload_cancelled") from exc
            raise RuntimeError("company_snapshot_unreadable") from exc
        check_cancelled()
        self._consume_publication(codes, visible, consume, cancel_requested)

    @staticmethod
    def _consume_publication(
        codes: Sequence[str],
        captured: Sequence[CompanyFacts],
        consume: Callable[[CompanyFacts], None],
        cancel_requested: Callable[[], bool] | None,
    ) -> None:
        # Invoke consumers only after releasing the pinned SQLite snapshot.
        by_code = {row.code: row for row in captured}
        for code in codes:
            if cancel_requested is not None and cancel_requested():
                raise InterruptedError("company_preload_cancelled")
            if code not in by_code:
                continue
            consume(by_code[code])
