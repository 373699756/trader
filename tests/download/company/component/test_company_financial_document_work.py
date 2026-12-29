from dataclasses import replace
from datetime import date, timedelta

import pytest

from tests.helpers.download.company.announcement_material import CommitAnnouncement
from tests.helpers.download.company.normalized_round import FinancialObservation, FinancialPage
from tests.helpers.download.company.sync_runtime import BuildCompanyRuntime
from tests.helpers.download.company.sync_scope import SYNC_SCOPE
from tests.helpers.download.configuration import CompanySyncConfigurationFixture
from tests.helpers.shared.configuration import SQLitePolicyFixture
from trader.download.application.company_sync import RunCompanySyncRound
from trader.download.domain.company_evidence import (
    BuildCompanyDocumentPolicies,
    CompanyDocumentExtraction,
    CompanyFinancial,
    CompanySourceFailure,
    Disclosure,
    DisclosurePage,
    StructuredCompanyQuery,
)
from trader.download.domain.company_source_records import (
    CompanyFinancialMissingField,
    CompanyFinancialSourceObservation,
    CompanyFinancialSourceRecordHash,
)
from trader.download.domain.company_sync import CompanySyncBudget, CompanySyncFamily
from trader.download.infra.company_facts_index import CompanyInputReceipt, ReadCompanyPublicationIdentity
from trader.download.infra.company_field_publication import CompanyFieldProofRulesHash
from trader.download.infra.company_financial_document_work import (
    CompanyFinancialDirectoryLookup,
    CompanyFinancialDocumentWork,
)
from trader.download.infra.company_sync_producers import CompanyAnnouncementProducer
from trader.infra.sqlite_connection import SQLiteSession


def _observation(code, missing=True):
    published = SYNC_SCOPE.cutoff - timedelta(days=20)
    report = CompanyFinancial(code, date(2026, 9, 30), published, None if missing else 1, 2, 3, 4, 5, 6, 7, 8)
    key = f"{code}.SH"
    return CompanyFinancialSourceObservation(report, key, published, published, SYNC_SCOPE.cutoff, "CNY",
        CompanyFinancialSourceRecordHash(report, key, published, published, "CNY"),
        (CompanyFinancialMissingField("basic_eps"),) if missing else ())


def _document(key, title, code="600001", days=20):
    return Disclosure("cninfo", key, (code,), title, SYNC_SCOPE.cutoff - timedelta(days=days),
                      f"https://static.cninfo.com.cn/{key}.PDF", (key * 64)[:64])


def test_lagging_supplier_batch_does_not_reopen_a_superseded_period_without_independent_use(tmp_path):
    runtime, _, _, physical = BuildCompanyRuntime(tmp_path)
    first = SYNC_SCOPE
    runtime.initialize(first.codes, first.cutoff)
    query = StructuredCompanyQuery("financial", first.cutoff.date() - timedelta(days=365), first.cutoff.date())
    current = FinancialObservation(at=first.cutoff - timedelta(days=20), cutoff=first.cutoff)
    runtime.normalized.accept(query, FinancialPage(current), first.codes, first.cutoff)
    runtime.normalized.normalize(query, first.codes, first.cutoff)
    runtime.normalized.publish_normalized(query, first.codes, first.cutoff)
    scope = replace(first, cutoff=first.cutoff + timedelta(days=1))
    later = StructuredCompanyQuery("financial", scope.cutoff.date() - timedelta(days=365), scope.cutoff.date())
    original = _document("a", "2026年半年度报告", days=85)
    old = FinancialObservation(at=original.published_at, period=date(2026, 6, 30), cutoff=scope.cutoff, eps=None)
    runtime.normalized.accept(later, FinancialPage(old), scope.codes, scope.cutoff)
    reports = runtime.normalized.latest_financial_observations(later, scope.codes, scope.cutoff)
    assert reports == (old,)
    work = CompanyFinancialDocumentWork(lambda: reports, scope.codes, scope, ())
    config = CompanySyncConfigurationFixture()
    producer = CompanyAnnouncementProducer(runtime.inputs, runtime.material, runtime._official_source, scope,
        sqlite_policy=SQLitePolicyFixture(), extraction_hash=runtime.facts.extraction_hash, configuration=config,
        policies=BuildCompanyDocumentPolicies(config, "ocr", text_identity="plain"), wall_clock=lambda: scope.cutoff,
        financial_documents=work)
    assert producer._financial_material(scope) is None
    assert work.settled and not work.unavailable and not work.blocked
    runtime.material.register_disclosures((original,))
    work.observe_directory((original,))
    assert producer._financial_material(scope) is None
    with SQLiteSession(runtime.material.path) as raw:
        assert raw.run("SELECT COUNT(*) FROM company_document_requirements").require_one()[0] == 0
        assert raw.run("SELECT body_checked FROM disclosures").require_one()[0] == 0
        raw.run("INSERT INTO document_announcement_numbers "
                "SELECT id,record_hash,?,'2026-15',0,'number-rule' FROM disclosures", (b"x" * 32,))
    work.observe_directory((original,))
    assert producer._financial_material(scope) == original
    with SQLiteSession(runtime.material.path) as raw:
        raw.run("DELETE FROM document_announcement_numbers")
    work.observe_directory((original,))
    assert producer._financial_material(scope) is None
    correction = CommitAnnouncement(runtime, "更正半年度报告有关内容。" * 10, key="change", title="2026年半年度报告更正公告")
    work.observe_directory((correction,))
    assert producer._financial_material(scope) == original
    assert not physical


@pytest.mark.parametrize("latest_only", (True, False))
def test_latest_report_null_targets_use_local_documents_and_new_cutoff_uses_same_original(tmp_path, latest_only):
    runtime, _, _, _ = BuildCompanyRuntime(tmp_path)
    scope = replace(SYNC_SCOPE, codes=("600001", "600002"))
    runtime.initialize(scope.codes, scope.cutoff)
    observations = (_observation("600001"), _observation("600002", missing=False))
    original = _document("a", "示例股份：2026年第三季度报告")
    unused = _document("b", "2026年半年度报告")
    complete = _document("c", "2026年第三季度报告", code="600002")
    different_disclosure_day = _document("d", "2026年第三季度报告", days=18)
    runtime.material.register_disclosures((unused, complete, different_disclosure_day))
    directory, bodies = [], []

    class Source:
        def financial_reports(self, request, *, observed_at):
            directory.append(request)
            assert request.code == original.codes[0]
            return (original,)

        def fetch(self, partition, *, order):
            members = tuple(item for item in (original, unused, complete, different_disclosure_day)
                            if partition.start <= item.published_at.date() <= partition.end)
            return DisclosurePage(members, len(members), False)

        def document_payload_hash(self, item):
            return b"a" * 32

        def document_ready(self, item):
            return True

        def download_document(self, item, *, attempt_limit):
            pytest.fail("the exact PDF is already available")

        def extract_document(self, item, **kwargs):
            bodies.append(item.identity)
            return CompanyDocumentExtraction("已取得公司原件正文。" * 12, "text", b"a" * 32, "test_text")

    for current in (scope, replace(scope, cutoff=scope.cutoff + timedelta(days=1))):
        config = CompanySyncConfigurationFixture()
        producer = CompanyAnnouncementProducer(runtime.inputs, runtime.material, Source(), current, sqlite_policy=SQLitePolicyFixture(),
            extraction_hash=runtime.facts.extraction_hash, configuration=config,
            policies=BuildCompanyDocumentPolicies(config, "ocr", text_identity="plain"), wall_clock=lambda: current.cutoff + timedelta(hours=1),
            latest_only=latest_only, financial_documents=CompanyFinancialDocumentWork(lambda: observations, current.codes, current, ()))
        for _ in range(12):
            if latest_only and producer.latest_inputs_complete(current):
                break
            result = producer.advance(current, cancel_requested=lambda: False, deadline=100)
            if result.processed_scope_complete:
                break
        # Only the full market window closes the revision search for the
        # issuer whose supplier row has no missing values.
        assert len(directory) == 1
        assert bodies == ([original.identity] if latest_only else [original.identity, complete.identity])
        with SQLiteSession(runtime.material.path) as raw:
            acquired_at = raw.run("""SELECT x.extracted_at FROM document_extractions x
                JOIN disclosures d ON d.id=x.disclosure_id WHERE d.source_key=?""", (original.identity,)).require_one()[0]
            assert acquired_at == (scope.cutoff + timedelta(hours=1)).isoformat()


@pytest.mark.parametrize("title", ("2026年第三季度报告的更正公告", "2026年第三季度报告（修订版）", "关于撤回2026年第三季度报告的公告"))
def test_new_period_correction_reopens_settled_full_report_only_for_matching_issuer(tmp_path, title):
    runtime, _, _, _ = BuildCompanyRuntime(tmp_path)
    scope = SYNC_SCOPE
    runtime.initialize(scope.codes, scope.cutoff)
    target = _observation(scope.codes[0], missing=False)
    work = CompanyFinancialDocumentWork(lambda: (target,), scope.codes, scope, ())
    original = _document("a", "2026年第三季度报告")
    correction = _document("b", title, days=2)
    runtime.material.register_disclosures((original,))
    with SQLiteSession(runtime.material.path) as raw:
        assert work.next_material(raw, lambda _: True) is None
        runtime.material.register_disclosures((correction,))
        work.observe_directory((correction,))
        assert work.next_material(raw, lambda _: True) == correction
        revised = replace(correction, title="2026年第一季度报告的更正公告", digest="c" * 64)
        runtime.material.register_disclosures((revised,))
        work.observe_directory((revised,))
        assert work.next_material(raw, lambda _: True) is None


def test_correction_fetches_missing_original_before_revision_coverage_is_complete(tmp_path):
    runtime, _, _, physical = BuildCompanyRuntime(tmp_path)
    scope = SYNC_SCOPE
    runtime.initialize(scope.codes, scope.cutoff)
    target = _observation(scope.codes[0], missing=False)
    CommitAnnouncement(runtime, "原第三季度报告部分内容有误。" * 10, key="correction", title="2026年第三季度报告更正公告")
    work = CompanyFinancialDocumentWork(lambda: (target,), scope.codes, scope, ())
    original = _document("a", "2026年第三季度报告")
    with SQLiteSession(runtime.material.path) as raw:
        lookup = work.next_material(raw, lambda _: True)
        assert isinstance(lookup, CompanyFinancialDirectoryLookup)
        assert (lookup.request.code, lookup.request.report_date) == target.business_key
        assert lookup.request.disclosed_at == target.source_notice_at
        runtime.material.register_disclosures((original,))
        work.observe_directory((original,))
        assert work.next_material(raw, lambda _: False) is None
        assert work.blocked and not work.settled
        assert work.next_material(raw, lambda _: True) == original
        assert not work.blocked
        extraction = CompanyDocumentExtraction("发行人原始第三季度报告。" * 10, "text", b"b" * 32, "text")
        assert runtime.material.commit_document(original, extraction, scope.cutoff)
        work.observe_directory((original,))
        assert work.next_material(raw, lambda _: True) is None
        assert work.settled and work.unavailable and not work.blocked
        assert work.next_material(raw, lambda _: True) is None
        assert raw.run("SELECT COUNT(*) FROM coverage").require_one()[0] == 0
    assert not physical


@pytest.mark.parametrize("failed", (False, True))
def test_exhausted_original_lookup_is_distinct_from_failed_lookup(tmp_path, failed):
    runtime, _, _, physical = BuildCompanyRuntime(tmp_path)
    scope = SYNC_SCOPE
    runtime.initialize(scope.codes, scope.cutoff)
    target = _observation(scope.codes[0], missing=False)
    CommitAnnouncement(runtime, "原第三季度报告部分内容有误。" * 10, key="correction", title="2026年第三季度报告更正公告")
    with SQLiteSession(runtime.material.path) as raw:
        work = CompanyFinancialDocumentWork(lambda: (target,), scope.codes, scope, ())
        lookup = work.next_material(raw, lambda _: True)
        assert isinstance(lookup, CompanyFinancialDirectoryLookup)
        family = "financial_directory_failure" if failed else "financial_directory"
        key = scope.identity if failed else lookup.query_scope(scope.cutoff)
        runtime.inputs.complete_task(key, family, lookup.identity, 0, "a" * 64)
        resumed = CompanyFinancialDocumentWork(lambda: (target,), scope.codes, scope, ())
        assert resumed.next_material(raw, lambda _: True) is None
        assert resumed.settled and resumed.unavailable and resumed.blocked is failed
        assert resumed.unmatched_originals == (() if failed else scope.codes)
    assert not physical


def test_released_original_only_settles_with_matching_formal_body_receipt(tmp_path):
    runtime, _, _, physical = BuildCompanyRuntime(tmp_path)
    scope = SYNC_SCOPE
    runtime.initialize(scope.codes, scope.cutoff)
    target = _observation(scope.codes[0])
    original = CommitAnnouncement(runtime, "第三季度报告原文。" * 12, key="q3", title="2026年第三季度报告", days=20)
    with SQLiteSession(runtime.material.path) as raw, SQLiteSession(runtime.facts.path) as formal:
        body = raw.run("SELECT body_hash FROM disclosures").require_one()[0]
        parent = ReadCompanyPublicationIdentity(formal)
    receipt = CompanyInputReceipt(original.source, original.identity, scope.codes[0], original.digest,
        runtime.facts.extraction_hash, body, scope.cutoff)
    runtime.facts.publish((), {}, parent, scope.cutoff, receipts=(receipt,), field_rules_hash=CompanyFieldProofRulesHash())
    runtime.material.clean_material(scope.cutoff)
    with SQLiteSession(runtime.material.path) as raw:
        assert tuple(raw.run("SELECT body_checked,body_retained,body_hash FROM disclosures").require_one()) == (1, 0, body)
    config = CompanySyncConfigurationFixture()
    for blocked in (False, True):
        if blocked:
            with SQLiteSession(runtime.facts.path) as formal:
                formal.run("UPDATE company_input_receipt SET body_hash=? WHERE source_key=?", (b"x" * 32, original.identity))
        work = CompanyFinancialDocumentWork(lambda: (target,), scope.codes, scope, ())
        producer = CompanyAnnouncementProducer(runtime.inputs, runtime.material, runtime._official_source, scope,
            sqlite_policy=SQLitePolicyFixture(), extraction_hash=runtime.facts.extraction_hash, configuration=config,
            policies=BuildCompanyDocumentPolicies(config, "ocr", text_identity="plain"), wall_clock=lambda: scope.cutoff,
            financial_documents=work)
        assert not producer.financial_material_pending(scope)
        assert work.settled and work.unavailable and work.blocked is blocked
    assert not physical


def test_closed_annual_directory_reopens_for_later_financial_batch_and_599_retries(tmp_path):
    runtime, _, _, _ = BuildCompanyRuntime(tmp_path)
    scope = replace(SYNC_SCOPE, families=(CompanySyncFamily.ANNOUNCEMENTS,))
    runtime.initialize(scope.codes, scope.cutoff)
    reports = []
    lookups = []
    clock = [0.0]

    class Source:
        def financial_reports(self, request, *, observed_at):
            lookups.append(request)
            if len(lookups) == 1:
                raise CompanySourceFailure("http_error", status_code=599)
            return ()

        def fetch(self, partition, *, order):
            return DisclosurePage((), 0, False)

    config = CompanySyncConfigurationFixture()
    producer = CompanyAnnouncementProducer(runtime.inputs, runtime.material, Source(), scope, sqlite_policy=SQLitePolicyFixture(),
        extraction_hash=runtime.facts.extraction_hash, configuration=config,
        policies=BuildCompanyDocumentPolicies(config, "ocr", text_identity="plain"), wall_clock=lambda: scope.cutoff,
        financial_documents=CompanyFinancialDocumentWork(lambda: tuple(reports) if reports else None, scope.codes, scope, ()))

    def run():
        return RunCompanySyncRound(runtime.journal, (producer,), scope, CompanySyncBudget(None, None, None, 300),
            monotonic=lambda: clock[0], cancel_requested=lambda: False,
            sleeper=lambda seconds: clock.__setitem__(0, clock[0] + seconds), transient_retry_seconds=1,
            financial_material_pending=lambda: producer.financial_material_pending(scope))

    assert run().processing_complete and not lookups
    reports.append(_observation(scope.codes[0]))
    assert run().processing_complete
    assert len(lookups) == 2 and lookups[0] == lookups[1] and clock[0] >= 1
    assert run().processing_complete and len(lookups) == 2
