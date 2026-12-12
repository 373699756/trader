from dataclasses import replace
from datetime import date, timedelta

import pytest

from tests.helpers.download.company.sync_scope import SYNC_SCOPE
from tests.helpers.download.company.sync_runtime import BuildCompanyRuntime
from tests.helpers.download.configuration import CompanySyncConfigurationFixture
from tests.helpers.shared.configuration import SqlitePolicyFixture
from trader.download.application.company_sync import RunCompanySyncRound
from trader.download.domain.company_evidence import (
    BuildCompanyDocumentPolicies, CompanyDocumentExtraction, CompanyFinancial, CompanySourceFailure, Disclosure, DisclosurePage,
)
from trader.download.domain.company_source_records import (
    CompanyFinancialMissingField, CompanyFinancialSourceObservation, CompanyFinancialSourceRecordHash,
)
from trader.download.domain.company_sync import CompanySyncBudget, CompanySyncFamily
from trader.download.infra.company_financial_document_work import CompanyFinancialDocumentWork
from trader.download.infra.company_sync_producers import CompanyAnnouncementProducer
from trader.infra.sqlite_connection import SqliteSession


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
        producer = CompanyAnnouncementProducer(runtime.inputs, runtime.material, Source(), current, sqlite_policy=SqlitePolicyFixture(),
            extraction_hash=runtime.facts.extraction_hash, configuration=config,
            policies=BuildCompanyDocumentPolicies(config, "ocr", text_identity="plain"), wall_clock=lambda: current.cutoff + timedelta(hours=1),
            latest_only=latest_only, financial_documents=CompanyFinancialDocumentWork(lambda: observations, current.codes, current, ()))
        for _ in range(12):
            if latest_only and producer.latest_inputs_complete(current):
                break
            result = producer.advance(current, cancel_requested=lambda: False, deadline=100)
            if result.processed_scope_complete:
                break
        assert len(directory) == 1 and bodies == [original.identity]
        with SqliteSession(runtime.material.path) as raw:
            acquired_at = raw.run("SELECT extracted_at FROM document_extractions").require_one()[0]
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
    with SqliteSession(runtime.material.path) as raw:
        assert work.next_material(raw, lambda _: True) is None
        runtime.material.register_disclosures((correction,))
        work.observe_directory((correction,))
        assert work.next_material(raw, lambda _: True) == correction
        revised = replace(correction, title="2026年第一季度报告的更正公告", digest="c" * 64)
        runtime.material.register_disclosures((revised,))
        work.observe_directory((revised,))
        assert work.next_material(raw, lambda _: True) is None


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
    producer = CompanyAnnouncementProducer(runtime.inputs, runtime.material, Source(), scope, sqlite_policy=SqlitePolicyFixture(),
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
