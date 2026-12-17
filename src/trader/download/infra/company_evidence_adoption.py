"""Bind newly recognized official financial and risk evidence to its first formal transaction."""

from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import datetime

from trader.download.domain.company_events import CompanyRiskType
from trader.download.domain.company_facts import CompanyFacts
from trader.download.domain.company_reduction_scope import IsCompanyJudicialReductionNotice
from trader.download.domain.company_regulatory_warning import IsCompanyRegulatorWarningNotice
from trader.download.infra.company_facts_protocol import EncodeCompanyTime, RequireCompanyTime
from trader.infra.serialization.canonical_codec import CanonicalDigest
from trader.infra.sqlite_connection import SQLiteConnection


COMPANY_RISK_ADOPTION = "formal_risk_adoption:"
COMPANY_FINANCIAL_ADOPTION = "formal_financial_adoption:"


@dataclass(frozen=True, slots=True)
class CompanyEvidenceAdoption:
    code: str
    source_key: str
    record: str
    body: bytes
    signature: bytes
    policy: str = COMPANY_RISK_ADOPTION
    source: str = "cninfo"


@dataclass(frozen=True, slots=True)
class CompanyEvidenceAdoptionWitness:
    material: CompanyEvidenceAdoption
    scope: str
    generation: bytes
    content_hash: bytes
    extraction_hash: bytes
    published_at: datetime

    def __post_init__(self) -> None:
        item = self.material
        if (len(self.scope) != 64 or any(c not in "0123456789abcdef" for c in self.scope)
            or any(not isinstance(value, bytes) or len(value) != 32 for value in
                   (item.body, item.signature, self.generation, self.content_hash, self.extraction_hash))
            or self.published_at.utcoffset() is None):
            raise ValueError("company_risk_adoption_witness_invalid")


def CompanyEvidenceAdoptionWitnessDigest(witnesses: Sequence[CompanyEvidenceAdoptionWitness]) -> str:
    return CanonicalDigest(tuple((w.material.code, w.material.source_key, w.material.record,
        w.material.body.hex(), w.material.signature.hex(), w.scope, w.generation.hex(), w.content_hash.hex(),
        w.extraction_hash.hex(), w.published_at, *((w.material.source, w.material.policy)
        if w.material.policy == COMPANY_FINANCIAL_ADOPTION else ())) for w in witnesses))


def ReadCompanyEvidenceAdoptionWitnesses(connection: SQLiteConnection) -> tuple[CompanyEvidenceAdoptionWitness, ...]:
    rows = connection.run("""SELECT r.code,r.source_key,r.record_hash,r.body_hash,r.extraction_hash,
        m.scope,m.generation,m.content_hash,m.extraction_hash,m.published_at,r.source,r.outcome,r.published_at,r.policy_id
        FROM company_input_receipt r LEFT JOIN company_normalization_commit m ON m.scope=substr(r.policy_id,instr(r.policy_id,':')+1)
        WHERE r.policy_id GLOB ? OR r.policy_id GLOB ? ORDER BY r.source,r.source_key,r.code,r.record_hash,r.extraction_hash""",
        (COMPANY_RISK_ADOPTION + "*", COMPANY_FINANCIAL_ADOPTION + "*"))
    result = []
    for r in rows:
        policy = r[13].partition(":")[0] + ":"
        if (r[5] is None or r[9] != r[12] or r[11] != "field_attempted"
            or policy == COMPANY_RISK_ADOPTION and r[10] != "cninfo"
            or policy == COMPANY_FINANCIAL_ADOPTION and r[10] not in ("cninfo", "sse", "szse", "bse")):
            raise ValueError("company_risk_adoption_confirmation_mismatch")
        material = CompanyEvidenceAdoption(r[0], r[1], r[2], r[3], r[4], policy, r[10])
        result.append(CompanyEvidenceAdoptionWitness(material, r[5], r[6], r[7], r[8], RequireCompanyTime(r[9])))
    return tuple(result)


def RestoreCompanyEvidenceAdoptionWitnesses(connection: SQLiteConnection, witnesses: Sequence[CompanyEvidenceAdoptionWitness]) -> None:
    markers = set()
    for w in witnesses:
        item = w.material
        stamp = EncodeCompanyTime(w.published_at)
        markers.add((w.scope, w.generation, w.content_hash, w.extraction_hash, stamp))
        connection.run("INSERT INTO company_input_receipt VALUES(?,?,?,?,?,?,?,?,?)",
            (item.source, item.source_key, item.code, item.record, item.signature, item.body, stamp,
             "field_attempted", item.policy + w.scope))
    connection.run_many("INSERT INTO company_normalization_commit VALUES(?,?,?,?,?)", sorted(markers))


def _risk_adoption_inputs(connection: SQLiteConnection, fact: CompanyFacts, extraction_hash: bytes) -> tuple[CompanyEvidenceAdoption, ...]:
    inputs = []
    for event in fact.risk_events:
        if event.risk_type not in (CompanyRiskType.REGULATORY_WARNING, CompanyRiskType.MAJOR_SHAREHOLDER_REDUCTION):
            continue
        for key in event.evidence_ids:
            row = connection.run("""SELECT d.title,d.record_hash,d.body_checked,r.body_hash FROM company_document_link d
                LEFT JOIN company_input_receipt r ON r.code=d.code AND r.source=d.source AND r.source_key=d.evidence_id
                AND r.record_hash=d.record_hash AND r.extraction_hash=? AND r.outcome='valid'
                WHERE d.code=? AND d.source='cninfo' AND d.evidence_id=?""", (extraction_hash, fact.code, key)).fetchone()
            if row is None or not (IsCompanyRegulatorWarningNotice(row[0]) if event.risk_type is CompanyRiskType.REGULATORY_WARNING
                                   else IsCompanyJudicialReductionNotice(row[0])):
                continue
            if not row[2] or not isinstance(row[3], bytes) or len(row[3]) != 32:
                raise ValueError("company_risk_adoption_material_missing")
            signature = bytes.fromhex(CanonicalDigest((COMPANY_RISK_ADOPTION, event, fact.code, key, row[1], row[3].hex())))
            inputs.append(CompanyEvidenceAdoption(fact.code, key, row[1], row[3], signature))
    return tuple(inputs)


def CompanyEvidenceAdoptionInputs(connection: SQLiteConnection, facts: Sequence[CompanyFacts], extraction_hash: bytes) -> tuple[CompanyEvidenceAdoption, ...]:
    inputs = [item for fact in facts for item in _risk_adoption_inputs(connection, fact, extraction_hash)]
    periods = {(fact.code, str(report.report_date)) for fact in facts
               for report in (fact.financial, fact.latest_financial) if report is not None}
    snapshots = {(fact.code, "pledge_snapshot", str(fact.pledge.day)) for fact in facts if fact.pledge is not None}
    snapshots.update((fact.code, "unlock_window", str(fact.unlock_coverage_end)) for fact in facts if fact.unlock_coverage_end is not None)
    if not periods and not snapshots:
        return tuple(inputs)
    rows = connection.run("""SELECT code,source,source_key,record_hash,body_hash,policy_id FROM company_input_receipt
        WHERE source IN ('cninfo','sse','szse','bse') AND outcome='field_attempted'
        AND (policy_id GLOB 'financial_issuer_original:*' OR policy_id GLOB 'pledge_snapshot:*'
             OR policy_id GLOB 'unlock_window:*')""")
    for code, source, key, record, body, policy in rows:
        parts = policy.split(":")
        if len(parts) == 6 and parts[0] == "financial_issuer_original" and (code, parts[1]) in periods:
            inputs.append(CompanyFinancialEvidenceAdoption(code, source, key, record, body, policy))
        elif len(parts) == 3 and source == "cninfo" and (code, parts[0], parts[1]) in snapshots:
            signature = bytes.fromhex(CanonicalDigest((COMPANY_RISK_ADOPTION, policy, code, key, record, body.hex())))
            inputs.append(CompanyEvidenceAdoption(code, key, record, body, signature))
    return tuple(inputs)


def CompanyFinancialEvidenceAdoption(code: str, source: str, key: str, record: str, body: bytes, policy: str) -> CompanyEvidenceAdoption:
    signature = bytes.fromhex(CanonicalDigest((COMPANY_FINANCIAL_ADOPTION, policy, code, source, key, record, body.hex())))
    return CompanyEvidenceAdoption(code, key, record, body, signature, COMPANY_FINANCIAL_ADOPTION, source)


def ReadCompanyEvidenceAdoptionTime(connection: SQLiteConnection, item: CompanyEvidenceAdoption) -> datetime | None:
    row = connection.run("""SELECT r.body_hash,r.outcome,r.policy_id,r.published_at,m.published_at
        FROM company_input_receipt r LEFT JOIN company_normalization_commit m
        ON m.scope=substr(r.policy_id,?) WHERE r.source=? AND r.source_key=? AND r.code=?
        AND r.record_hash=? AND r.extraction_hash=?""",
        (len(item.policy) + 1, item.source, item.source_key, item.code, item.record, item.signature)).fetchone()
    if row is None:
        return None
    if row[0] != item.body or row[1] != "field_attempted" or not row[2].startswith(item.policy) or row[3] != row[4]:
        raise ValueError("company_risk_adoption_confirmation_mismatch")
    return RequireCompanyTime(row[3])


def ProjectCompanyEvidenceAdoptions(connection: SQLiteConnection, facts: Sequence[CompanyFacts], extraction_hash: bytes) -> tuple[CompanyFacts, ...]:
    available = {fact.code: fact.published_at for fact in facts}
    for item in CompanyEvidenceAdoptionInputs(connection, facts, extraction_hash):
        stamp = ReadCompanyEvidenceAdoptionTime(connection, item)
        if stamp is None:
            raise ValueError("company_financial_adoption_confirmation_missing" if item.policy == COMPANY_FINANCIAL_ADOPTION
                             else "company_risk_adoption_confirmation_missing")
        available[item.code] = max(available[item.code], stamp)
    return tuple(fact if available[fact.code] == fact.published_at else replace(fact, published_at=available[fact.code])
                 for fact in facts)
