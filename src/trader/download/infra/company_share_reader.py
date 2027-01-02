"""Decode the five verified Company streams into a single immutable service input."""

from __future__ import annotations

import json
from collections import defaultdict
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from io import BytesIO
from itertools import chain
from types import MappingProxyType
from typing import cast

from trader.download.domain.company_descriptions import (
    CompanyPositiveDescription,
    CompanyReviewDescription,
    CompanyRiskDescription,
)
from trader.download.domain.company_document_links import (
    CompanyDocumentLinkSnapshot,
    CompanyPublishedEvidenceLink,
    CompanyRiskReceipt,
)
from trader.download.domain.company_events import (
    CompanyDataState,
    CompanyEventPolicy,
    CompanyEventStatus,
    CompanyEvidenceLink,
    CompanyLevelMilestone,
    CompanyMeasurements,
    CompanyPositiveEvent,
    CompanyPositiveStatus,
    CompanyPositiveType,
    CompanyReviewReason,
    CompanyRiskEvent,
    CompanyRiskType,
    CompanySeverityBasis,
    CompanySubject,
    ContractMeasurements,
    IncreaseMeasurements,
    ReductionPlan,
    RepurchaseMeasurements,
    RepurchasePurpose,
)
from trader.download.domain.company_evidence import CompanyFinancial, CompanyRatio
from trader.download.domain.company_exclusions import CompanyExclusion, CompanyExclusionReason, CompanyExclusionSource
from trader.download.domain.company_facts import CompanyFacts
from trader.download.domain.company_review_hints import CompanyReviewHint
from trader.download.domain.company_source_records import (
    CompanyFinancialMissingField,
    CompanyFinancialScoringObservation,
    CompanyFinancialSourceObservation,
    CompanyFinancialSourceValues,
    CompanyResearchFinancial,
)
from trader.download.infra.company_facts_protocol import (
    POSITIVE_TYPES,
    RISK_TYPES,
    CompanyExtractionHash,
    CompanyNumber,
)
from trader.download.infra.company_projection_validation import ValidateCompanyProjectionRow
from trader.infra.serialization.canonical import CanonicalJsonBytes, ContentHash
from trader.infra.serialization.shared_manifest import COMPANY_FILES, ShareSizeLimit

_Row = Mapping[str, object]


def _check(cancel_requested: Callable[[], bool] | None) -> None:
    if cancel_requested is not None and cancel_requested():
        raise InterruptedError("company_share_cancelled")


@dataclass(frozen=True, slots=True)
class CompanyShareReader:
    """The service consumes only this captured publication, with no on-demand database reads."""

    published_at: datetime
    exclusions: tuple[CompanyExclusion, ...]
    _facts: Mapping[str, CompanyFacts]
    _scoring: Mapping[str, CompanyFinancialScoringObservation]
    _supplements: Mapping[str, CompanyResearchFinancial]
    _documents: CompanyDocumentLinkSnapshot
    review_cutoff: datetime
    _hints: Mapping[str, tuple[CompanyReviewHint, ...]]

    def read_review_hints(self, codes: tuple[str, ...], *, as_of: datetime) -> tuple[CompanyReviewHint, ...]:
        if as_of.utcoffset() is None:
            raise ValueError("company_review_time_invalid")
        if self.review_cutoff > as_of:
            return ()
        day = as_of.astimezone(self.review_cutoff.tzinfo).date()
        limits = {"forecast": 120, "notice": 7, "pledge": 30, "financial": 550}
        return tuple(
            hint for code in sorted(set(codes)) for hint in self._hints.get(code, ())
            if (day < hint.day <= day + timedelta(days=180) if hint.category == "unlock"
                else 0 <= (day - hint.day).days <= limits[hint.category])
        )

    def publication_version(self) -> str:
        return self._documents.publication_hash

    def publication_identity(self, *, cancel_requested: Callable[[], bool] | None = None) -> str:
        _check(cancel_requested)
        return self.publication_version()

    def visit(
        self, codes: Sequence[str], consume: Callable[[CompanyFacts], None],
        *, cancel_requested: Callable[[], bool] | None = None,
    ) -> None:
        _check(cancel_requested)
        for code in codes:
            _check(cancel_requested)
            item = self._facts.get(code)
            if item is not None:
                consume(item)

    def read_document_links(
        self, codes: Sequence[str], *, cancel_requested: Callable[[], bool] | None = None,
    ) -> CompanyDocumentLinkSnapshot:
        _check(cancel_requested)
        requested = frozenset(codes)
        links = tuple(link for link in self._documents.links if link.code in requested)
        receipts = tuple(item for item in self._documents.risk_receipts if item.code in requested)
        _check(cancel_requested)
        return CompanyDocumentLinkSnapshot(self.publication_version(), links, receipts)

    def read_financial_scoring_observations(
        self, codes: Sequence[str], *, as_of: datetime, cancel_requested: Callable[[], bool] | None = None,
    ) -> tuple[CompanyFinancialScoringObservation, ...]:
        _check(cancel_requested)
        if as_of.utcoffset() is None:
            raise ValueError("company_financial_scoring_cutoff_invalid")
        result = tuple(
            self._scoring[code] for code in sorted(set(codes))
            if code in self._scoring and self._scoring[code].available_at <= as_of
        )
        _check(cancel_requested)
        return result

    def read_research_financials(
        self, codes: tuple[str, ...], *, as_of: datetime,
    ) -> tuple[CompanyResearchFinancial, ...]:
        """Keep the supplier series intact and join issuer receipts only for independent research."""
        if as_of.utcoffset() is None:
            raise ValueError("company_financial_research_cutoff_invalid")
        if self.published_at > as_of:
            return ()
        result: list[CompanyResearchFinancial] = []
        for scoring in self.read_financial_scoring_observations(codes, as_of=as_of):
            source = scoring.observation
            report = source.financial
            facts = self._facts[report.code]
            if any(item.scope == "financial" and item.reason_code == "revision_pending" for item in facts.review_reasons):
                continue
            if facts.latest_financial is not None and facts.latest_financial.report_date > report.report_date:
                continue
            supplement = self._supplements.get(report.code)
            if supplement is not None and supplement.available_at <= as_of:
                result.append(supplement)
            else:
                result.append(CompanyResearchFinancial(report, scoring.available_at, source.record_hash))
        return tuple(result)


def _research_supplement(
    row: _Row, scoring: CompanyFinancialScoringObservation, latest: CompanyFinancial,
) -> CompanyResearchFinancial | None:
    source = scoring.observation
    supplier = source.financial
    if (not source.missing_fields or supplier.report_date != latest.report_date
        or supplier.published_at != latest.published_at or latest.published_at > source.observed_at):
        return None
    report = next(item for item in cast(list[_Row], row["reports"]) if "latest_financial" in cast(list[str], item["uses"]))
    references = cast(list[_Row], report["formal_references"])
    if (not references or any(ref["supplier_sha256"] != source.record_hash for ref in references)
            or len({ref["original_sha256"] for ref in references}) != 1):
        return None
    proof = max(references, key=lambda ref: _stamp(ref, "adopted_at"))
    if any(_stamp(ref, "adopted_at") < latest.published_at for ref in references):
        return None
    adopted = _stamp(proof, "adopted_at")
    fields = [field for ref in references for field in cast(list[str], ref["fields"])]
    verified = set(fields)
    if len(verified) != len(fields):
        return None
    values: list[float | None] = []
    supplemented = []
    for (field, observed), (_, formal) in zip(
        CompanyFinancialSourceValues(supplier), CompanyFinancialSourceValues(latest), strict=True,
    ):
        if observed is not None and formal is not None and observed != formal:
            return None
        if observed is None and formal is not None and field in verified:
            supplemented.append(field)
            values.append(formal)
        else:
            values.append(observed)
    if not supplemented:
        return None
    combined = CompanyFinancial(supplier.code, supplier.report_date, supplier.published_at, *values)
    return CompanyResearchFinancial(
        combined, max(scoring.available_at, adopted), source.record_hash, tuple(supplemented),
        adopted, str(proof["original_sha256"]), str(proof["revision_sha256"]),
    )


def _rows(
    files: Mapping[str, bytes], name: str, cutoff: datetime, cancel_requested: Callable[[], bool] | None,
    review_cutoff: datetime | None = None,
) -> Iterator[_Row]:
    raw = files[name]
    if not isinstance(raw, bytes) or len(raw) > ShareSizeLimit("company/" + name):
        raise ValueError("company_share_size_invalid")
    previous: tuple[str, ...] = ()
    for line in BytesIO(raw):
        _check(cancel_requested)
        try:
            row = json.loads(line)
            if not isinstance(row, dict) or CanonicalJsonBytes(row, ascii_only=False) + b"\n" != line:
                raise ValueError("company_share_row_invalid")
            key = ValidateCompanyProjectionRow(name, row, cutoff=cutoff, review_cutoff=review_cutoff)
        except (OverflowError, RecursionError) as exc:
            raise ValueError("company_share_row_invalid") from exc
        if key <= previous:
            raise ValueError("company_projection_duplicate_or_unordered")
        previous = key
        if name == "coverage.jsonl" and row["publication"] is not None:
            cutoff = _stamp(row["publication"], "published_at")
        yield row


def _stamp(row: _Row, key: str) -> datetime:
    value = row[key]
    if not isinstance(value, str):
        raise ValueError("company_share_time_required")
    return datetime.fromisoformat(value)


def _optional_stamp(row: _Row, key: str) -> datetime | None:
    return None if row[key] is None else _stamp(row, key)


def _day(row: _Row, key: str) -> date | None:
    return None if row[key] is None else date.fromisoformat(str(row[key]))


def _risk(row: _Row) -> CompanyRiskEvent:
    kind = CompanyRiskType(row["type"])
    level = cast(int, row["level"])
    plan = cast(_Row | None, row["reduction"])
    severity = (CompanySeverityBasis.WARNING, CompanySeverityBasis.ORDINARY,
                CompanySeverityBasis.SERIOUS, CompanySeverityBasis.HARD)[level - 1]
    return CompanyRiskEvent(
        str(row["event_id"]), kind, level, CompanySubject(row["subject"]), severity, cast(str | None, row["case_id"]),
        _stamp(row, "first_disclosed_at"), _stamp(row, "last_disclosed_at"), _stamp(row, "effective_at"),
        CompanyEventStatus(row["status"]), _optional_stamp(row, "resolved_at"), _optional_stamp(row, "expires_at"),
        CompanyRiskDescription(kind), tuple(cast(list[str], row["evidence_ids"])),
        None if plan is None else ReductionPlan(
            _day(plan, "start_date"), _day(plan, "end_date"), CompanyNumber(plan["planned_pct"]),
            _optional_stamp(plan, "completed_at"),
        ),
    )


def _positive(row: _Row) -> CompanyPositiveEvent:
    kind = CompanyPositiveType(row["type"])
    metrics = cast(_Row, row["measurements"])
    measures: CompanyMeasurements
    if kind is CompanyPositiveType.OPERATING_CONTRACT:
        measures = ContractMeasurements(
            CompanyNumber(metrics["amount_cny"]), CompanyNumber(metrics["annual_revenue_cny"]),
            _day(metrics, "revenue_report_date"), _optional_stamp(metrics, "revenue_disclosed_at"),
            CompanyNumber(metrics["amount_to_revenue_pct"]), cast(bool, metrics["binding_confirmed"]),
            str(metrics["amount_basis"]),
        )
    elif kind is CompanyPositiveType.SHARE_REPURCHASE:
        measures = RepurchaseMeasurements(CompanyNumber(metrics["actual_pct"]), RepurchasePurpose(metrics["purpose"]))
    else:
        measures = IncreaseMeasurements(CompanyNumber(metrics["actual_pct"]))
    steps = tuple(CompanyLevelMilestone(
        cast(int, item["level"]), _stamp(item, "qualified_at"), cast(float, item["measured_pct"]), str(item["evidence_id"]),
    ) for item in cast(list[_Row], row["milestones"]))
    return CompanyPositiveEvent(
        str(row["event_id"]), kind, CompanySubject(row["subject"]), CompanyPositiveStatus(row["status"]),
        _stamp(row, "first_disclosed_at"), _stamp(row, "last_disclosed_at"), _optional_stamp(row, "cancelled_at"),
        cast(int, row["level"]), CompanyPositiveDescription(kind), tuple(cast(list[str], row["evidence_ids"])),
        measures, steps, cast(str | None, row["not_eligible_reason"]),
    )


def _reports(
    code: str, row: _Row, scoring: dict[str, CompanyFinancialScoringObservation],
) -> tuple[CompanyFinancial | None, CompanyFinancial | None]:
    formal = latest = None
    for report in cast(list[_Row], row["reports"]):
        values = cast(_Row, report["values"])
        item = CompanyFinancial(
            code, date.fromisoformat(str(report["report_date"])), _stamp(report, "disclosed_at"),
            CompanyNumber(values["basic_eps"]), CompanyNumber(values["book_value_per_share"]),
            CompanyNumber(values["revenue_growth_pct"]), CompanyNumber(values["net_profit_growth_pct"]),
            CompanyNumber(values["core_profit_growth_pct"]), CompanyNumber(values["roe_pct"]),
            CompanyNumber(values["parent_net_profit"]), CompanyNumber(values["core_net_profit"]),
        )
        uses = cast(list[str], report["uses"])
        if "financial" in uses:
            formal = item
        if "latest_financial" in uses:
            latest = item
        if "d25" in uses:
            source = cast(_Row, report["scoring_observation"])
            missing = tuple(CompanyFinancialMissingField(field)
                            for field, value in CompanyFinancialSourceValues(item) if value is None)
            observation = CompanyFinancialSourceObservation(
                item, str(source["security_identity"]), _stamp(source, "notice_at"),
                _optional_stamp(source, "updated_at"), _stamp(source, "observed_at"), str(source["currency"]),
                str(source["record_sha256"]), missing,
            )
            scoring[code] = CompanyFinancialScoringObservation(observation, _stamp(source, "available_at"))
    return formal, latest


def _ratio(row: _Row) -> CompanyRatio:
    return CompanyRatio(str(row["code"]), date.fromisoformat(str(row["day"])), cast(float, row["ratio_pct"]))


def _links(code: str, coverage: _Row) -> tuple[CompanyPublishedEvidenceLink, ...]:
    return tuple(CompanyPublishedEvidenceLink(
        code, str(row["source"]), str(row["record_sha256"]),
        CompanyEvidenceLink(
            str(row["evidence_id"]), str(row["title"]), str(row["url"]), _stamp(row, "published_at"),
            cast(bool, row["body_checked"]),
        ),
    ) for row in cast(list[_Row], coverage["links"]))


def _issuer(
    code: str, coverage: _Row, finance: _Row, pledge: _Row, unlocks: Sequence[CompanyRatio],
    risks: Sequence[CompanyRiskEvent], positives: Sequence[CompanyPositiveEvent],
    scoring: dict[str, CompanyFinancialScoringObservation],
) -> CompanyFacts:
    announcement = cast(_Row, coverage["announcement"])
    unlock = cast(_Row, coverage["unlock"])
    reviews = tuple(CompanyReviewReason(
        str(item["scope"]), str(item["reason"]), cast(str | None, item["evidence_id"]),
        _stamp(item, "detected_at"), CompanyReviewDescription(str(item["reason"])),
    ) for item in cast(list[_Row], coverage["reviews"]))
    for scope, row in (("risk", announcement), ("unlock", unlock), ("pledge", pledge), ("financial", finance)):
        if row["reasons"] != sorted({item.reason_code for item in reviews if item.scope == scope}):
            raise ValueError("company_share_reasons_mismatch")
    published = _stamp(coverage, "published_at")
    formal, latest = _reports(code, finance, scoring)
    if formal is not None and _stamp(finance, "formal_published_at") != published:
        raise ValueError("company_share_financial_time_mismatch")
    return CompanyFacts(
        code, formal, CompanyDataState(finance["state"]), None if pledge["day"] is None else _ratio(pledge),
        CompanyDataState(pledge["state"]), tuple(unlocks), _optional_stamp(unlock, "checked_at"), _day(unlock, "end"),
        CompanyDataState(unlock["state"]), tuple(sorted(risks, key=lambda x: (RISK_TYPES[x.risk_type], x.event_id))),
        tuple(sorted(positives, key=lambda x: (POSITIVE_TYPES[x.event_type], x.event_id))),
        reviews, cast(int, coverage["pending_document_count"]), _day(announcement, "start"), _day(announcement, "end"),
        CompanyDataState(announcement["state"]), _stamp(announcement, "checked_at"), published, latest_financial=latest,
    )


def _hint(code: str, category: str, row: _Row, text: str) -> CompanyReviewHint:
    return CompanyReviewHint(
        code, category, date.fromisoformat(str(row["day"])), _stamp(row, "observed_at"),
        text, "company:" + ContentHash((code, category, row)),
    )


def _financial_hint(code: str, row: _Row) -> CompanyReviewHint | None:
    notes: list[str] = []
    fields = cast(_Row, row["field_status"])
    values = cast(Mapping[str, float | None], row["values"])
    if row["status"] in {"existing_conflict", "revision_pending"}:
        return _hint(code, "financial", row, "同报告期存在冲突或修订待核，不采用数值")
    if row["status"] != "supplier_observation":
        notes.append("记录有更新或冲突，待核修订")
    if fields["roe_pct"] == "risk_only":
        notes.append("ROE仅作风险参考")
    for key, label in (("parent_net_profit", "归母亏损"), ("core_net_profit", "扣非亏损")):
        value = values[key]
        if value is not None and value < 0:
            notes.append(label)
    for key, label, limit in (("revenue_growth_pct", "营收", -10), ("net_profit_growth_pct", "归母", -20),
                              ("core_profit_growth_pct", "扣非", -20)):
        value = values[key]
        if value is not None and value <= limit and fields[key] != "calculated_from_reports":
            notes.append(f"{label}同比{value:.2f}%")
    if any(value is None for value in values.values()):
        notes.append("部分指标无可核实数值")
    return _hint(code, "financial", row, "，".join(notes)) if notes else None


def ReadCompanyShare(
    files: Mapping[str, bytes], *, cutoff: datetime, event_policy: CompanyEventPolicy,
    include_positives: bool, cancel_requested: Callable[[], bool] | None = None,
) -> CompanyShareReader:
    """Validate the complete Company group before exposing a single issuer or independent receipt."""
    _check(cancel_requested)
    if set(files) != set(COMPANY_FILES) or cutoff.utcoffset() != timedelta(hours=8):
        raise ValueError("company_share_incomplete")
    coverage = _rows(files, "coverage.jsonl", cutoff, cancel_requested)
    first = next(coverage, None)
    if first is None or first["publication"] is None:
        raise ValueError("company_share_publication_required")
    publication = cast(_Row, first["publication"])
    if (publication["extraction_sha256"] != CompanyExtractionHash(event_policy).hex()
            or publication["include_positives"] is not include_positives):
        raise ValueError("company_share_policy_mismatch")
    published = _stamp(publication, "published_at")
    review_cutoff = _stamp(publication, "review_cutoff")
    hints: dict[str, list[CompanyReviewHint]] = defaultdict(list)
    identity = str(publication["sha256"])
    exclusions: list[CompanyExclusion] = []
    risks: dict[str, list[CompanyRiskEvent]] = defaultdict(list)
    positives: dict[str, list[CompanyPositiveEvent]] = defaultdict(list)
    receipts: list[CompanyRiskReceipt] = []
    for event in _rows(files, "risks.jsonl", published, cancel_requested, review_cutoff):
        code = str(event["code"])
        if event["kind"] == "notice":
            title = str(event["title"])
            kind = "forecast" if "业绩预告" in title or "业绩快报" in title else "notice"
            hints[code].append(_hint(code, kind, event, title[:80]))
        elif event["kind"] == "exclusion":
            exclusions.append(CompanyExclusion(
                code, CompanyExclusionReason[str(event["reason"]).upper()], _stamp(event, "effective_at"),
                CompanyExclusionSource[str(event["source"]).upper()], str(event["source_key"]),
                bytes.fromhex(str(event["evidence_sha256"])),
            ))
        elif event["kind"] == "risk":
            risk = _risk(event)
            risks[code].append(risk)
            if event["confirmed_at"] is not None:
                receipts.append(CompanyRiskReceipt(code, risk.event_id, _stamp(event, "confirmed_at")))
        elif include_positives:
            positives[code].append(_positive(event))
        else:
            raise ValueError("company_share_unexpected_positive")
    unlocks: dict[str, list[CompanyRatio]] = defaultdict(list)
    for row in _rows(files, "unlock.jsonl", published, cancel_requested, review_cutoff):
        code = str(row["code"])
        if row["ratio_pct"] is not None:
            unlocks[code].append(_ratio(row))
        planned = cast(_Row | None, row["review_only"])
        if planned is not None:
            hints[code].append(_hint(code, "unlock", planned, f"计划解禁占总股本{planned['ratio_pct']}%，窗口未核全"))
    facts: dict[str, CompanyFacts] = {}
    scoring: dict[str, CompanyFinancialScoringObservation] = {}
    supplements: dict[str, CompanyResearchFinancial] = {}
    links: list[CompanyPublishedEvidenceLink] = []
    financial = _rows(files, "financial.jsonl", published, cancel_requested, review_cutoff)
    pledges = _rows(files, "pledge.jsonl", published, cancel_requested, review_cutoff)
    for item, finance, pledge in zip(chain((first,), coverage), financial, pledges, strict=True):
        code = str(item["code"])
        if code != finance["code"] or code != pledge["code"] or item is not first and item["publication"] is not None:
            raise ValueError("company_share_population_mismatch")
        if len(facts) >= 12_000:
            raise ValueError("company_share_population_exceeded")
        facts[code] = _issuer(
            code, item, finance, pledge, unlocks.get(code, ()), risks.get(code, ()), positives.get(code, ()), scoring,
        )
        latest = facts[code].latest_financial
        review = cast(_Row | None, finance["review_only"])
        if review is not None:
            note = _financial_hint(code, review)
            if note:
                hints[code].append(note)
        pledged = cast(_Row | None, pledge["review_only"])
        if pledged is not None:
            text = f"质押比例{pledged['ratio_pct']}%" if pledged["ratio_pct"] else "质押比例显示为零，精度待核"
            if pledged["prior_pct"] is not None:
                text += f"，较前期变化{pledged['change_pct_points']}个百分点"
            hints[code].append(_hint(code, "pledge", pledged, text))
        if latest is not None and code in scoring:
            supplement = _research_supplement(finance, scoring[code], latest)
            if supplement is not None:
                supplements[code] = supplement
        links.extend(_links(code, item))
    if not (risks.keys() | positives.keys() | unlocks.keys() | hints.keys()) <= facts.keys():
        raise ValueError("company_share_orphan_row")
    link_keys = {(entry.code, entry.link.evidence_id) for entry in links}
    if len(link_keys) != len(links):
        raise ValueError("company_share_ambiguous_link")
    checked = {(entry.code, entry.link.evidence_id) for entry in links if entry.link.body_checked}
    confirmed = {(receipt.code, receipt.event_id) for receipt in receipts}
    for code, events in risks.items():
        for event_risk in events:
            if (code, event_risk.event_id) in confirmed and any((code, key) not in checked for key in event_risk.evidence_ids):
                raise ValueError("company_share_risk_receipt_unverified")
    links_snapshot = CompanyDocumentLinkSnapshot(
        identity, tuple(links), tuple(sorted(receipts, key=lambda x: (x.code, x.event_id))),
    )
    _check(cancel_requested)
    return CompanyShareReader(
        published, tuple(sorted(exclusions, key=lambda x: (x.code, x.reason, x.source, x.source_key))),
        MappingProxyType(facts), MappingProxyType(scoring), MappingProxyType(supplements), links_snapshot,
        review_cutoff, MappingProxyType({code: tuple(items) for code, items in hints.items()}),
    )


__all__ = ["CompanyShareReader", "ReadCompanyShare"]
