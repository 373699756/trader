"""Exercise supplier/issuer binding, partial admission and exact body dependencies."""

import hashlib
import json
import time
from dataclasses import replace
from datetime import date, timedelta

import pytest

from scripts.download.company.company_field_audit import AuditCompanyFields
from scripts.download.company.company_financial_replay import AuditCompanyFinancialAdoption
from scripts.download.company.company_publication_audit import AuditCompanyPublication
from tests.helpers.download.company.company_financial_report import AT, ReportDocument
from tests.helpers.download.company.financial_admission import (
    ADMISSION_CUTOFF,
    ORIGINAL_REPORT,
    REPORT_PERIOD,
    AdmissionObservation,
)
from tests.helpers.download.configuration import CompanyEventPolicyFixture
from tests.helpers.shared.configuration import SQLitePolicyFixture
from trader.download.domain.company_events import CompanyDataState
from trader.download.domain.company_evidence import CompanyEvidenceInput
from trader.download.domain.company_facts import CompileCompanyFacts
from trader.download.domain.company_financial_admission import (
    CompanyFinancialAdmission,
    CompanyFinancialRevisionProof,
    MatchCompanyFinancialOriginal,
    ReadCompanyOriginalFinancialValues,
)
from trader.download.domain.company_financial_report import IsCompanyFinancialReportTitle
from trader.download.domain.company_normalization import ApplyCompanyFinancialAdmission, CompanyNormalizationCommit
from trader.download.domain.company_source_records import (
    CompanyFinancialMissingField,
    CompanyFinancialSourceRecordHash,
    CompanyFinancialSourceValues,
)
from trader.download.infra.company_evidence_adoption import (
    ProjectCompanyEvidenceAdoptions,
    ReadCompanyEvidenceAdoptionWitnesses,
)
from trader.download.infra.company_facts_index import SQLiteCompanyFactsIndex
from trader.download.infra.company_financial_observations import WriteCompanyFinancialObservations
from trader.download.infra.company_financial_publication import (
    CompanyFinancialAdmissionReceipts,
    IsCompanyFinancialDirectoryEvidence,
    PrepareCompanyFinancialAdmissions,
    ReadCompanyFinancialIssuerEvidence,
    ReadPublishedFinancialReferences,
    ReadCompanyFinancialRevisionNotices,
)
from trader.download.infra.company_source_schema import COMPANY_SOURCE_SCHEMA
from trader.infra.sqlite_connection import EnsureSQLiteSchema, SQLiteConnectionOptions, SQLiteSession


@pytest.mark.parametrize(("title", "period", "matches"), (
    ("发行人2026年一季度报告", date(2026, 3, 31), True),
    ("发行人2026年半年度报告", date(2026, 6, 30), True),
    ("关于2026年三季度报告的更正公告", date(2026, 9, 30), True),
    ("2025年度报告全文", date(2025, 12, 31), True),
    ("2026年第三季度报告", date(2026, 6, 30), False),
    ("2026年第三季度报告", date(2026, 9, 29), False),
    ("2026年半年度报告摘要", date(2026, 6, 30), False),
    ("关于2025年年度报告及2026年第一季度报告的更正", date(2026, 3, 31), False),
    ("关于2026年半年度报告及三季度报告的更正", date(2026, 6, 30), False),
    ("关于2025、2026年第三季度报告的更正", date(2026, 9, 30), False),
))
def test_source_audit_binds_exact_report_period(title, period, matches):
    assert IsCompanyFinancialReportTitle(title, period) is matches


def test_admission_binds_ytd_profits_and_only_independently_proven_ratios():
    supplier = AdmissionObservation()
    report = MatchCompanyFinancialOriginal(supplier, ReportDocument(ORIGINAL_REPORT), ADMISSION_CUTOFF)
    assert report is not None
    assert (report.report_date, report.published_at) == (REPORT_PERIOD, AT)
    assert (report.parent_net_profit, report.core_net_profit) == (-170.0, 2.0)
    assert report.net_profit_growth_pct == supplier.financial.net_profit_growth_pct
    assert report.core_profit_growth_pct == 34.0
    assert report.basic_eps == 0.0
    assert report.roe_pct == 0.0
    assert report.revenue_growth_pct is None  # supplier's 20 disagrees with the issuer's 21
    assert report.book_value_per_share is None  # issuer table has no matching cell
    assert supplier.financial.core_profit_growth_pct is None
    assert MatchCompanyFinancialOriginal(supplier, replace(ReportDocument(ORIGINAL_REPORT), checked=False), ADMISSION_CUTOFF) is None

    missing_unit = MatchCompanyFinancialOriginal(supplier, ReportDocument(ORIGINAL_REPORT.replace("-16.08%", "-16.08")), ADMISSION_CUTOFF)
    assert missing_unit is not None and missing_unit.net_profit_growth_pct is None


_BANK_REPORT = (
    "证券代码：600001\n示例银行2026年第三季度报告\n"
    "2.1 主要会计数据和财务指标\n单位：百万元人民币\n"
    "2026 年     2025 年  较上年末\n项目\n9 月 30 日 12 月 31 日     增减(%)\n"
    "归属于本行普通股股东的权益总额  758,556  723,865  4.79\n"
    "归属于本行普通股股东的每股净资产（元）  9.00  8.50  5.88\n"
    "2.2 非经常性损益项目和金额\n"
)


@pytest.mark.parametrize(("header", "label"), (
    ("2026 年     2025 年  较上年末\n项目\n9 月 30 日 12 月 31 日     增减(%)", "归属于本行普通股股东的每股净资产（元）  {}"),
    ("项目  2026年9月30日  2025年12月31日  比上年末增减(%)", "归属于本行普通股股东的\n{}\n每股净资产（元/股）"),
    ("项目  本报告期末  上年度末\n增减变动幅\n度（％）", "归属于母公司股东的每股净资产\n{}\n（元／股）"),
    ("项目  本报告期末  上年度末\n增减变动幅度(%)", "归属于上市公司普通股股东的\n{}\n每股净资产（元/股）"),
))
def test_bank_balance_sheet_only_admits_explicit_yuan_per_share(header, label):
    body = _BANK_REPORT.replace("2026 年     2025 年  较上年末\n项目\n9 月 30 日 12 月 31 日     增减(%)", header)
    body = body.replace("归属于本行普通股股东的每股净资产（元）  9.00  8.50  5.88", label.format("9.00  8.50  5.88"))
    supplier = AdmissionObservation()
    result = MatchCompanyFinancialOriginal(supplier, ReportDocument(body), ADMISSION_CUTOFF)
    assert result is not None and result.book_value_per_share == 9
    assert sum(value is not None for _, value in CompanyFinancialSourceValues(result)) == 1
    other = ReportDocument(body.replace("9.00", "13.63"))
    assert MatchCompanyFinancialOriginal(supplier, other, ADMISSION_CUTOFF) is None
    audited = ReadCompanyOriginalFinancialValues(supplier.financial, other, compare_supplier=False)
    assert audited is not None and audited.book_value_per_share == 13.63


@pytest.mark.parametrize(("old", "new"), (
    ("证券代码：600001", "证券代码：600002"),
    ("百万元人民币", "百万美元"),
    ("9 月 30 日 12 月 31 日", "12 月 31 日 9 月 30 日"),
    ("2026 年     2025 年", "2025 年     2026 年"),
    ("每股净资产（元）", "每股净资产（万元）"),
    ("每股净资产（元）", "每股净资产"),
    ("归属于本行普通股股东的每股", "注：归属于本行普通股股东的每股"),
    ("9.00  8.50", "8.50"),
    ("9.00  8.50", "-  9.00"),
    ("9.00  8.50", "9.00  8.50  8.00"),
    ("2.2 非经常性损益", "归属于本行普通股股东的每股净资产（元）  9.00  8.50  5.88\n2.2 非经常性损益"),
    ("2.2 非经常性损益", "其他章节"),
))
def test_bank_book_value_requires_unambiguous_original_and_current_column(old, new):
    document = ReportDocument(_BANK_REPORT.replace(old, new))
    assert ReadCompanyOriginalFinancialValues(AdmissionObservation().financial, document, compare_supplier=False) is None


@pytest.mark.parametrize(("period", "name", "header", "columns"), (
    (date(2026, 3, 31), "第一季度", "本报告期  上年同期  本报告期比上年同期增减(%)", "-170  20  -950%"),
    (date(2026, 6, 30), "半年度", "本报告期  本报告期比上年\n主要会计数据  上年同期\n（1－6月）  同期增减(%)", "-170  20  -950"),
    (date(2025, 12, 31), "年度", "2025年  2024年  本年比上年增减  2023年", "-170  20  -950%  19"),
))
def test_period_reports_bind_current_profit_and_current_end_bps_without_filling_absent_core(period, name, header, columns):
    supplier = AdmissionObservation()
    report = replace(supplier.financial, report_date=period, net_profit_growth_pct=None)
    supplier = replace(supplier, financial=report, record_hash=CompanyFinancialSourceRecordHash(report, "600001.SH", AT, AT, "CNY"),
        missing_fields=tuple(CompanyFinancialMissingField(field) for field, value in CompanyFinancialSourceValues(report) if value is None))
    title = f"{period.year}年{name}报告"
    end = f"{period.year}年末  {period.year-1}年末" if name == "年度" else "本报告期末  上年度末"
    document = ReportDocument(f"证券代码：600001\n{title}\n主要会计数据和财务指标\n单位：元 币种：人民币\n{header}\n"
        f"归属于上市公司股东的净利润  {columns}\n{end}\n归属于上市公司股东的每股净资产（元/股）  9.00  3.00\n", title=title)
    result = MatchCompanyFinancialOriginal(supplier, document, ADMISSION_CUTOFF)
    assert result is not None and result.parent_net_profit == -170 and result.net_profit_growth_pct == -950
    assert result.book_value_per_share == 9 and result.core_net_profit is None
    assert MatchCompanyFinancialOriginal(supplier, replace(document, text=document.text.replace("单位：元", "单位：万元")), ADMISSION_CUTOFF) is None


def test_half_year_ratio_units_belong_to_the_change_column_or_the_roe_row():
    supplier = AdmissionObservation()
    report = replace(supplier.financial, report_date=date(2026, 6, 30), roe_pct=0.19)
    supplier = replace(supplier, financial=report, record_hash=CompanyFinancialSourceRecordHash(report, "600001.SH", AT, AT, "CNY"))
    title = "2026年半年度报告"
    body = (f"证券代码：600001\n{title}\n主要会计数据和财务指标\n单位：元 币种：人民币\n"
            "本报告期  上年同期  本报告期比上年同期增减(%)\n"
            "营业总收入  120  100  20\n加权平均净资产收益率（%）  0.19  0.20  减少0.01个百分点\n")
    checked = MatchCompanyFinancialOriginal(supplier, ReportDocument(body, title=title), ADMISSION_CUTOFF)
    assert checked is not None and (checked.revenue_growth_pct, checked.roe_pct) == (20.0, 0.19)
    assert MatchCompanyFinancialOriginal(supplier, ReportDocument(
        body.replace("增减(%)", "增减").replace("收益率（%）", "收益率"), title=title), ADMISSION_CUTOFF) is None
    ambiguous = body.replace("营业总收入", "营业收入").replace("收益率（%）", "收益率")
    assert MatchCompanyFinancialOriginal(supplier, ReportDocument(ambiguous, title=title), ADMISSION_CUTOFF) is None


def test_closed_window_and_issuer_correction_confirms_exact_original_without_external_proof(tmp_path):
    original_body = ORIGINAL_REPORT.replace("证券代码：600001", "证券代码：600001  公告编号：2026-012")
    correction_body = ("证券代码：\n600001  公告编号：\n2026-015\n公司于2026年10月29日披露了2026-012号《2026年第三季度报告》，"
        "在第二部分“股东信息”中对“股东性质”表述有误，现更正如下。更正前：境内。更正后：境外。除以上更正内容外，原公告其他内容不变。")
    supplier = AdmissionObservation()
    cutoff = ADMISSION_CUTOFF + timedelta(days=3)
    bodies = {}
    with SQLiteSession(tmp_path / "sources.sqlite3", sqlite_policy=SQLitePolicyFixture()) as collected:
        EnsureSQLiteSchema(collected, COMPANY_SOURCE_SCHEMA, allow_create=True, exact=True)
        for index, body, title, stamp in (
            (1, original_body, "2026年第三季度报告", AT),
            (2, correction_body, "2026年第三季度报告的更正公告", ADMISSION_CUTOFF),
        ):
            digest = hashlib.sha256(body.encode()).digest()
            bodies[digest] = body
            record = str(index) * 64
            collected.run("INSERT INTO disclosures VALUES (?,?,?,?,?,?,?,?,?,1,1)",
                (index, "cninfo", f"issuer-{index}", "announcement", title, stamp.isoformat(), "https://example.org/a", record, digest))
            collected.run("INSERT INTO disclosure_codes VALUES ('600001',?)", (index,))
            collected.run("INSERT INTO document_extractions VALUES (?,?,?,'text','pdftotext',NULL,?)",
                (index, record, b"p"*32, stamp.isoformat()))
        def prepare():
            return PrepareCompanyFinancialAdmissions(collected, (supplier,), cutoff, read_document=bodies.__getitem__, check=lambda: None)
        WriteCompanyFinancialObservations(collected, (supplier,))
        assert prepare() == ()
        collected.run("INSERT INTO coverage VALUES ('sse','2026-10-01',?,?)", (cutoff.date().isoformat(), cutoff.isoformat()))
        assert prepare() == ()
        collected.run("INSERT INTO partitions VALUES ('sse','2026-10-01',?,2,2,2,1,?,'')",
            (cutoff.date().isoformat(), cutoff.isoformat()))
        collected.run("INSERT INTO disclosure_query_contracts VALUES ('sse','2026-10-01',?,'',30,'all_announcements')",
            (cutoff.date().isoformat(),))
        proof, = prepare()
        assert proof.report.parent_net_profit == -170 and proof.revision.confirmation.identity == "issuer-2"
        adopted_at = cutoff + timedelta(days=2)
        events = CompanyEventPolicyFixture()
        writer = SQLiteCompanyFactsIndex(tmp_path / "formal.sqlite3", event_policy=events, sqlite_policy=SQLitePolicyFixture(),
                                         adoption_clock=lambda: adopted_at)
        writer.initialize()
        receipts = CompanyFinancialAdmissionReceipts(proof, extraction_hash=writer.extraction_hash, published_at=cutoff)
        assert {receipt.source_key for receipt in receipts} == {"issuer-1", "issuer-2"}
        initial = CompileCompanyFacts(CompanyEvidenceInput(
            "600001", AT, AT.date() - timedelta(days=365), AT.date(), "fixture", (), True,
            (), None, (), False, (), False, (),
        ), events)
        fact = ApplyCompanyFinancialAdmission(initial, proof, cutoff)
        parent = writer.publish((fact,), {}, None, cutoff).identity
        commit = CompanyNormalizationCommit("9"*64, b"g"*32)
        writer.publish((), {}, parent, cutoff, receipts=receipts, normalization=commit)
        with SQLiteSession(writer.path, SQLiteConnectionOptions(read_only=True), sqlite_policy=SQLitePolicyFixture()) as formal:
            witness, = ReadCompanyEvidenceAdoptionWitnesses(formal)
            assert witness.published_at == adopted_at
            projected, = ProjectCompanyEvidenceAdoptions(formal, (fact,), writer.extraction_hash)
            assert projected.published_at == adopted_at
            assert ReadCompanyFinancialIssuerEvidence(collected, formal, proof.report, cutoff, writer.extraction_hash) is None
            assert ReadCompanyFinancialIssuerEvidence(collected, formal, proof.report, adopted_at, writer.extraction_hash) is not None
        for identity, original_stamp in ((1, AT), (2, ADMISSION_CUTOFF)):
            collected.run("UPDATE document_extractions SET extracted_at=? WHERE disclosure_id=?", (adopted_at.isoformat(), identity))
            assert prepare() == ()
            collected.run("UPDATE document_extractions SET extracted_at=? WHERE disclosure_id=?", (original_stamp.isoformat(), identity))
        collected.run("UPDATE coverage SET checked_at=?", (adopted_at.isoformat(),))
        assert prepare() == ()
        collected.run("UPDATE coverage SET checked_at=?", (cutoff.isoformat(),))
        for changed in (
            correction_body.replace("2026-012", "2026-011"), correction_body.replace("股东性质", "每股收益"),
            correction_body.replace("2026年10月29日", "2026年10月28日"),
            correction_body.replace("公司于", "本次还将基本每股收益由1.20元更正为-0.30元。公司于"),
        ):
            digest = hashlib.sha256(changed.encode()).digest()
            bodies[digest] = changed
            collected.run("UPDATE disclosures SET body_hash=? WHERE id=2", (digest,))
            assert prepare() == ()


@pytest.mark.parametrize("case", ("wrong_period_column", "wrong_day", "later_update", "no_update", "wrong_units", "issuer_mismatch"))
def test_admission_refuses_ambiguous_source_or_report(case):
    body = ORIGINAL_REPORT
    supplier = AdmissionObservation()
    if case == "wrong_period_column":
        supplier = AdmissionObservation(core=1.0)
    if case == "wrong_day":
        supplier = AdmissionObservation(notice_at=AT - timedelta(days=1))
    if case == "later_update":
        supplier = AdmissionObservation(updated_at=ADMISSION_CUTOFF)
    if case == "no_update":
        supplier = AdmissionObservation(updated_at=None)
    if case == "wrong_units":
        body = body.replace("单位：元 币种：人民币", "单位：万元 币种：人民币")
    if case == "issuer_mismatch":
        body = body.replace("证券代码：600001", "证券代码：600002")
    assert MatchCompanyFinancialOriginal(supplier, ReportDocument(body), ADMISSION_CUTOFF) is None


def test_latest_release_can_fill_partial_without_degrading_previous_complete_score_basis():
    supplier = AdmissionObservation()
    document = ReportDocument(ORIGINAL_REPORT)
    report = MatchCompanyFinancialOriginal(supplier, document, ADMISSION_CUTOFF)
    assert report is not None
    original = replace(document.disclosure, digest="a" * 64)
    revision = CompanyFinancialRevisionProof(original, REPORT_PERIOD, REPORT_PERIOD, ADMISSION_CUTOFF, supplier.record_hash, b"a" * 32)
    proof = CompanyFinancialAdmission(report, supplier, hashlib.sha256(ORIGINAL_REPORT.encode()).digest(), revision)
    old = replace(supplier.financial, report_date=date(2026, 6, 30), published_at=AT - timedelta(days=60), core_profit_growth_pct=2)
    evidence = CompanyEvidenceInput(
        "600001", AT, AT.date() - timedelta(days=365), AT.date(), "fixture", (), True,
        (old,), None, (), False, (), False, (),
    )
    prior = CompileCompanyFacts(evidence, CompanyEventPolicyFixture())
    assert prior.financial_state is CompanyDataState.COMPLETE
    admitted = ApplyCompanyFinancialAdmission(prior, proof, ADMISSION_CUTOFF)
    assert admitted.financial == old
    assert admitted.latest_financial == proof.report
    assert admitted.latest_financial.parent_net_profit == -170.0
    assert admitted.financial_state is CompanyDataState.PARTIAL
    assert admitted.risk_events == prior.risk_events
    assert ApplyCompanyFinancialAdmission(admitted, proof, ADMISSION_CUTOFF) is admitted
    conflicting = replace(admitted, latest_financial=replace(proof.report, parent_net_profit=100.0))
    assert ApplyCompanyFinancialAdmission(conflicting, proof, ADMISSION_CUTOFF) is conflicting


@pytest.mark.parametrize(("correction", "conflicts"), (
    ("关于撤销2026年第三季度报告的公告", True), ("关于2026年第三季度报告的勘误公告", True),
    ("关于撤回第三季度报告的公告", True), ("关于2026年三季报的更正公告", True),
    ("关于补正2026年度第三季度报告的公告", True), ("关于三季度报告的修正公告", True),
    ("关于撤销2025年三季报的公告", False), ("关于撤回半年度报告的公告", False),
    ("关于可转债转股价格修正的公告", False), ("关于调整2026年三季度报告披露时间的公告", False),
    ("关于更正2026年第三季度报告并调整披露时间的公告", True),
    ("关于调整披露时间并撤销2026年三季度报告的公告", True),
    ("向特定对象发行股票募集说明书（2026年三季报更新版）", False),
    ("撤回财务报表的公告", True), ("关于更正合并利润表的公告", True), ("关于更正现金流量表的公告", True),
    ("关于更正财 务信息的公告", True), ("关于更正2026年半年度财务报表的公告", False),
    ("关于更正2025年收购资产相关财务报表的公告", True), ("关于更正2025年合并利润表的公告", False),
    ("关于更正2025年度报告的公告", False), ("关于取消2026年第三季度报告业绩说明会的公告", False),
    ("关于调整2026年第三季度报告预约披露日期的公告", False),
))
def test_extraction_qualified_issuer_body_requires_closed_directory_and_no_correction(tmp_path, correction, conflicts):
    if conflicts:
        assert IsCompanyFinancialDirectoryEvidence(correction)
    supplier = AdmissionObservation()
    original = replace(ReportDocument(ORIGINAL_REPORT).disclosure, digest="a" * 64)
    body_hash = hashlib.sha256(ORIGINAL_REPORT.encode()).digest()
    revision = CompanyFinancialRevisionProof(original, REPORT_PERIOD, REPORT_PERIOD, ADMISSION_CUTOFF, supplier.record_hash, b"a" * 32)
    args = (original.source, original.identity, original.kind, original.title, AT.isoformat(), original.url, original.digest, body_hash)
    with SQLiteSession(tmp_path / "collection.sqlite3", sqlite_policy=SQLitePolicyFixture()) as collected:
        EnsureSQLiteSchema(collected, COMPANY_SOURCE_SCHEMA, allow_create=True, exact=True)
        collected.run("INSERT INTO disclosures VALUES (1,?,?,?,?,?,?,?,?,1,1)", args)
        collected.run("INSERT INTO disclosure_codes VALUES ('600001',1)")
        collected.run("INSERT INTO document_extractions VALUES (1,?,?,'text','pdftotext',NULL,?)", (original.digest, b"p" * 32, AT.isoformat()))

        def prepare(read_body=lambda digest: ORIGINAL_REPORT, *, revisions=()):
            return PrepareCompanyFinancialAdmissions(collected, (supplier,), ADMISSION_CUTOFF,
                read_document=read_body, check=lambda: None, revision_proofs=revisions)

        assert prepare() == ()
        collected.run("INSERT INTO coverage VALUES ('sse','2026-10-01',?,?)", (ADMISSION_CUTOFF.date().isoformat(), ADMISSION_CUTOFF.isoformat()))
        assert prepare() == ()
        assert prepare(revisions=(replace(revision, source_record_hash="b" * 64),)) == ()
        assert prepare(revisions=(replace(revision, checked_through=ADMISSION_CUTOFF - timedelta(hours=1)),)) == ()
        proof, = prepare(revisions=(revision,))
        assert proof.body_hash == body_hash
        valid, attempt = CompanyFinancialAdmissionReceipts(proof, extraction_hash=b"e" * 32, published_at=ADMISSION_CUTOFF)
        assert valid.record_hash == original.digest and valid.body_hash == body_hash
        assert attempt.policy_id.startswith(f"financial_issuer_original:{REPORT_PERIOD}:{supplier.record_hash}:")
        assert prepare(lambda digest: "wrong document", revisions=(revision,)) == ()

        collected.run("INSERT INTO disclosures VALUES (2,'cninfo','second','announcement',?,?,'','x',NULL,0,0)",
                      (correction, ADMISSION_CUTOFF.isoformat()))
        collected.run("INSERT INTO disclosure_codes VALUES ('600001',2)")
        assert prepare(revisions=(revision,)) == (() if conflicts else (proof,))
        assert ReadCompanyFinancialRevisionNotices(collected, proof.report, ADMISSION_CUTOFF + timedelta(days=1)) == (
            {("cninfo", "second")} if conflicts else set())


def test_published_issuer_receipt_traces_filled_value_at_official_time(tmp_path):
    supplier = AdmissionObservation(net_growth=None)
    document = ReportDocument(ORIGINAL_REPORT)
    original = replace(document.disclosure, source="sse", published_at=AT + timedelta(hours=16), digest="a" * 64)
    body_hash = hashlib.sha256(document.text.encode()).digest()
    financial = MatchCompanyFinancialOriginal(supplier, replace(document, disclosure=original), ADMISSION_CUTOFF)
    assert financial is not None and financial.core_profit_growth_pct == 34.0
    revision = CompanyFinancialRevisionProof(original, REPORT_PERIOD, REPORT_PERIOD, ADMISSION_CUTOFF, supplier.record_hash, b"a" * 32)
    proof = CompanyFinancialAdmission(financial, supplier, body_hash, revision)
    initial = CompileCompanyFacts(CompanyEvidenceInput(
        "600001", AT, AT.date() - timedelta(days=365), AT.date(), "fixture", (), True,
        (), None, (), False, (), False, (),
    ), CompanyEventPolicyFixture())
    previous = replace(financial, book_value_per_share=10.0, core_profit_growth_pct=None, net_profit_growth_pct=None)
    initial = replace(initial, financial=previous, financial_state=CompanyDataState.PARTIAL,
                      latest_financial=previous, published_at=original.published_at)
    admitted = ApplyCompanyFinancialAdmission(initial, proof, ADMISSION_CUTOFF)
    assert admitted.latest_financial.book_value_per_share == 10.0
    policy = SQLitePolicyFixture()
    events = CompanyEventPolicyFixture()
    writer = SQLiteCompanyFactsIndex(tmp_path / "formal.sqlite3", event_policy=events, sqlite_policy=policy,
                                     adoption_clock=lambda: ADMISSION_CUTOFF)
    writer.initialize()
    writer.publish((admitted,), {original.identity: original.source}, None, ADMISSION_CUTOFF, receipts=CompanyFinancialAdmissionReceipts(
        proof, extraction_hash=writer.extraction_hash, published_at=ADMISSION_CUTOFF,
    ), normalization=CompanyNormalizationCommit("9" * 64, b"g" * 32))
    raw_path = tmp_path / "collection.sqlite3"
    payload_hash = b"p" * 32
    with (
        SQLiteSession(raw_path, sqlite_policy=policy) as raw,
        SQLiteSession(writer.path, SQLiteConnectionOptions(read_only=True), sqlite_policy=policy) as formal,
    ):
        EnsureSQLiteSchema(raw, COMPANY_SOURCE_SCHEMA, allow_create=True, exact=True)
        raw.run("INSERT INTO disclosures VALUES (1,?,?,?,?,?,?,?,?,1,1)", (
            original.source, original.identity, original.kind, original.title, original.published_at.isoformat(),
            original.url, original.digest, body_hash,
        ))
        raw.run("INSERT INTO disclosure_codes VALUES ('600001',1)")
        raw.run("INSERT INTO document_extractions VALUES (1,?,?,'text','pdftotext',NULL,?)", (
            original.digest, payload_hash, original.published_at.isoformat(),
        ))
        assert ReadCompanyFinancialIssuerEvidence(raw, formal, financial, ADMISSION_CUTOFF, writer.extraction_hash) is None
        changed = replace(admitted.latest_financial, core_profit_growth_pct=35.0)
        reference, = ReadPublishedFinancialReferences(
            formal, (admitted.latest_financial, changed), ADMISSION_CUTOFF, writer.extraction_hash,
        )
        assert reference.report == admitted.latest_financial and reference.adopted_at == ADMISSION_CUTOFF
        assert reference.supplier_digest == supplier.record_hash and reference.original_digest == body_hash.hex()
        assert "core_profit_growth_pct" in reference.fields and "book_value_per_share" not in reference.fields
        assert not ReadPublishedFinancialReferences(
            formal, (admitted.latest_financial,), ADMISSION_CUTOFF - timedelta(seconds=1), writer.extraction_hash,
        )
        WriteCompanyFinancialObservations(raw, (supplier,))
        assert ReadCompanyFinancialIssuerEvidence(raw, formal, financial, AT + timedelta(hours=20), writer.extraction_hash) is None
        assert ReadCompanyFinancialIssuerEvidence(raw, formal, replace(financial, core_profit_growth_pct=35.0),
                                                   ADMISSION_CUTOFF, writer.extraction_hash) is None
        assert ReadCompanyFinancialIssuerEvidence(raw, formal, financial, ADMISSION_CUTOFF, b"x" * 32) is None
        raw.run("UPDATE disclosures SET body_retained=0")
        audit = AuditCompanyFields(formal, raw_path, raw=raw, observed_at=ADMISSION_CUTOFF)
        latest = audit["financial_sources"]["latest"]
        assert latest["official_fields"] == {"numeric": 2}
        assert {item["field"] for item in latest["official_evidence"]} == {"profit_growth_pct", "core_profit_growth_pct"}
        assert all(item["source"] == "sse" for item in latest["official_evidence"])
        assert latest["source_identity_unconfirmed_rows"] == 0 and latest["value_mismatch_rows"] == 0
        assert latest["reasons"] == {"official_value_unverified": 2}

    # The indexed audit must preserve the exact issuer evidence, including
    # a released body and the retained value outside this issuer's proof.
    before = raw_path.read_bytes(), writer.path.read_bytes()
    indexed = AuditCompanyPublication(
        raw_path, writer.path, now=ADMISSION_CUTOFF, deadline=time.monotonic() + 10, sqlite_policy=policy,
    )
    assert indexed["stable_read"] and indexed["field_audit"] == audit
    assert before == (raw_path.read_bytes(), writer.path.read_bytes())

    annotations = tmp_path / "annotations.json"
    annotation = {
        "code": financial.code, "report_date": str(financial.report_date), "disclosed_at": financial.published_at.isoformat(),
        "field": "core_profit_growth_pct", "reported_value": 34.0, "state": "numeric", "source_key": original.identity,
        "record_hash": original.digest, "pdf_sha256": payload_hash.hex(),
    }
    annotations.write_text(json.dumps({"rows": [annotation]}))
    result = AuditCompanyFinancialAdoption(raw_path, writer.path, annotations, observed_at=ADMISSION_CUTOFF,
                                          event_policy=events, sqlite_policy=policy, budget_seconds=30)
    assert result["status"] == "passed" and result["matched"] == 1
    annotations.write_text(json.dumps({"rows": [dict(annotation, report_date="2026-06-30")]}))
    wrong_period = AuditCompanyFinancialAdoption(raw_path, writer.path, annotations, observed_at=ADMISSION_CUTOFF,
                                                event_policy=events, sqlite_policy=policy, budget_seconds=30)
    assert wrong_period["status"] == "degraded" and wrong_period["matched"] == 0
