"""Durable work indexes for bounded company batches; facts and checkpoints keep their owners."""

from __future__ import annotations

import hashlib
from collections.abc import Sequence
from pathlib import Path

from trader.download.domain.company_event_extraction import (
    CompanyDocumentNeedsReview,
    CompanyDocumentOutsideSubjectScope,
)
from trader.download.domain.company_evidence import (
    Disclosure,
    DisclosurePartition,
    EvidenceMarket,
    Market,
)
from trader.download.domain.company_pledge import IsCompanyPledgeRevision, IsCompanyPledgeSummaryNotice
from trader.download.domain.company_unlock_notice import (
    IsCompanyUnlockListingNotice,
    IsCompanyUnlockListingRevision,
    IsCompanyUnlockScheduleNotice,
)
from trader.download.infra.company_financial_publication import IsCompanyFinancialDirectoryEvidence
from trader.infra.sqlite_connection import SQLiteConnection


def _work_policy() -> str:
    domain = Path(__file__).resolve().parents[1] / "domain"
    return hashlib.sha256(Path(__file__).read_bytes() + (domain / "company_event_extraction.py").read_bytes()
        + (domain / "company_unlock_notice.py").read_bytes() + (domain / "company_pledge.py").read_bytes()).hexdigest()


def _requires_document(title: str) -> bool:
    return (CompanyDocumentNeedsReview(title) or IsCompanyUnlockListingNotice(title) or IsCompanyUnlockListingRevision(title)
            or IsCompanyPledgeSummaryNotice(title) or IsCompanyPledgeRevision(title) or IsCompanyUnlockScheduleNotice(title))


def _retire_requirement(kind: str, title: str) -> bool:
    return kind != "announcement" or not _requires_document(title) and not IsCompanyFinancialDirectoryEvidence(title)


def PrepareCompanyPipelineQueries(connection: SQLiteConnection) -> None:
    connection.run(
        "INSERT OR IGNORE INTO disclosure_query_contracts SELECT market,start_date,end_date,'',30,'all_announcements' FROM partitions"
    )
    connection.run(
        "INSERT OR IGNORE INTO disclosure_query_contracts SELECT market,start_date,end_date,scope,30,'all_announcements' FROM disclosure_queries"
    )
    work_policy = _work_policy()
    saved = connection.run("SELECT work_policy_id FROM company_work_policy WHERE singleton=1").fetchone()
    if saved is not None and saved[0] == work_policy:
        return
    # Preserve already requested financial material across a policy refresh.
    # Merely observing a report in the directory does not request its body.
    last_id = 0
    while required := connection.run("""SELECT d.id,d.kind,d.title FROM company_document_requirements r
        JOIN disclosures d ON d.id=r.disclosure_id WHERE r.disclosure_id>? ORDER BY r.disclosure_id LIMIT 512""",
        (last_id,)).fetchall():
        last_id = required[-1][0]
        connection.run_many(
            "DELETE FROM company_document_requirements WHERE disclosure_id=?",
            ((row[0],) for row in required if _retire_requirement(row[1], row[2])),
        )
    connection.run("DELETE FROM company_document_exclusions")
    rows = connection.run("SELECT id,title FROM disclosures WHERE kind='announcement'")
    while batch := rows.fetchmany(512):
        connection.run_many(
            "INSERT OR IGNORE INTO company_document_requirements VALUES(?)",
            ((row[0],) for row in batch if _requires_document(row[1])),
        )
        connection.run_many(
            "INSERT INTO company_document_exclusions VALUES(?,'subject_outside_scope')",
            ((row[0],) for row in batch if CompanyDocumentOutsideSubjectScope(row[1])),
        )
    connection.run("INSERT OR IGNORE INTO company_dirty_codes SELECT code FROM company_population")
    connection.run("INSERT OR REPLACE INTO company_work_policy VALUES(1,?)", (work_policy,))


def CheckDisclosureQueryContract(connection: SQLiteConnection, partition: DisclosurePartition) -> None:
    key = (partition.market, str(partition.start), str(partition.end), partition.query.key if partition.query else "")
    if partition.page_size != 30 or partition.filter_identity != "all_announcements":
        raise ValueError("company_query_contract_unverified")
    row = connection.run(
        "SELECT page_size,filter_identity FROM disclosure_query_contracts WHERE market=? AND start_date=? AND end_date=? AND scope=?",
        key,
    ).fetchone()
    if row is not None and tuple(row) != (partition.page_size, partition.filter_identity):
        raise ValueError("company_query_contract_mismatch")
    connection.run(
        "INSERT OR IGNORE INTO disclosure_query_contracts VALUES(?,?,?,?,?,?)",
        (*key, partition.page_size, partition.filter_identity),
    )


def MarkCompanyDirty(connection: SQLiteConnection, codes: Sequence[str]) -> None:
    connection.run_many("INSERT OR IGNORE INTO company_dirty_codes VALUES(?)", ((code,) for code in codes))


def ReleaseCompletedCompanyQueryRows(connection: SQLiteConnection) -> None:
    """Completed parent coverage owns the proof; only pending ranges need page members."""
    for table in ("partition_rows", "disclosure_query_rows"):
        connection.run(
            f"DELETE FROM {table} WHERE EXISTS(SELECT 1 FROM partitions p "
            f"WHERE p.market={table}.market AND p.start_date={table}.start_date AND p.end_date={table}.end_date AND p.is_complete=1)"
        )


def ReleaseUnusedCompanyDisclosures(connection: SQLiteConnection, referenced: tuple[tuple[str, str], ...]) -> None:
    """Release irrelevant directory rows, preserving formal evidence and pending page proofs."""
    connection.run(
        "CREATE TEMP TABLE retained_evidence(source TEXT,source_key TEXT,PRIMARY KEY(source,source_key)) WITHOUT ROWID"
    )
    connection.run_many("INSERT INTO retained_evidence VALUES(?,?)", referenced)
    connection.run(
        "DELETE FROM disclosures WHERE kind='announcement' AND body_retained=0 AND NOT EXISTS("
        "SELECT 1 FROM company_document_requirements r WHERE r.disclosure_id=disclosures.id) "
        "AND NOT EXISTS(SELECT 1 FROM company_document_exclusions e WHERE e.disclosure_id=disclosures.id) "
        "AND NOT EXISTS(SELECT 1 FROM retained_evidence r WHERE r.source=disclosures.source AND r.source_key=disclosures.source_key) "
        "AND NOT EXISTS(SELECT 1 FROM partition_rows p WHERE p.source_key=disclosures.source_key) "
        "AND NOT EXISTS(SELECT 1 FROM disclosure_query_rows q WHERE q.source_key=disclosures.source_key)"
    )


def MarkCompanyMarketDirty(connection: SQLiteConnection, market: Market) -> None:
    MarkCompanyDirty(
        connection,
        tuple(
            str(row[0])
            for row in connection.run("SELECT code FROM company_population")
            if EvidenceMarket(row[0]) == market
        ),
    )


def IndexCompanyDocument(connection: SQLiteConnection, rows: Sequence[Disclosure]) -> None:
    connection.run_many(
        "INSERT OR IGNORE INTO company_document_exclusions SELECT id,'subject_outside_scope' "
        "FROM disclosures WHERE source=? AND source_key=?",
        ((item.source, item.identity) for item in rows
         if item.kind == 'announcement' and CompanyDocumentOutsideSubjectScope(item.title)),
    )
    connection.run_many(
        "DELETE FROM company_document_exclusions WHERE disclosure_id IN "
        "(SELECT id FROM disclosures WHERE source=? AND source_key=?)",
        ((item.source, item.identity) for item in rows
         if item.kind != 'announcement' or not CompanyDocumentOutsideSubjectScope(item.title)),
    )
    connection.run_many(
        "INSERT OR IGNORE INTO company_document_requirements SELECT id FROM disclosures WHERE source=? AND source_key=?",
        (
            (item.source, item.identity)
            for item in rows
            if item.kind == "announcement" and _requires_document(item.title)
        ),
    )
    connection.run_many(
        "DELETE FROM company_document_requirements WHERE disclosure_id IN (SELECT id FROM disclosures WHERE source=? AND source_key=?)",
        ((item.source, item.identity) for item in rows if _retire_requirement(item.kind, item.title)),
    )


def ReplaceCompanyMaterialPopulation(connection: SQLiteConnection, codes: tuple[str, ...]) -> None:
    if tuple(row[0] for row in connection.run("SELECT code FROM company_population ORDER BY code")) == codes:
        return
    connection.run("DELETE FROM company_population")
    connection.run_many("INSERT OR IGNORE INTO company_population VALUES(?)", ((code,) for code in codes))
    MarkCompanyDirty(connection, codes)


__all__ = [
    "PrepareCompanyPipelineQueries",
    "CheckDisclosureQueryContract",
    "MarkCompanyDirty",
    "ReleaseCompletedCompanyQueryRows",
    "ReleaseUnusedCompanyDisclosures",
    "MarkCompanyMarketDirty",
    "IndexCompanyDocument",
    "ReplaceCompanyMaterialPopulation",
]
