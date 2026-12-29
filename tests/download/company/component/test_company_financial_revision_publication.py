"""Exercise replacement of formally admitted issuer evidence through the normal local producer."""

from dataclasses import replace
from datetime import timedelta

import pytest

from tests.helpers.download.company.company_evidence import DocumentExtraction
from tests.helpers.download.company.company_financial_report import AT
from tests.helpers.download.company.financial_admission import ADMISSION_CUTOFF, ORIGINAL_REPORT, AdmissionObservation
from tests.helpers.download.company.normalized_round import FinancialPage
from tests.helpers.download.company.sync_runtime import BuildCompanyRuntime
from trader.download.domain.company_events import CompanyDataState
from trader.download.domain.company_evidence import (
    Disclosure,
    DisclosurePage,
    DisclosurePartition,
    StructuredCompanyQuery,
)
from trader.download.domain.company_sync import CompanySyncRoundScope
from trader.download.infra.company_financial_observations import WriteCompanyFinancialObservations
from trader.download.infra.company_financial_publication import (
    CompanyFinancialAdmissionNeedsReceipts,
    PrepareCompanyFinancialAdmissions,
    ReadCompanyFinancialIssuerEvidence,
)
from trader.infra.sqlite_connection import SQLiteSession

_BODY = ORIGINAL_REPORT.replace("证券代码：600001", "证券代码：600001  公告编号：2026-012").replace(
    "总资产（元）", "归属于上市公司股东的每股净资产（元/股）  9.00  8.00\n总资产（元）")
_SUPPORT = ("证券代码：600001  公告编号：2026-015\n公司于2026年10月29日披露了2026-012号《2026年第三季度报告》，"
    "在第二部分“股东信息”中对“股东性质”表述有误，现更正如下。更正前：境内。更正后：境外。除以上更正内容外，原公告其他内容不变。")


@pytest.mark.parametrize("conflict", ("withdrawal", "date_only_withdrawal", "shared_revision", "supplier"))
def test_original_needs_closed_market_queries_and_becomes_visible_only_at_adoption(tmp_path, monkeypatch, conflict):
    cutoff = ADMISSION_CUTOFF + timedelta(days=3)
    scope = CompanySyncRoundScope(("600001",), cutoff)
    report = replace(AdmissionObservation(growth=21), observed_at=cutoff)
    query = StructuredCompanyQuery("financial", cutoff.date() - timedelta(days=365), cutoff.date())
    title = "2026年第三季度报告"
    original = Disclosure("cninfo", "issuer-1", scope.codes, title, AT, "https://example.org/1", "1" * 64)
    runtime, reader, transport, physical = BuildCompanyRuntime(tmp_path)
    adopted = cutoff + timedelta(minutes=1)
    monkeypatch.setattr(runtime.facts, "_adoption_clock", lambda: adopted)

    def prepare():
        runtime.prepare_local(scope, check=lambda: None, cancel_requested=lambda: False,
                              eligible_codes=scope.codes, financial_query=query)
        return reader.read(scope.codes)[0]

    with transport:
        runtime.initialize(scope.codes, cutoff)
        runtime.normalized.accept(query, FinancialPage(report), scope.codes, cutoff)
        history = DisclosurePartition("sse", report.financial.report_date + timedelta(days=1), cutoff.date() - timedelta(days=1))
        current = DisclosurePartition("sse", cutoff.date(), cutoff.date())
        runtime.material.register_partition(history, cutoff)
        runtime.material.commit_page(history, DisclosurePage((original,), 1, False), cutoff)
        runtime.material.commit_document(original, DocumentExtraction(_BODY), AT)
        assert prepare().latest_financial is None
        runtime.material.register_partition(current, cutoff)
        runtime.material.commit_page(current, DisclosurePage((), 0, False), cutoff)
        first = prepare()
        assert first.financial_state is CompanyDataState.COMPLETE
        assert first.published_at == adopted and first.latest_financial.parent_net_profit == -170
        before = reader.read_field_counts(codes=scope.codes, as_of=cutoff).coverage
        current = reader.read_field_counts(codes=scope.codes, as_of=cutoff, scoring_as_of=adopted).coverage
        assert before.financial.unknown == 1 and not any(value for _, value in before.financial_fields)
        assert current.financial.verified == 1 and all(value == 1 for _, value in current.financial_fields)
        assert prepare() == first
        with SQLiteSession(runtime.material.path) as raw, SQLiteSession(runtime.facts.path) as formal:
            args = raw, formal, first.latest_financial
            assert ReadCompanyFinancialIssuerEvidence(*args, cutoff, runtime.facts.extraction_hash) is None
            assert ReadCompanyFinancialIssuerEvidence(*args, adopted, runtime.facts.extraction_hash) is not None
            raw.run("UPDATE partitions SET received_rows=0 WHERE expected_rows=1")
            def admissions():
                return PrepareCompanyFinancialAdmissions(raw, (report,), cutoff,
                    read_document=lambda _: _BODY, check=lambda: None)
            assert admissions() == ()
            raw.run("UPDATE partitions SET received_rows=1 WHERE expected_rows=1")
            admission, = admissions()
            assert not CompanyFinancialAdmissionNeedsReceipts(formal, admission, runtime.facts.extraction_hash)
            if conflict == "supplier":
                WriteCompanyFinancialObservations(raw, (AdmissionObservation(growth=22),))
                assert admissions() == ()
        if conflict == "shared_revision":
            runtime.material.register_disclosures((replace(original, identity="shared", title="关于撤销2026年三季报的公告",
                codes=("600001", "600002"), digest="4" * 64, published_at=ADMISSION_CUTOFF),))
        elif conflict != "supplier":
            runtime.material.register_disclosures((replace(original, identity="withdraw", title=f"关于撤回{title}的公告",
                digest="3" * 64, published_at=cutoff if conflict == "date_only_withdrawal" else ADMISSION_CUTOFF),))
        disputed = prepare()
        assert disputed.latest_financial.parent_net_profit is None
        assert any(reason.reason_code == "revision_pending" for reason in disputed.review_reasons)
        assert not physical


@pytest.mark.parametrize("replacement", ("same_id", "withdrawal", "second_original", "unspecified_withdrawal"))
def test_changed_issuer_inputs_get_current_receipts_and_disputed_values_leave_the_current_snapshot(tmp_path, monkeypatch, replacement):
    cutoff = ADMISSION_CUTOFF + timedelta(days=3)
    scope = CompanySyncRoundScope(("600001",), cutoff)
    report = replace(AdmissionObservation(growth=21), observed_at=cutoff)
    query = StructuredCompanyQuery("financial", cutoff.date() - timedelta(days=365), cutoff.date())
    title = "2026年第三季度报告"
    original = Disclosure("cninfo", "issuer-1", scope.codes, title, AT, "https://example.org/1", "1" * 64)
    support = Disclosure("cninfo", "issuer-2", scope.codes, title + "的更正公告", ADMISSION_CUTOFF, "https://example.org/2", "2" * 64)
    runtime, reader, transport, physical = BuildCompanyRuntime(tmp_path)
    monkeypatch.setattr(runtime.facts, "_adoption_clock", lambda: cutoff)

    def prepare():
        runtime.prepare_local(scope, check=lambda: None, cancel_requested=lambda: False, eligible_codes=scope.codes, financial_query=query)
        return reader.read(scope.codes)[0]

    def trace(financial):
        with SQLiteSession(runtime.material.path) as raw, SQLiteSession(runtime.facts.path) as formal:
            return ReadCompanyFinancialIssuerEvidence(raw, formal, financial, cutoff, runtime.facts.extraction_hash)

    with transport:
        runtime.initialize(scope.codes, cutoff)
        runtime.normalized.accept(query, FinancialPage(report), scope.codes, cutoff)
        window = DisclosurePartition("sse", report.financial.report_date + timedelta(days=1), cutoff.date())
        runtime.material.register_partition(window, cutoff)
        runtime.material.commit_page(window, DisclosurePage((support, original), 2, False), cutoff)
        runtime.material.commit_document(original, DocumentExtraction(_BODY), AT)
        runtime.material.commit_document(support, DocumentExtraction(_SUPPORT), ADMISSION_CUTOFF)
        first = prepare()
        assert first.financial_state is CompanyDataState.COMPLETE
        assert first.latest_financial.parent_net_profit == -170 and trace(first.latest_financial)

        current_original = replace(original, digest="3" * 64)
        current_support = replace(support, digest="4" * 64)
        runtime.material.register_disclosures((current_original, current_support))
        runtime.material.commit_document(current_original, DocumentExtraction(_BODY), AT)
        runtime.material.commit_document(current_support, DocumentExtraction(_SUPPORT), ADMISSION_CUTOFF)
        assert trace(first.latest_financial) is None
        unchanged = prepare()
        assert unchanged.financial == first.financial and unchanged.financial_state is CompanyDataState.COMPLETE
        assert trace(unchanged.financial)
        with SQLiteSession(runtime.facts.path) as formal:
            records = {row[0] for row in formal.run("""SELECT record_hash FROM company_input_receipt WHERE
                policy_id GLOB 'financial_issuer_original:*' OR policy_id GLOB 'financial_revision_support:*'""")}
        assert records == {original.digest, support.digest, current_original.digest, current_support.digest}
        assert prepare() == unchanged

        if replacement == "same_id":
            changed = replace(current_support, digest="5" * 64)
            runtime.material.register_disclosures((changed,))
            runtime.material.commit_document(changed, DocumentExtraction(_SUPPORT.replace("股东性质", "每股收益")), ADMISSION_CUTOFF)
        else:
            replacement_title = {"second_original": title, "withdrawal": f"关于撤回{title}的公告",
                                 "unspecified_withdrawal": "关于撤回财务报表的公告"}[replacement]
            changed = replace(support, identity=replacement, title=replacement_title, digest="6" * 64,
                published_at=ADMISSION_CUTOFF + timedelta(days=1))
            runtime.material.register_disclosures((changed,))
        assert trace(unchanged.financial) is None
        pending = prepare()
        assert pending.financial_state is CompanyDataState.PARTIAL
        assert pending.latest_financial.parent_net_profit is pending.latest_financial.core_net_profit is None
        assert ("financial", "revision_pending", original.identity) in {
            (reason.scope, reason.reason_code, reason.evidence_id) for reason in pending.review_reasons}
        assert prepare() == pending
        if replacement == "same_id":
            runtime.material.register_disclosures((current_support,))
            runtime.material.commit_document(current_support, DocumentExtraction(_SUPPORT), ADMISSION_CUTOFF)
            def interrupt_publish(*args, **kwargs):
                raise InterruptedError("fixture_staged_restoration")
            with monkeypatch.context() as patch:
                patch.setattr(runtime.facts, "publish", interrupt_publish)
                with pytest.raises(InterruptedError, match="fixture_staged_restoration"):
                    prepare()
            assert reader.read(scope.codes)[0] == pending
            restored = prepare()
            assert restored.financial == first.financial and restored.financial_state is CompanyDataState.COMPLETE
            assert trace(restored.financial)
            assert not any(reason.reason_code == "revision_pending" for reason in restored.review_reasons)
            assert prepare() == restored
        assert not physical
