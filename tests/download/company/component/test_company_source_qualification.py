"""Exercise source review against the same persisted inputs used by company sync."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import timedelta
from io import BytesIO
from pathlib import Path

import pytest
from openpyxl import Workbook, load_workbook

from scripts.download.company import company_field_coverage, company_source_qualification
from scripts.download.company.company_field_audit import AuditCompanyFields
from scripts.download.company.company_field_coverage import ReadCompanyFieldReport
from scripts.download.company.company_field_workbook import WriteCompanyFieldWorkbook
from scripts.download.company.company_pledge_register_audit import PledgeRegisterFiles
from scripts.download.company.company_source_qualification import (
    AuditCompanySourceQualification,
    ProjectCompanySourceQualification,
)
from scripts.download.company.company_stock_fields import StockFieldReport
from tests.helpers.download.company.company_evidence import DisclosureFixture, DocumentExtraction
from tests.helpers.download.company.company_financial_report import BODY
from tests.helpers.download.company.normalized_round import (
    FINANCIAL_CUTOFF,
    NOTICE_TIME,
    FinancialObservation,
    FinancialPage,
)
from tests.helpers.download.configuration import CompanyEventPolicyFixture
from tests.helpers.recommendation.configuration import CompanyScoringPolicyFixture
from tests.helpers.shared.configuration import SQLitePolicyFixture
from trader.download.domain.company_evidence import (
    CompanyLatestFinancialQuery,
    CompanyRatio,
    StructuredCompanyPage,
    StructuredCompanyQuery,
)
from trader.download.domain.company_source_records import CompanyFinancialSourceRecordHash
from trader.download.domain.company_sync import (
    CompanyFinancialRequestIdentity,
    CompanySyncFamily,
    CompanySyncPhasePlan,
    CompanySyncRoundScope,
)
from trader.download.infra.company_document_files import CompanyDocumentFiles
from trader.download.infra.company_facts_index import SQLiteCompanyFactsIndex
from trader.download.infra.company_facts_protocol import EncodeCompanyDate, EncodeCompanyTime
from trader.download.infra.company_financial_publication import (
    CompanyFinancialIssuerEvidence,
    CompanyFinancialSourceProof,
)
from trader.download.infra.company_material_index import SQLiteCompanyMaterialIndex
from trader.download.infra.company_normalized_index import SQLiteCompanyNormalizedIndex
from trader.download.infra.company_sync_inputs import SQLiteCompanySyncInputs
from trader.download.infra.company_sync_journal import SQLiteCompanySyncRoundJournal
from trader.download.infra.company_sync_runtime import (
    CompanySyncDatabases,
    CompanySyncPolicies,
    CompanySyncRuntime,
    CompanySyncSources,
)
from trader.infra.serialization.canonical_codec import CanonicalDigest
from trader.infra.settings.data_paths import DataPaths
from trader.infra.sqlite_connection import SQLiteConnectionOptions, SQLiteSession
from trader.recommendation.domain.market.research import LongResearchPolicy

_CODES = ("600001", "600002")


class _UnusedSource:
    def __getattr__(self, operation):
        raise AssertionError(f"unexpected_source_call:{operation}")


def _inputs(tmp_path: Path, *, latest: bool = False, observation=None, body: str = BODY):
    paths = DataPaths(tmp_path)
    paths.company_sources.parent.mkdir(parents=True)
    sqlite_policy = SQLitePolicyFixture()
    policy = CompanyEventPolicyFixture()
    facts = SQLiteCompanyFactsIndex(paths.company, event_policy=policy, sqlite_policy=sqlite_policy)
    documents = CompanyDocumentFiles(
        paths.company_documents, max_text_characters=100_000, max_bytes=1_000_000, reserve_bytes=1,
    )
    material = SQLiteCompanyMaterialIndex(
        paths.company_sources,
        facts=facts,
        documents=documents,
        event_policy=policy,
        sqlite_policy=sqlite_policy,
    )
    normalized = SQLiteCompanyNormalizedIndex(
        paths.company_sources,
        facts,
        event_policy=policy,
        sqlite_policy=sqlite_policy,
        clean_material=lambda: None,
    )
    journal = SQLiteCompanySyncRoundJournal(
        paths.company_sync, sqlite_policy=sqlite_policy, publication_identity=lambda: "",
    )
    inputs = SQLiteCompanySyncInputs(paths.company_sources, sqlite_policy=sqlite_policy)
    source = _UnusedSource()
    runtime = CompanySyncRuntime(
        CompanySyncDatabases(normalized, facts, material, journal, inputs),
        sources=CompanySyncSources(
            financial=source, ratio=source, annual=source, official=source, read_document=documents.read,
        ),
        policies=CompanySyncPolicies(event_policy=policy, sqlite_policy=sqlite_policy),
    )
    runtime.initialize(_CODES, FINANCIAL_CUTOFF)
    scope = CompanySyncRoundScope(_CODES, FINANCIAL_CUTOFF)
    today = FINANCIAL_CUTOFF.date()
    oldest = today - timedelta(days=365)
    financial = CompanyLatestFinancialQuery("financial", oldest, today) if latest else StructuredCompanyQuery("financial", oldest, today)
    pledge = StructuredCompanyQuery("pledge", oldest, today)
    unlock = StructuredCompanyQuery("unlock", today, today + timedelta(days=policy.unlock_days))
    source_plans = {
        CompanySyncFamily.FINANCIAL: CompanyFinancialRequestIdentity(financial, "observations"),
        CompanySyncFamily.PLEDGE: CanonicalDigest(pledge),
        CompanySyncFamily.UNLOCK: CanonicalDigest(unlock),
    }
    journal.begin(scope, tuple(
        CompanySyncPhasePlan(family, source_plans.get(family, CanonicalDigest(family.value)))
        for family in scope.families
    ), max_source_calls=12)
    normalized.accept(
        financial, FinancialPage(observation if observation is not None else FinancialObservation(eps=None),
                                 FinancialObservation(code=_CODES[1], parent=-100.0)), _CODES, FINANCIAL_CUTOFF,
    )
    pledge_day = today - timedelta(days=1)
    inputs.freeze_pledge_day(scope.identity, pledge_day, FINANCIAL_CUTOFF)
    inputs.accept_ratios(
        scope.identity,
        StructuredCompanyQuery("pledge", pledge_day, pledge_day),
        StructuredCompanyPage("pledge", 1, 1, 1, ratios=(CompanyRatio(_CODES[0], pledge_day, 15.0),)),
        FINANCIAL_CUTOFF,
    )
    inputs.accept_ratios(
        scope.identity,
        unlock,
        StructuredCompanyPage("unlock", 1, 1, 1, ratios=(CompanyRatio(_CODES[1], today + timedelta(days=1), 1.5),)),
        FINANCIAL_CUTOFF,
    )
    original = DisclosureFixture("original", "2026年第三季度报告", when=NOTICE_TIME)
    unrelated = DisclosureFixture("other-period", "2025年第三季度报告", when=NOTICE_TIME)
    notice = DisclosureFixture("notice", "2026年第三季度报告提示性公告", when=NOTICE_TIME)
    revision = DisclosureFixture("revision", "关于2026年第三季度报告的更正", when=NOTICE_TIME + timedelta(days=2))
    material.register_disclosures((original, unrelated, notice, revision))
    material.commit_document(original, DocumentExtraction(body), FINANCIAL_CUTOFF)
    return paths, documents, policy.unlock_days


def _audit(paths, documents, unlock_days, *, stock_fields=None):
    report = AuditCompanySourceQualification(
        paths,
        documents=documents,
        sqlite_policy=SQLitePolicyFixture(),
        policy=LongResearchPolicy(
            550, 10.0, 50.0, 1.0, 8.0, 2.0, 10.0, 2.5, -10.0, -20.0, -20.0,
            (10.0, 20.0, 35.0), (1.0, 5.0, 10.0),
        ),
        unlock_days=unlock_days,
        deadline=10.0,
        monotonic=lambda: 0.0,
        stock_fields=stock_fields,
    )
    assert report["status"] == "degraded"
    return ProjectCompanySourceQualification(report["summary"]["source_qualification_audit"])


@pytest.mark.parametrize("latest", (False, True))
def test_field_workbook_uses_frozen_population_and_keeps_formal_and_source_separate(tmp_path, latest):
    paths, _, _ = _inputs(tmp_path, latest=latest)
    databases = (paths.company_sync, paths.company_sources, paths.company)
    before = [path.read_bytes() for path in databases]
    report = ReadCompanyFieldReport(paths, FINANCIAL_CUTOFF)
    assert report.population == 2
    assert report.missing_financial == ((_CODES[0], ("每股收益（EPS）",)),)
    assert next(m.present for m in report.metrics if m.category == "D25正式读取") == 0
    assert [m.present for m in report.metrics if m.category == "公告来源"] == [1, 1]
    with BytesIO() as stream:
        WriteCompanyFieldWorkbook(stream, report)
        stream.seek(0)
        book = load_workbook(stream, read_only=True)
        try:
            coverage = list(book["来源与正式覆盖"].values)
            assert coverage[0][5:7] == ("有值或满足比例", "无值或未满足比例")
            supplier = [row for row in coverage if row[0] == "最新财务来源"]
            formal = [row for row in coverage if row[0] == "正式最新披露财报"]
            assert [row[1] for row in formal] == [row[1] for row in supplier[:8]]
            assert supplier[0][1:7] == ("每股收益（EPS）", 1, 1, 2, 0.5, 0.5)
            assert supplier[1][1:7] == ("每股净资产（BPS）", 2, 0, 2, 1, 0)
            assert formal[1][1:7] == ("每股净资产（BPS）", 0, 2, 2, 0, 1)
            assert next(row[5:7] for row in coverage if row[0] == "D25正式读取") == (0, 1)
            assert [row[1] for row in coverage if row[0] == "正式至少部分覆盖"] == [
                "财报八项", "质押比例", "未来解禁窗口", "年度公告风险窗口",
            ]
            contract = next(row for row in book["事件字段适用范围"].values if row[0] == "合同金额")
            assert contract[1] == 0 and contract[7] is None
            assert book["正式库全部物理列"].max_row == len(report.columns) + 1
            assert book["事件与待核原因"].max_row == len(report.field_reasons) + 1
            comparisons = list(book["财务逐期核对"].values)[1:]
            assert sum(row[11] for row in comparisons) == 2 * 8 * report.population
            assert {row[6] for row in comparisons} == {"正式报告缺失"}
        finally:
            book.close()
    assert before == [path.read_bytes() for path in databases]


def test_field_report_separates_report_receipt_from_each_completion_and_other_periods(tmp_path, monkeypatch):
    observation = FinancialObservation(eps=None)
    paths, _, _ = _inputs(tmp_path, observation=observation)
    source = observation.financial
    stamp = EncodeCompanyTime(source.published_at)
    with SQLiteSession(paths.company, sqlite_policy=SQLitePolicyFixture()) as formal:
        formal.run("UPDATE company_facts SET report_date=?,disclosed_at=?,finance_state=1,eps=1 WHERE code=?",
                   (EncodeCompanyDate(source.report_date - timedelta(days=92)), stamp, source.code))
        formal.run("""INSERT INTO company_latest_financial(code,report_date,disclosed_at,eps,revenue_growth_pct,roe_pct)
                      VALUES(?,?,?,0,2,5)""", (source.code, EncodeCompanyDate(source.report_date), stamp))
        for i, (state, applicable) in enumerate((
            ("present_unverified", 1), ("verification_required", 1), ("verification_required", 1), ("not_applicable", 0),
        )):
            formal.run("INSERT INTO company_field_result VALUES(?,?,'planned_pct',?,?,?)",
                       (source.code, str(i), state, applicable, "test_reason"))

    def receipt(raw, formal, report, observed_at, extraction_hash):
        assert raw.run("PRAGMA query_only").require_one()[0] == 1
        assert formal.run("PRAGMA query_only").require_one()[0] == 1
        assert raw.run("SELECT COUNT(*) FROM sqlite_stat1 WHERE tbl='disclosure_codes'").require_one()[0] > 0
        if report.report_date != source.report_date:
            return None
        proof = CompanyFinancialSourceProof("basic_eps", 0.0, "numeric", ("original",))
        return CompanyFinancialIssuerEvidence(source, "sse", (proof,))

    monkeypatch.setattr(company_field_coverage, "ReadCompanyFinancialIssuerEvidence", receipt)
    report = ReadCompanyFieldReport(paths, FINANCIAL_CUTOFF)
    groups = [g.category for g in report.financial_coverage if source.code in g.sample_codes]
    retained = [g for g in groups if g.purpose == "保留财报"]
    assert len(retained) == 8 and {g.comparison for g in retained} == {"正式报告较旧"}
    latest = {g.field: g for g in groups if g.purpose == "最新财报"}
    assert {g.issuer_receipt for g in latest.values()} == {"回执来源报与本轮相同"}
    assert latest["每股收益（EPS）"].field_evidence == "原件已补证"
    assert latest["每股收益（EPS）"].comparison == "仅正式有值"
    assert latest["每股净资产（BPS）"].field_evidence == "正式缺值"
    assert latest["每股净资产（BPS）"].comparison == "仅供应商有值"
    assert latest["营业收入同比"].field_evidence == "原件未证实该值"
    assert latest["营业收入同比"].comparison == "数值冲突"
    assert latest["净资产收益率（ROE）"].field_evidence == "与回执来源同值"
    event = next(item for item in report.events if item.field == "计划减持比例")
    assert (event.applicable, event.present, event.verified, event.with_missing_event) == (1, 1, 0, 1)
    assert {r.state: (r.records, r.stocks) for r in report.field_reasons if r.field == event.field} == {
        "present_unverified": (1, 1), "verification_required": (2, 1), "not_applicable": (1, 1),
    }


def test_field_report_rejects_a_live_commit_during_the_snapshot_audit(tmp_path, monkeypatch):
    paths, _, _ = _inputs(tmp_path)
    compare = company_field_coverage.ReadCompanyFinancialObservations

    def advance_source(snapshot, codes):
        with SQLiteSession(paths.company_sources, sqlite_policy=SQLitePolicyFixture()) as writer:
            writer.run("UPDATE company_ratio_observation SET ratio=25 WHERE component='pledge'")
        assert snapshot.run("SELECT ratio FROM company_ratio_observation WHERE component='pledge'").require_one()[0] == 15
        return compare(snapshot, codes)

    monkeypatch.setattr(company_field_coverage, "ReadCompanyFinancialObservations", advance_source)
    with pytest.raises(ValueError, match="读取期间公司库发生提交"):
        ReadCompanyFieldReport(paths, FINANCIAL_CUTOFF)


def test_field_report_requires_a_verified_source_proof_before_marking_financial_not_applicable(tmp_path, monkeypatch):
    paths, _, _ = _inputs(tmp_path)
    source = FinancialObservation(eps=None).financial
    stamp = EncodeCompanyTime(source.published_at)
    period = EncodeCompanyDate(source.report_date)
    with SQLiteSession(paths.company, sqlite_policy=SQLitePolicyFixture()) as formal:
        formal.run("UPDATE company_facts SET report_date=?,disclosed_at=?,finance_state=1 WHERE code=?",
                   (period, stamp, source.code))
        formal.run("INSERT INTO company_latest_financial(code,report_date,disclosed_at) VALUES(?,?,?)",
                   (source.code, period, stamp))
        formal.run("""INSERT INTO company_input_receipt VALUES('sse','other',?,'other',?,NULL,?,
                      'field_attempted','financial_source:stale:basic_eps:not_applicable')""",
                   (source.code, bytes(32), stamp))

    def eps_status():
        report = ReadCompanyFieldReport(paths, FINANCIAL_CUTOFF)
        return {g.category.field_evidence for g in report.financial_coverage
                if source.code in g.sample_codes and g.category.field == "每股收益（EPS）"}

    assert eps_status() == {"正式缺值"}

    def proof(raw, formal, supplier, report, observed_at):
        assert supplier == source and report.code == source.code and report.report_date == source.report_date
        return (CompanyFinancialSourceProof("basic_eps", None, "not_applicable", ("original",)),)

    monkeypatch.setattr(company_field_coverage, "ReadCompanyFinancialSourceProofs", proof)
    assert eps_status() == {"原件字段回执 not_applicable"}
    issuer = CompanyFinancialIssuerEvidence(source, "sse", ())
    monkeypatch.setattr(company_field_coverage, "ReadCompanyFinancialIssuerEvidence", lambda *args: issuer)
    assert eps_status() == {"原件字段回执 not_applicable"}
    issuer = replace(issuer, supplier_report=replace(source, basic_eps=1.0))
    assert eps_status() == {"正式缺值"}


@pytest.mark.parametrize(("change", "expected"), (
    ({}, "同口径分母在披露精度下一致"),
    ({"TOTAL_SHARES": 22222}, "A股股本与发行人总股本口径不一致或缺值"),
    ({"TOTAL_SHARES": 19949, "TOTAL_A_SHARES": 19949}, "同日股本与中登A股分母不一致"),
    ({"NOTICE_DATE": FINANCIAL_CUTOFF.date().isoformat()}, "披露日或公告标识不足以证明截止时已披露"),
    ({"SECUCODE": "600001.SZ"}, "证券身份或有效状态未核实"),
))
def test_pledge_workbook_checks_precision_basis_identity_and_cutoff_without_admission(tmp_path, change, expected):
    paths, _, _ = _inputs(tmp_path)
    files = PledgeRegisterFiles(tmp_path / "weekly.xlsx", tmp_path / "equity.json")
    day = FINANCIAL_CUTOFF.date() - timedelta(days=1)
    book = Workbook()
    sheet = book.active
    sheet.title = "股票质押信息"
    sheet.append(("单一股票质押比例(中国结算每周公布)",))
    sheet.append(())
    sheet.append((None, "统计日期", "证券代码", "证券简称", "质押笔数(笔)", "无限售股份质押数量(万)",
                  "有限售股份质押数量(万)", "A股总股本(万)", "质押比例（%）"))
    sheet.append((None, day.strftime("%Y%m%d"), _CODES[0], "测试", "2", "0.30", "0.00", "2.00", "15.00"))
    book.save(files.register)
    book.close()
    # 20,043 shares rounds to 2.00 万股. The two reported pledge balances have only hundred-share precision.
    capital = {"SECURITY_CODE": _CODES[0], "SECUCODE": "600001.SH", "END_DATE": day.isoformat(),
        "NOTICE_DATE": day.isoformat(), "INFO_CODE": "AN20261001001", "IS_USE": "1",
        "TOTAL_SHARES": 20043, "TOTAL_A_SHARES": 20043} | change
    payload = {"success": True, "result": {"pages": 1, "count": 1, "data": [capital]}}
    files.capital.write_text(json.dumps(payload))
    databases = (paths.company_sync, paths.company_sources, paths.company)
    before = [path.read_bytes() for path in databases]
    report = ReadCompanyFieldReport(paths, FINANCIAL_CUTOFF, files)
    audit = report.pledge_register
    assert audit.matching_ratios == audit.observed_stocks == 1
    assert audit.rows[0].result == expected
    assert audit.matching_denominators == int(not change)
    assert next(m.present for m in report.metrics if m.field == "质押比例" and m.category == "正式完整核验") == 0
    with BytesIO() as stream:
        WriteCompanyFieldWorkbook(stream, report)
        stream.seek(0)
        result = load_workbook(stream, read_only=True)
        try:
            assert list(result["质押原件核对"].values)[1][-1] == expected
        finally:
            result.close()
    capital["END_DATE"] = FINANCIAL_CUTOFF.date().isoformat()
    files.capital.write_text(json.dumps(payload))
    with pytest.raises(ValueError, match="股本样本生效日期"):
        ReadCompanyFieldReport(paths, FINANCIAL_CUTOFF, files)
    assert [path.read_bytes() for path in databases] == before


@pytest.mark.parametrize("latest", (False, True))
def test_source_qualification_reads_original_candidates_without_admitting_observations(tmp_path, latest):
    paths, documents, unlock_days = _inputs(tmp_path, latest=latest)
    databases = (paths.company, paths.company_sync, paths.company_sources)
    before = [path.read_bytes() for path in databases]
    audit = _audit(paths, documents, unlock_days)
    assert audit["round_active"]
    if latest:
        assert audit["financial"]["pages"]["market_prefix"] == {
            "read_pages": 1, "declared_pages": 1, "read_rows": 2, "declared_rows": 2, "exact_issuer_count": 0,
        }
    assert audit["network_requests"] == audit["source_data_writes"] == 0
    assert audit["source_admission_verified"] is audit["production_adopted"] is False
    assert audit["financial"]["latest_incomplete_stocks"] == 1
    assert audit["financial"]["sample"]["loss_only"] == [_CODES[1]]
    first = audit["financial"]["review"][0]
    assert first["missing_fields"] == ["basic_eps"]
    original, = first["original_candidates"]
    assert original["source_key"] == "original" and original["body_status"] == "exact_retained_text"
    assert original["source_null_numeric_fields"] == ["basic_eps"]
    assert "roe_pct" in original["conflicting_fields"]
    assert [row["source_key"] for row in first["revision_candidates"]] == ["revision"]
    assert audit["pledge"]["pages"]["closed"] is audit["unlock"]["pages"]["closed"] is True
    assert audit["pledge"]["without_observation"] == audit["unlock"]["without_observation"] == 1
    assert audit["financial"]["published_complete_stocks"] == audit["pledge"]["published_complete_stocks"] == audit["unlock"]["published_complete_stocks"] == 0
    assert audit["unlock"]["sample_observations"][0]["entries"] == [
        {"date": (FINANCIAL_CUTOFF.date() + timedelta(days=1)).isoformat(), "ratio_pct": 1.5}
    ]
    assert "same_basis_total_shares" in audit["pledge"]["required_evidence"]
    assert "market_and_window_coverage" in audit["unlock"]["required_evidence"]
    assert [path.read_bytes() for path in databases] == before


def test_field_report_excludes_later_disclosures_and_keeps_directory_only_separate(tmp_path):
    paths, _, _ = _inputs(tmp_path)
    with SQLiteSession(paths.company_sources, sqlite_policy=SQLitePolicyFixture()) as source:
        source.run("UPDATE disclosures SET published_at=? WHERE body_retained=1",
                   ((FINANCIAL_CUTOFF + timedelta(seconds=1)).isoformat(),))
    report = ReadCompanyFieldReport(paths, FINANCIAL_CUTOFF + timedelta(days=1))
    assert [m.present for m in report.metrics if m.category == "公告来源"] == [1, 0]


def test_field_report_counts_a_conflicting_issuer_once_only_after_its_new_receipt(tmp_path):
    paths, _, _ = _inputs(tmp_path)
    policy = CompanyEventPolicyFixture()
    options = SQLitePolicyFixture()
    facts = SQLiteCompanyFactsIndex(paths.company, event_policy=policy, sqlite_policy=options)
    normalized = SQLiteCompanyNormalizedIndex(paths.company_sources, facts, event_policy=policy, sqlite_policy=options,
                                               clean_material=lambda: None)
    for day in (0, 1):
        cutoff = FINANCIAL_CUTOFF + timedelta(days=day)
        query = StructuredCompanyQuery("financial", cutoff.date() - timedelta(days=365), cutoff.date())
        if day:
            revision = FinancialObservation(eps=None, cutoff=cutoff, update_delay=timedelta(days=1))
            normalized.accept(query, FinancialPage(revision), _CODES, cutoff)
        assert normalized.publish_financial_scoring(query, _CODES, cutoff, eligible_codes=_CODES, available_at=cutoff)
    for day in (0, 1):
        report = ReadCompanyFieldReport(paths, FINANCIAL_CUTOFF + timedelta(days=day))
        assert next(m.present for m in report.metrics if m.category == "D25正式读取") == 2 - day
        assert next(m.present for m in report.metrics if m.category == "D25财报冲突") == day
        assert sum(g.stocks for g in report.financial_coverage if g.category.purpose == "最新财报"
                   and g.category.field == "每股净资产（BPS）" and g.category.source_status == "同期多修订") == day


@pytest.mark.parametrize(("amount", "published", "profit_conflicts"), (
    (2.000000001, "2.00", {"core_net_profit"}),
    (100000000000000.02, "100000000000000.01", {"core_net_profit"}),
    (2.0, "2.00", set()),
))
def test_source_qualification_respects_display_precision_without_hiding_profit_conflicts(tmp_path, amount, published, profit_conflicts):
    source = FinancialObservation(eps=None)
    report = replace(source.financial, revenue_growth_pct=21.0049, core_profit_growth_pct=34.005,
                     roe_pct=-0.0049, core_net_profit=amount)
    digest = CompanyFinancialSourceRecordHash(
        report, source.source_security_identity, source.source_notice_at, source.source_updated_at, source.currency,
    )
    body = BODY.replace("2.00  34.00%", f"{published}  34.00%")
    inputs = _inputs(tmp_path, observation=replace(source, financial=report, record_hash=digest), body=body)
    original, = _audit(*inputs)["financial"]["review"][0]["original_candidates"]
    assert {"revenue_growth_pct", "roe_pct"} <= set(original["compared_fields"])
    assert set(original["conflicting_fields"]) == {"core_profit_growth_pct"} | profit_conflicts
    assert original["source_null_numeric_fields"] == ["basic_eps"]


def test_source_qualification_refuses_uncheckpointed_inputs(tmp_path):
    paths, documents, unlock_days = _inputs(tmp_path)
    paths.company_sources.with_name("company_sources.sqlite3-wal").write_bytes(b"pending transaction")
    with pytest.raises(ValueError, match="company_source_qualification_uncheckpointed_database"):
        _audit(paths, documents, unlock_days)


def test_stock_fields_keeps_supplier_nulls_and_readable_scoring_separate(tmp_path, monkeypatch):
    paths, documents, unlock_days = _inputs(tmp_path)
    policy = CompanyEventPolicyFixture()
    options = SQLitePolicyFixture()
    facts = SQLiteCompanyFactsIndex(paths.company, event_policy=policy, sqlite_policy=options)
    normalized = SQLiteCompanyNormalizedIndex(paths.company_sources, facts, event_policy=policy, sqlite_policy=options,
                                               clean_material=lambda: None)
    visible_at = FINANCIAL_CUTOFF + timedelta(minutes=15)
    query = StructuredCompanyQuery("financial", FINANCIAL_CUTOFF.date() - timedelta(days=365), FINANCIAL_CUTOFF.date())
    assert normalized.publish_financial_scoring(query, _CODES, FINANCIAL_CUTOFF, eligible_codes=_CODES, available_at=visible_at)
    details = StockFieldReport(tmp_path / "stocks.json", visible_at, CompanyScoringPolicyFixture(events=policy))
    build_report = company_source_qualification.BuildStockFieldReport

    def advance_live_writer(*args, **kwargs):
        with SQLiteSession(paths.company_sources, sqlite_policy=options) as sources:
            sources.run("UPDATE company_ratio_observation SET ratio=25 WHERE component='pledge'")
        return build_report(*args, **kwargs)

    monkeypatch.setattr(company_source_qualification, "BuildStockFieldReport", advance_live_writer)
    result = _audit(paths, documents, unlock_days, stock_fields=details)
    assert result["stock_field_rows"] == 2
    report = json.loads(details.output.read_text())
    assert report["reader_at_source_cutoff"] == 0
    assert report["reader_at_audit"] == 2
    assert report["decision_or_seat_effect"] == "unmeasured"
    one, two = report["stocks"]
    assert one["latest_in_supplier_batch"]["source_null_fields"] == ["basic_eps"]
    assert one["formal"]["latest_financial"] is None
    assert one["financial_field_comparison"]["source_null"] == ["basic_eps"]
    assert len(one["financial_field_comparison"]["formal_report_missing"]) == 8
    assert one["reader_matches_source_record"] is True
    assert one["d25_reader_at_audit"]["available_at"] == visible_at.isoformat()
    assert one["source_pledges"] and not two["source_pledges"]
    assert one["source_pledges"][0]["ratio_pct"] == 15.0
    assert report["source_windows"]["pledge"]["through"] == one["source_pledges"][0]["date"]
    assert not one["source_unlocks"] and two["source_unlocks"]
    with pytest.raises(FileExistsError):
        _audit(paths, documents, unlock_days, stock_fields=details)


def test_audit_reads_closed_round_and_reobserved_unchanged_source_content(tmp_path):
    paths, documents, unlock_days = _inputs(tmp_path, latest=True)
    policy = SQLitePolicyFixture()
    with SQLiteSession(paths.company_sync, sqlite_policy=policy) as journal:
        journal.run("UPDATE company_sync_round SET active=0")
    with SQLiteSession(paths.company_sources, sqlite_policy=policy) as inputs:
        inputs.run("UPDATE company_financial_observation SET observed_at=?", ((FINANCIAL_CUTOFF - timedelta(hours=1)).isoformat(),))
    audit = _audit(paths, documents, unlock_days)
    assert not audit["round_active"]
    assert audit["financial"]["pages"]["closed"] and audit["financial"]["observed_stocks"] == 2


def test_field_audit_compares_source_observations_without_certifying_ratio_coverage(tmp_path):
    paths, _, _ = _inputs(tmp_path)
    policy = SQLitePolicyFixture()
    pledge_day = FINANCIAL_CUTOFF.date() - timedelta(days=1)
    unlock_day = FINANCIAL_CUTOFF.date() + timedelta(days=1)
    with (
        SQLiteSession(paths.company_sources, sqlite_policy=policy) as sources,
        SQLiteSession(paths.company, sqlite_policy=policy) as formal,
    ):
        sources.run("INSERT INTO company_ratio_observation VALUES(?,?,?,?,?)",
            ("prior-scope", "pledge", _CODES[0], pledge_day.isoformat(), 15.0))
        sources.run("UPDATE company_ratio_observation SET ratio=1.503 WHERE component='unlock'")
        formal.run("UPDATE company_facts SET pledge_pct=15.0,pledge_date=? WHERE code=?",
            (EncodeCompanyDate(pledge_day), _CODES[0]))
        formal.run("UPDATE company_facts SET pledge_pct=0,pledge_date=?,unlock_state=1 WHERE code=?",
            (EncodeCompanyDate(pledge_day), _CODES[1]))
        formal.run("INSERT INTO company_unlock VALUES(?,?,?)", (_CODES[1], EncodeCompanyDate(unlock_day), 1.5))
    options = SQLiteConnectionOptions(read_only=True)
    with (
        SQLiteSession(paths.company_sources, options, sqlite_policy=policy) as sources,
        SQLiteSession(paths.company, options, sqlite_policy=policy) as formal,
    ):
        audit = AuditCompanyFields(formal, paths.company_sources, raw=sources, observed_at=FINANCIAL_CUTOFF)
    agreement = audit["source_agreement"]
    assert (agreement["pledge_rows"], agreement["pledge_observation_matches"], agreement["pledge_without_matching_observation"]) == (2, 1, 1)
    assert (agreement["unlock_rows"], agreement["unlock_observation_matches"], agreement["unlock_without_matching_observation"]) == (1, 0, 1)
    assert "company_field_integrity_failed" not in audit["findings"]
