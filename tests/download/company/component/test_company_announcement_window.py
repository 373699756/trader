"""Annual risk continuity through the ordinary isolated three-database publication."""

import hashlib
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from tests.helpers.download.company.announcement_material import DISCLOSURE_DETAIL, REPURCHASE_PLAN, CommitAnnouncement
from tests.helpers.download.company.sync_runtime import BuildCompanyRuntime
from tests.helpers.download.company.sync_scope import SYNC_SCOPE
from tests.helpers.shared.configuration import SQLitePolicyFixture
from trader.download.application.company_financial_producer import BuildCompanyFinancialRoundQuery
from trader.download.domain.company_document_links import CompanyPublishedEvidenceLink
from trader.download.domain.company_events import (
    CompanyDataState,
    CompanyEventStatus,
    CompanyEvidenceLink,
    CompanyPositiveStatus,
    CompanyReviewReason,
    CompanyRiskType,
    ContractMeasurements,
)
from trader.download.domain.company_evidence import CompanyDocumentExtraction, Disclosure
from trader.download.domain.company_facts import CompanyFacts
from trader.download.infra.company_announcement_window import ReadCompanyAnnouncementWindow
from trader.download.infra.company_facts_index import CompanyInputReceipt
from trader.download.infra.company_facts_reader import SQLiteCompanyEvidenceReader
from trader.download.infra.company_field_publication import CompanyFieldProofRulesHash
from trader.download.infra.company_link_codec import DecodeCompanyLink, EncodeCompanyLink
from trader.download.infra.company_sync_runtime import CompanySyncRuntime
from trader.infra.sqlite_connection import SQLiteSession
from trader.recommendation.domain.scoring.company import IsCompanyRiskEffective

_CUTOFF = SYNC_SCOPE.cutoff
_START = _CUTOFF.date() - timedelta(days=365)
_CODES = SYNC_SCOPE.codes
_INVESTIGATION = (
    "证券代码：600001 公告编号：2026-001\n关于收到立案告知书的公告\n"
    "本公司收到中国证券监督管理委员会出具的《立案告知书〔2026〕调查1号》。"
    "因本公司涉嫌信息披露违法违规，中国证券监督管理委员会决定对本公司立案调查。"
) + DISCLOSURE_DETAIL


def _prepare(runtime: CompanySyncRuntime, reader: SQLiteCompanyEvidenceReader, cutoff: datetime = _CUTOFF) -> CompanyFacts:
    runtime.prepare_local(
        replace(SYNC_SCOPE, cutoff=cutoff),
        check=lambda: None,
        cancel_requested=lambda: False,
        eligible_codes=_CODES,
        financial_query=BuildCompanyFinancialRoundQuery(cutoff),
    )
    return reader.read(_CODES)[0]


def _directory(runtime: CompanySyncRuntime, cutoff: datetime = _CUTOFF, *, late: bool = False, signed: bool = True) -> None:
    checked = cutoff + timedelta(minutes=int(late))
    window = ("sse", (cutoff.date() - timedelta(days=365)).isoformat(), cutoff.date().isoformat())
    with SQLiteSession(runtime.material.path, sqlite_policy=SQLitePolicyFixture()) as raw:
        raw.run("INSERT OR REPLACE INTO coverage VALUES(?,?,?,?)", (*window, checked.isoformat()))
        if signed:
            raw.run(
                """INSERT INTO partitions(market,start_date,end_date,next_page,expected_rows,received_rows,is_complete,checked_at)
                    VALUES(?,?,?,2,1,1,1,?)""",
                (*window, checked.isoformat()),
            )
            raw.run("INSERT INTO disclosure_query_contracts VALUES(?,?,?,'',30,'all_announcements')", window)


def _seed(
    runtime: CompanySyncRuntime, reader: SQLiteCompanyEvidenceReader, *, age: int = 10, width: int = 365
) -> None:
    """Supply an independently audited starting fact, not inferred from an empty directory."""
    at = _CUTOFF - timedelta(days=age)
    runtime.initialize(_CODES, at)
    initial = reader.read(_CODES)[0]
    fact = replace(
        initial,
        announcement_state=CompanyDataState.COMPLETE,
        announcement_coverage_start=at.date() - timedelta(days=width),
        announcement_coverage_end=at.date(),
    )
    runtime.normalized.publish_prepared(
        _CODES, (fact,), (), (), (), at, field_rules_hash=CompanyFieldProofRulesHash(),
    )


@pytest.mark.parametrize("scenario", ("verified", "missing", "gap", "short", "late", "unsigned", "empty_page", "no_rows", "wrong_issuer"))
def test_annual_window_requires_an_opening_and_current_issuer_evidence(tmp_path: Path, scenario: str) -> None:
    runtime, reader, transport, physical = BuildCompanyRuntime(tmp_path)
    with transport:
        if scenario == "missing":
            runtime.initialize(_CODES, _CUTOFF)
        else:
            _seed(runtime, reader, age=366 if scenario == "gap" else 10, width=364 if scenario == "short" else 365)
        _directory(runtime, late=scenario == "late", signed=scenario != "unsigned")
        if scenario == "empty_page":
            with SQLiteSession(runtime.material.path, sqlite_policy=SQLitePolicyFixture()) as raw:
                raw.run("UPDATE partitions SET expected_rows=0,received_rows=0")
        if scenario != "no_rows":
            text = REPURCHASE_PLAN.replace("600001", "600002") if scenario == "wrong_issuer" else REPURCHASE_PLAN
            CommitAnnouncement(runtime, text, key="plan", title="关于回购股份的公告")
        fact = _prepare(runtime, reader)
        assert not fact.risk_events
        assert (fact.announcement_state is CompanyDataState.COMPLETE) is (scenario == "verified")
        if scenario == "verified":
            assert fact.announcement_coverage_start == _START and fact.announcement_coverage_end == _CUTOFF.date()
            assert fact.checked_at == _CUTOFF and not any(reason.scope == "risk" for reason in fact.review_reasons)
        else:
            assert any(reason.scope == "risk" for reason in fact.review_reasons)
        identity = reader.publication_identity()
        assert _prepare(runtime, reader) == fact and reader.publication_identity() == identity
        assert not physical


def test_pending_risk_resumes_from_exact_opening_and_withdrawal_preserves_the_case(tmp_path: Path) -> None:
    runtime, reader, transport, physical = BuildCompanyRuntime(tmp_path)
    with transport:
        _seed(runtime, reader)
        _directory(runtime)
        disclosure = Disclosure(
            "cninfo", "risk", _CODES, "关于收到立案告知书的公告",
            _CUTOFF - timedelta(days=2), "https://example.test/risk", "1" * 64,
        )
        runtime.material.register_disclosures((disclosure,))
        pending = _prepare(runtime, reader)
        assert pending.pending_document_count == 1 and pending.announcement_state is CompanyDataState.PARTIAL
        assert _prepare(runtime, reader) == pending
        runtime.material.commit_document(
            disclosure, CompanyDocumentExtraction(_INVESTIGATION, "text", b"p" * 32, "test_text"), _CUTOFF,
        )
        confirmed = _prepare(runtime, reader)
        assert confirmed.announcement_state is CompanyDataState.COMPLETE and confirmed.pending_document_count == 0
        assert confirmed.risk_events[0].status is CompanyEventStatus.ONGOING
        with SQLiteSession(runtime.material.path, sqlite_policy=SQLitePolicyFixture()) as raw:
            raw.run("UPDATE disclosures SET body_retained=0 WHERE source_key='risk'")
        assert _prepare(runtime, reader) == confirmed
        with SQLiteSession(runtime.material.path, sqlite_policy=SQLitePolicyFixture()) as raw:
            raw.run("DELETE FROM disclosure_codes WHERE code=?", _CODES)
        withdrawn = _prepare(runtime, reader)
        assert withdrawn.announcement_state is CompanyDataState.PARTIAL
        assert withdrawn.risk_events == confirmed.risk_events and not physical


def test_opening_receipt_cannot_be_detached_from_its_original_commit(tmp_path: Path) -> None:
    runtime, reader, transport, _ = BuildCompanyRuntime(tmp_path)
    with transport:
        _seed(runtime, reader)
        _directory(runtime)
        pending = _prepare(runtime, reader)
        with (
            SQLiteSession(runtime.material.path, sqlite_policy=SQLitePolicyFixture()) as raw,
            SQLiteSession(runtime.facts.path, sqlite_policy=SQLitePolicyFixture()) as formal,
        ):
            def can_resume() -> bool:
                window, _ = ReadCompanyAnnouncementWindow(
                    raw, formal, pending, _CUTOFF, runtime.facts.extraction_hash, (), lambda: None,
                )
                return window is not None

            assert can_resume()
            formal.run("UPDATE company_input_receipt SET record_hash=? WHERE source='company_publication'", ("0" * 64,))
            assert not can_resume()


@pytest.mark.parametrize(
    ("title", "conclusion", "resolved"),
    (
        ("关于调查终结的公告", "调查终结。", True),
        ("关于撤销立案的公告", "证监会决定撤销立案。", True),
        ("关于调查终结的公告", "调查终结。上述调查终结决定未被撤销。", True),
        ("关于调查终结的更正公告", "调查终结。", False),
        ("关于撤销调查终结的公告", "调查终结。上述调查终结决定现已撤销。", False),
        ("关于调查终结的修正公告", "调查终结。上述调查终结决定现已撤销。", False),
        ("关于调查终结的修正公告", "调查终结。", False),
        ("关于调查终结的公告", "调查终结。上述调查终结决定现已撤销。", False),
        ("关于调查终结的公告", "本公司未收到调查终结决定。", False),
        ("关于调查终结的公告", "本公司未收到中国证监会出具的调查终结通知书。", False),
        ("关于调查终结的公告", "前述调查终结表述有误，本案仍在调查中。", False),
    ),
)
def test_old_investigation_survives_rollover_and_needs_an_unambiguous_closure(
    tmp_path: Path, title: str, conclusion: str, resolved: bool
) -> None:
    runtime, reader, transport, physical = BuildCompanyRuntime(tmp_path)
    prior = _CUTOFF - timedelta(days=2)
    with transport:
        _seed(runtime, reader)
        _directory(runtime, prior)
        notice = Disclosure(
            "cninfo", "investigation", _CODES, "关于收到立案告知书的公告",
            _CUTOFF - timedelta(days=366), "https://example.test/risk", "2" * 64,
        )
        runtime.material.register_disclosures((notice,))
        runtime.material.commit_document(
            notice, CompanyDocumentExtraction(_INVESTIGATION, "text", b"p" * 32, "test_text"), prior,
        )
        before = _prepare(runtime, reader, prior)
        assert before.announcement_state is CompanyDataState.COMPLETE and before.risk_events
        _directory(runtime)
        CommitAnnouncement(runtime, REPURCHASE_PLAN, key="plan", title="关于回购股份的公告")
        current = _prepare(runtime, reader)
        assert current.announcement_state is CompanyDataState.COMPLETE
        assert current.risk_events == before.risk_events
        CommitAnnouncement(
            runtime,
            f"证券代码：600001 公告编号：2026-002\n{title}\n"
            f"本公司收到证监会〔2026〕调查1号通知，{conclusion}" + DISCLOSURE_DETAIL,
            key="closure",
            title=title,
        )
        after = _prepare(runtime, reader)
        if not resolved:
            assert after.announcement_state is CompanyDataState.PARTIAL and after.risk_events == current.risk_events
            assert any(reason.reason_code == "revision_pending" and reason.evidence_id == "closure" for reason in after.review_reasons)
        else:
            assert after.announcement_state is CompanyDataState.COMPLETE
            assert after.risk_events[0].status is CompanyEventStatus.RESOLVED
            assert after.risk_events[0].evidence_ids == ("investigation", "closure")
        assert _prepare(runtime, reader) == after and not physical


@pytest.mark.parametrize("backfill", (False, True))
@pytest.mark.parametrize(("title", "statement", "resolved", "fraud"), (
    ("关于申请终止调查的进展公告", "本公司就〔2026〕调查1号申请终止调查，证监会已驳回本公司的申请。", False, False),
    ("关于申请终止调查的进展公告", "本公司就〔2026〕调查1号向证监会申请终止调查，等待审批。", False, False),
    ("关于终止调查的公告", "本公司收到证监会〔2026〕调查1号终止调查申请受理通知。", False, False),
    ("关于终止调查的公告", "本公司就〔2026〕调查1号向证监会咨询终止调查事宜。", False, False),
    ("关于终止调查的公告", "本公司收到证监会〔2026〕调查1号通知，证监会决定终止调查。", True, False),
    ("关于因财务造假调查终结并收到行政处罚决定书的公告",
     "本公司收到证监会〔2026〕调查1号行政处罚决定书，调查终结。证监会认定本公司实施财务造假。", True, True),
))
def test_issuer_decision_requires_effective_closure_and_keeps_independent_findings(
    tmp_path: Path, title: str, statement: str, resolved: bool, fraud: bool, backfill: bool,
) -> None:
    runtime, reader, transport, physical = BuildCompanyRuntime(tmp_path)
    with transport:
        _seed(runtime, reader)
        _directory(runtime)
        if not backfill:
            CommitAnnouncement(runtime, _INVESTIGATION, days=2)
            assert IsCompanyRiskEffective(_prepare(runtime, reader).risk_events[0], _CUTOFF)
        text = f"证券代码：600001 公告编号：2026-002\n{title}\n{statement}" + DISCLOSURE_DETAIL
        decision = CommitAnnouncement(runtime, text, key="decision", title=title)
        if backfill:
            _prepare(runtime, reader)
            CommitAnnouncement(runtime, _INVESTIGATION, days=2)
        fact = _prepare(runtime, reader)
        risks = {event.risk_type: event for event in fact.risk_events}
        assert len(fact.risk_events) == len(risks) == 1 + int(fraud)
        investigation = risks[CompanyRiskType.OFFICIAL_INVESTIGATION]
        assert investigation.case_id == "〔2026〕调查1号"
        assert IsCompanyRiskEffective(investigation, _CUTOFF) is not resolved
        if resolved:
            assert investigation.resolved_at == decision.published_at
            assert investigation.evidence_ids == ("investigation", "decision")
            assert fact.announcement_state is CompanyDataState.COMPLETE
        else:
            assert investigation.status is CompanyEventStatus.ONGOING
            assert investigation.evidence_ids == ("investigation",)
            assert fact.announcement_state is CompanyDataState.PARTIAL
            assert any(reason.scope == "risk" and reason.evidence_id == "decision" for reason in fact.review_reasons)
        if fraud:
            finding = risks[CompanyRiskType.FINANCIAL_FRAUD]
            assert finding.evidence_ids == ("decision",) and finding.case_id == investigation.case_id
            assert IsCompanyRiskEffective(finding, _CUTOFF)
        assert _prepare(runtime, reader) == fact and not physical


@pytest.mark.parametrize(("release", "resolved"), (
    ("拟解除违规担保", False), ("申请解除违规担保", False),
    ("尚未证实已解除违规担保", False), ("若已解除违规担保，另行通知", False),
    ("已解除部分违规担保", False), ("违规担保已全部解除", True),
    ("已解除违规担保，解除协议未生效", False), ("已解除违规担保", True),
    ("已解除违规担保，解除协议将于下月生效", False), ("已解除违规担保，解除协议自明日起生效", False),
    ("已解除违规担保，解除协议须经股东大会批准后生效", False), ("已解除违规担保，解除协议已生效", True),
    ("已解除违规担保，尚有部分担保责任未免除", False),
))
@pytest.mark.parametrize("backfill", (False, True))
def test_guarantee_release_requires_an_effective_same_case_statement(
    tmp_path: Path, release: str, resolved: bool, backfill: bool,
) -> None:
    runtime, reader, transport, physical = BuildCompanyRuntime(tmp_path)
    with transport:
        _seed(runtime, reader)
        _directory(runtime)
        for number in (12, 13):
            if number == 12 and backfill:
                continue
            _commit_guarantee(runtime, number)
        assert all(IsCompanyRiskEffective(event, _CUTOFF) for event in _prepare(runtime, reader).risk_events)
        CommitAnnouncement(
            runtime,
            f"证券代码：600001 公告编号：2026-014\n本公司就〔2026〕12号事项{release}。" + DISCLOSURE_DETAIL,
            key="release", title="关于解除违规担保的公告",
        )
        if backfill:
            assert _prepare(runtime, reader).risk_events[0].status is CompanyEventStatus.ONGOING
            _commit_guarantee(runtime, 12)
        fact = _prepare(runtime, reader)
        risks = {event.case_id: event for event in fact.risk_events}
        assert len(risks) == len(fact.risk_events) == 2
        assert IsCompanyRiskEffective(risks["〔2026〕13号"], _CUTOFF)
        assert IsCompanyRiskEffective(risks["〔2026〕12号"], _CUTOFF) is not resolved
        assert (fact.announcement_state is CompanyDataState.COMPLETE) is resolved
        if not resolved:
            assert any(reason.reason_code == "conclusion_unverified" for reason in fact.review_reasons)
        assert _prepare(runtime, reader) == fact and not physical


@pytest.mark.parametrize("backfill", (False, True))
@pytest.mark.parametrize(("kind", "title", "statement", "resolved"), (
    (CompanyRiskType.FORCED_DELISTING, "申请撤销退市决定", "申请撤销退市决定，已被驳回", False),
    (CompanyRiskType.FORCED_DELISTING, "撤销退市决定", "收到证券交易所通知，决定撤销退市决定", True),
    (CompanyRiskType.FORCED_DELISTING, "撤销退市决定", "收到证券交易所决定，撤销退市决定", True),
    (CompanyRiskType.FUND_OCCUPATION, "资金占用预计年底全部归还", "资金占用预计年底全部归还", False),
    (CompanyRiskType.FUND_OCCUPATION, "资金占用全部归还", "资金占用已全部归还", True),
))
def test_sustained_risk_needs_completed_same_case_closure(
    tmp_path: Path, kind: CompanyRiskType, title: str, statement: str, resolved: bool, backfill: bool,
) -> None:
    runtime, reader, transport, physical = BuildCompanyRuntime(tmp_path)

    def commit_risk(number: int) -> None:
        if kind is CompanyRiskType.FORCED_DELISTING:
            notice = "关于收到强制退市决定的公告"
            finding = f"本公司收到证券交易所强制退市决定〔2026〕{number}号。"
        else:
            notice = "关于收到资金占用行政处罚决定书的公告"
            finding = f"本公司收到证监会行政处罚决定书〔2026〕{number}号，认定本公司资金占用。"
        CommitAnnouncement(runtime, f"证券代码：600001 公告编号：2026-0{number}\n{finding}" + DISCLOSURE_DETAIL,
            key=f"12000000{number}", title=notice, days=2)

    with transport:
        _seed(runtime, reader)
        _directory(runtime)
        commit_risk(13)
        if not backfill:
            commit_risk(12)
        assert all(IsCompanyRiskEffective(event, _CUTOFF) for event in _prepare(runtime, reader).risk_events)
        decision = CommitAnnouncement(runtime,
            f"证券代码：600001 公告编号：2026-014\n本公司就〔2026〕12号事项{statement}。" + DISCLOSURE_DETAIL,
            key="1200000014", title=f"关于{title}的公告")
        if backfill:
            assert _prepare(runtime, reader).risk_events[0].status is CompanyEventStatus.ONGOING
            commit_risk(12)
        fact = _prepare(runtime, reader)
        risks = {event.case_id: event for event in fact.risk_events}
        assert len(risks) == len(fact.risk_events) == 2
        assert IsCompanyRiskEffective(risks["〔2026〕13号"], _CUTOFF)
        risk = risks["〔2026〕12号"]
        assert risk.risk_type is kind and IsCompanyRiskEffective(risk, _CUTOFF) is not resolved
        assert (fact.announcement_state is CompanyDataState.COMPLETE) is resolved
        if resolved:
            assert risk.resolved_at == decision.published_at
            assert risk.evidence_ids == ("1200000012", decision.identity)
        else:
            assert risk.evidence_ids == ("1200000012",)
            assert any(reason.evidence_id == decision.identity and reason.reason_code == "conclusion_unverified"
                       for reason in fact.review_reasons)
        assert _prepare(runtime, reader) == fact and not physical


@pytest.mark.parametrize(("effect", "binding"), (
    ("尚未生效", False), ("仍未生效", False), ("不具备法律约束力", False), ("已生效", True),
))
def test_contract_effect_and_measurements_reach_publication_independently(
    tmp_path: Path, effect: str, binding: bool,
) -> None:
    runtime, reader, transport, physical = BuildCompanyRuntime(tmp_path)
    with transport:
        _seed(runtime, reader)
        _directory(runtime)
        body = (
            f"证券代码：600001 公告编号：2026-012\n本公司已签订正式合同。本合同{effect}。"
            "合同总金额为人民币2000万元（不含税）。2025年度经审计的营业收入为人民币10000万元（不含税）。"
            "2025年年度报告于2026年4月20日披露。"
        )
        CommitAnnouncement(runtime, body + DISCLOSURE_DETAIL, key="1200000012", title="关于签订重大合同的公告", days=2)
        fact = _prepare(runtime, reader)
        event, = fact.positive_events
        assert isinstance(event.measurements, ContractMeasurements)
        assert event.measurements.amount_to_revenue_pct == 20 and event.measurements.binding_confirmed is binding
        assert event.status is (CompanyPositiveStatus.IMPLEMENTING if binding else CompanyPositiveStatus.PLANNED)
        assert event.positive_level == (3 if binding else 0)
        assert bool(event.level_milestones) is binding
        assert bool(fact.review_reasons) is not binding
        assert _prepare(runtime, reader) == fact and not physical


@pytest.mark.parametrize("backfill", (True, False))
def test_saved_contract_link_cannot_override_explicit_nonbinding_statement(tmp_path: Path, backfill: bool) -> None:
    runtime, reader, transport, physical = BuildCompanyRuntime(tmp_path)

    def commit_plan() -> None:
        CommitAnnouncement(runtime, "证券代码：600001 公告编号：2026-012\n关于签订重大合同的公告。"
                           "本公司拟签订正式合同，双方正在确认具体条款。" + DISCLOSURE_DETAIL,
                           key="1200000012", title="关于签订重大合同的公告", days=2)

    with transport:
        _seed(runtime, reader)
        _directory(runtime)
        if not backfill:
            commit_plan()
            _prepare(runtime, reader)
        CommitAnnouncement(runtime,
            "证券代码：600001 公告编号：2026-013\n本公司就公告编号：2026-012披露进展，已签订正式合同。"
            "本合同仍未生效。合同金额为人民币2000万元（不含税）。" + DISCLOSURE_DETAIL,
            key="1200000013", title="关于签订重大合同的进展公告")
        if backfill:
            assert any(reason.reason_code == "progress_unlinked" for reason in _prepare(runtime, reader).review_reasons)
            commit_plan()
        with SQLiteSession(runtime.material.path, sqlite_policy=SQLitePolicyFixture()) as raw:
            payload = raw.run("SELECT payload FROM document_link_candidates WHERE source_key='1200000013'").require_one()[0]
            link = DecodeCompanyLink(payload)
            assert link.positive is not None and isinstance(link.positive.measurements, ContractMeasurements)
            stale = replace(link.positive, status=CompanyPositiveStatus.IMPLEMENTING,
                            measurements=replace(link.positive.measurements, binding_confirmed=True))
            raw.run("UPDATE document_link_candidates SET payload=? WHERE source_key='1200000013'",
                    (EncodeCompanyLink(replace(link, positive=stale)),))
        fact = _prepare(runtime, reader)
        event, = fact.positive_events
        assert event.evidence_ids == ("1200000012", "1200000013")
        assert isinstance(event.measurements, ContractMeasurements) and not event.measurements.binding_confirmed
        assert event.status is CompanyPositiveStatus.PLANNED and event.positive_level == 0
        assert _prepare(runtime, reader) == fact and not physical


def _commit_guarantee(runtime: CompanySyncRuntime, number: int) -> None:
    CommitAnnouncement(
        runtime,
        f"证券代码：600001 公告编号：2026-0{number}\n"
        f"本公司收到证监会行政处罚决定书〔2026〕{number}号，认定本公司违规担保。" + DISCLOSURE_DETAIL,
        key=f"guarantee-{number}", title="关于收到违规担保行政处罚决定书的公告", days=2,
    )


@pytest.mark.parametrize("backfill", (False, True))
def test_saved_mixed_decision_must_recheck_each_closure_against_the_original(tmp_path: Path, backfill: bool) -> None:
    runtime, reader, transport, physical = BuildCompanyRuntime(tmp_path)
    with transport:
        _seed(runtime, reader)
        _directory(runtime)
        if not backfill:
            _commit_guarantee(runtime, 12)
            _prepare(runtime, reader)
        CommitAnnouncement(
            runtime,
            "证券代码：600001\n公告编号：2026-013\n本公司就〔2026〕12号事项拟解除违规担保。"
            "本公司收到证监会〔2026〕12号通知，调查终结。" + DISCLOSURE_DETAIL,
            key="mixed", title="关于解除违规担保及调查终结的公告",
        )
        with SQLiteSession(runtime.material.path, sqlite_policy=SQLitePolicyFixture()) as raw:
            payload = raw.run("SELECT payload FROM document_link_candidates WHERE source_key='mixed'").require_one()[0]
            candidate = DecodeCompanyLink(payload)
            assert candidate.closures == (CompanyRiskType.OFFICIAL_INVESTIGATION,)
            stale = replace(candidate, closures=(*candidate.closures, CompanyRiskType.ILLEGAL_GUARANTEE))
            raw.run("UPDATE document_link_candidates SET payload=? WHERE source_key='mixed'", (EncodeCompanyLink(stale),))
        if backfill:
            _prepare(runtime, reader)
            _commit_guarantee(runtime, 12)
        fact = _prepare(runtime, reader)
        risk, = fact.risk_events
        assert IsCompanyRiskEffective(risk, _CUTOFF) and risk.evidence_ids == ("guarantee-12",)
        assert any(reason.reason_code == "conclusion_unverified" for reason in fact.review_reasons)
        assert _prepare(runtime, reader) == fact and not physical


@pytest.mark.parametrize(("statement", "issuer"), (
    ("子公司收到证监会立案告知书〔2026〕12号。", False),
    ("本公司参股公司收到证监会立案告知书〔2026〕12号。", False),
    ("董事张三收到证监会立案告知书〔2026〕12号。", False),
    ("本公司收到证监会立案告知书〔2026〕12号。", True),
    ("证监会尚未决定对本公司立案，相关立案告知书仍待确认。", False),
    ("本公司收到证监会立案告知书〔2026〕12号。证监会尚未决定对本公司立案。", False),
    ("本公司收到证监会立案告知书〔2026〕12号。证监会决定对董事张三立案。", False),
    ("本公司收到证监会立案告知书〔2026〕12号。证监会决定对本公司立案。", True),
    ("本公司收到中国证监会出具的立案告知书，涉案当事人为董事张三〔2026〕12号。", False),
    ("本公司收到中国证监会对本公司出具的《立案告知书》〔2026〕12号。", True),
    ("本公司收到中国证券监督管理委员会（以下简称中国证监会）出具的《立案告知书》〔2026〕12号。", True),
    (
        "海辰科技股份有限公司（以下简称“公司”）于2026年9月1日收到中国证券监督管理委员会"
        "（以下简称“中国证监会”）下发的《立案告知书》（证监立案字12345号）。"
        "根据有关规定，中国证监会决定对公司立案。特此公告。海辰科技股份有限公司董事会",
        True,
    ),
    (
        "一、公司收到立案告知书的情况海辰（上海）科技股份有限公司（简称“公司”）于近日收到"
        "中国证券监督管理委员会（简称“中国证监会”）对公司下发的《中国证券监督管理委员会立案告知书》。"
        "根据有关规定，决定对公司立案。特此公告。1海辰（上海）科技股份有限公司董事会",
        True,
    ),
    (
        "海辰科技股份有限公司（以下简称“公司”）副总经理张三于今日收到证监会出具的《立案告知书》。"
        "证监会决定对张三先生立案。特此公告。海辰科技股份有限公司董事会",
        False,
    ),
    (
        "星河科技股份有限公司（以下简称“公司”）于近日收到证监会下发的《立案告知书》。"
        "证监会决定对公司立案。星河科技股份有限公司董事会已披露公告。特此公告。海辰科技股份有限公司董事会",
        False,
    ),
    (
        "海辰科技股份有限公司（以下简称“公司”）于今日收到证监会下发的《立案告知书》。"
        "证监会尚未决定对公司立案。特此公告。海辰科技股份有限公司董事会",
        False,
    ),
    (
        "海辰科技股份有限公司（以下简称“公司”）于今日收到证监会下发的《立案告知书》。"
        "证监会决定对公司立案。被调查人为张三。特此公告。海辰科技股份有限公司董事会",
        False,
    ),
))
def test_investigation_actor_cannot_be_inherited_from_the_assurance(
    tmp_path: Path, statement: str, issuer: bool,
) -> None:
    runtime, reader, transport, physical = BuildCompanyRuntime(tmp_path)
    with transport:
        _seed(runtime, reader)
        _directory(runtime)
        text = (
            "证券代码：600001 公告编号：2026-002\n本公司及董事会全体成员保证公告内容真实、准确、完整。"
            f"{statement}"
        ) + DISCLOSURE_DETAIL
        CommitAnnouncement(runtime, text, title="关于收到立案告知书的公告")
        fact = _prepare(runtime, reader)
        if issuer:
            risk, = fact.risk_events
            assert risk.risk_type is CompanyRiskType.OFFICIAL_INVESTIGATION and risk.risk_level == 4
            assert IsCompanyRiskEffective(risk, _CUTOFF)
        else:
            assert not fact.risk_events and fact.announcement_state is CompanyDataState.PARTIAL
            assert any(reason.reason_code == "subject_unverified" for reason in fact.review_reasons)
        assert _prepare(runtime, reader) == fact and not physical


def test_previously_unlinked_decision_cannot_bypass_the_amended_body_check(tmp_path: Path) -> None:
    runtime, reader, transport, physical = BuildCompanyRuntime(tmp_path)
    with transport:
        _seed(runtime, reader)
        _directory(runtime)
        CommitAnnouncement(runtime, _INVESTIGATION, days=2)
        confirmed = _prepare(runtime, reader)
        assert confirmed.risk_events[0].status is CompanyEventStatus.ONGOING
        text = (
            "证券代码：600001 公告编号：2026-002\n关于调查终结的公告\n"
            "本公司收到证监会〔2026〕调查1号通知，调查终结。上述调查终结决定现已撤销。"
        ) + DISCLOSURE_DETAIL
        notice = CommitAnnouncement(runtime, text, key="closure", title="关于调查终结的公告")
        pending = replace(
            confirmed,
            announcement_state=CompanyDataState.PARTIAL,
            review_reasons=(CompanyReviewReason("risk", "resolution_unlinked", notice.identity, _CUTOFF, "解除公告未关联原事件"),),
        )
        receipt = CompanyInputReceipt(
            notice.source, notice.identity, pending.code, notice.digest, runtime.facts.extraction_hash,
            hashlib.sha256(text.encode()).digest(), _CUTOFF, "valid", "earlier-rules",
        )
        link = CompanyPublishedEvidenceLink(
            pending.code, notice.source, notice.digest,
            CompanyEvidenceLink(notice.identity, notice.title, notice.url, notice.published_at, True),
        )
        runtime.normalized.publish_prepared(
            _CODES, (pending,), (), (receipt,), (link,), _CUTOFF,
            field_rules_hash=CompanyFieldProofRulesHash(), sources=((receipt.source_key, receipt.source),),
        )
        reviewed = _prepare(runtime, reader)
        assert reviewed.risk_events == confirmed.risk_events
        assert any(reason.reason_code == "revision_pending" for reason in reviewed.review_reasons)
        assert _prepare(runtime, reader) == reviewed and not physical


def test_formal_adoption_after_cutoff_does_not_expire_the_same_input_window(tmp_path: Path) -> None:
    runtime, reader, transport, physical = BuildCompanyRuntime(tmp_path)
    with transport:
        _seed(runtime, reader)
        _directory(runtime)
        adopted = _CUTOFF + timedelta(hours=1)
        runtime.facts._adoption_clock = lambda: adopted
        title = "关于收到北京证监局警示函的公告"
        text = (
            "证券代码：600001\n证券简称：示例科技\n公告编号：2026-088\n" + title + "。本公司保证信息披露准确。"
            "北京示例科技股份有限公司于近日收到中国证券监督管理委员会北京监管局下发的《关于对北京示例科技股份有限公司、甲某"
            "采取出具警示函措施的决定》（［2026］244号）。根据有关规定，我局决定对你们采取出具警示函的行政监管措施。"
            "特此公告。北京示例科技股份有限公司董事会2026年11月16日"
        )
        CommitAnnouncement(runtime, text, key="warning", title=title)
        confirmed = _prepare(runtime, reader)
        assert confirmed.announcement_state is CompanyDataState.COMPLETE and confirmed.published_at == adopted
        head = reader.publication_identity()
        assert _prepare(runtime, reader) == confirmed and reader.publication_identity() == head and not physical


def test_changed_announcement_keeps_the_formal_risk_and_suspends_coverage(tmp_path: Path) -> None:
    runtime, reader, transport, physical = BuildCompanyRuntime(tmp_path)
    with transport:
        _seed(runtime, reader)
        _directory(runtime)
        CommitAnnouncement(runtime, _INVESTIGATION)
        confirmed = _prepare(runtime, reader)
        assert confirmed.announcement_state is CompanyDataState.COMPLETE and confirmed.risk_events
        CommitAnnouncement(runtime, _INVESTIGATION.replace("决定对本公司立案调查", "未对本公司立案调查"))
        amended = _prepare(runtime, reader)
        assert amended.announcement_state is CompanyDataState.PARTIAL and amended.risk_events == confirmed.risk_events
        assert any(review.reason_code == "revision_pending" for review in amended.review_reasons)
        assert _prepare(runtime, reader) == amended and not physical
