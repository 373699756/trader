"""Manual financial review uses the same retained reports, revision checks and publisher as normal sync."""

import json
from dataclasses import replace
from datetime import timedelta

import pytest

from tests.helpers.download.company.company_evidence import DocumentExtraction
from tests.helpers.download.company.company_financial_report import AT, ReportDocument
from tests.helpers.download.company.financial_admission import (
    ADMISSION_CUTOFF,
    ORIGINAL_REPORT,
    AdmissionObservation,
    RegisterFinancialJournal,
)
from tests.helpers.download.company.normalized_round import FinancialPage
from tests.helpers.download.company.sync_runtime import BuildCompanyRuntime
from tests.helpers.download.configuration import CompanyEventPolicyFixture
from tests.helpers.shared.configuration import SQLitePolicyFixture
from trader.download.domain.company_evidence import Disclosure, DisclosurePage, DisclosurePartition, StructuredCompanyQuery
from trader.download.domain.company_financial_admission import (
    CompanyFinancialRevisionProof,
    CompanyQualifiedFinancialOriginal,
)
from trader.download.domain.company_supplement import LOCATABLE_FIELDS
from trader.download.domain.company_sync import CompanySyncBudget, CompanySyncFamily, CompanySyncRoundScope
from trader.download.infra.company_document_files import CompanyDocumentFiles
from trader.download.infra.company_financial_observations import WriteCompanyFinancialObservations
from trader.download.infra.company_financial_publication import ReadCompanyFinancialIssuerEvidence
from trader.download.infra.company_supplement import RunCompanySupplement
from trader.download.infra.company_supplement_candidates import CompanyCandidateReview
from trader.infra.openai.contracts import OpenAIResult, OpenAIUsage
from trader.infra.settings.data_paths import DataPaths
from trader.infra.sqlite_connection import SQLiteSession

_CUTOFF = ADMISSION_CUTOFF + timedelta(days=3)
_ADOPTED = _CUTOFF + timedelta(minutes=1)
_BODY = ORIGINAL_REPORT.replace(
    "总资产（元）", "归属于上市公司股东的每股净资产（元/股）  9.00  8.00\n总资产（元）",
)
_TABS = _BODY.replace("  9.00  8.00", "\t9.00\t8.00")
_TWO_CELLS = _TABS.replace("  100.00  11.00%  300.00  21.00%", "\t100.00\t11.00%\t300.00\t21.00%")


class _Paths(DataPaths):
    @property
    def company_sync(self):
        return self.root / "company" / "journal.sqlite3"

    @property
    def company(self):
        return self.root / "company" / "formal.sqlite3"


def _setup(tmp_path, monkeypatch, body, *, retained=()):
    paths = _Paths(tmp_path)
    scope = CompanySyncRoundScope(("600001",), _CUTOFF)
    query = StructuredCompanyQuery("financial", _CUTOFF.date() - timedelta(days=365), _CUTOFF.date())
    original = Disclosure("cninfo", "issuer-1", scope.codes, "2026年第三季度报告", AT,
                          "https://static.cninfo.com.cn/report/issuer-1.pdf", "1" * 64)
    runtime, reader, transport, calls = BuildCompanyRuntime(paths.company.parent)
    documents = CompanyDocumentFiles(paths.company_documents, max_text_characters=100000, max_bytes=1000000, reserve_bytes=1)
    monkeypatch.setattr(runtime.facts, "_adoption_clock", lambda: _CUTOFF)
    report = replace(AdmissionObservation(growth=21), observed_at=_CUTOFF)

    with transport:
        runtime.initialize(scope.codes + retained, _CUTOFF)
        runtime.normalized.accept(query, FinancialPage(report), scope.codes, _CUTOFF)
        history = DisclosurePartition("sse", report.financial.report_date + timedelta(days=1), _CUTOFF.date() - timedelta(days=1))
        current = DisclosurePartition("sse", _CUTOFF.date(), _CUTOFF.date())
        runtime.material.register_partition(history, _CUTOFF)
        runtime.material.commit_page(history, DisclosurePage((original,), 1, False), _CUTOFF)
        runtime.material.commit_document(original, DocumentExtraction(body), AT)
        runtime.prepare_local(scope, check=lambda: None, cancel_requested=lambda: False,
                              eligible_codes=scope.codes, financial_query=query)
        assert reader.read(scope.codes)[0].latest_financial is None
        runtime.material.register_partition(current, _CUTOFF)
        runtime.material.commit_page(current, DisclosurePage((), 0, False), _CUTOFF)
        RegisterFinancialJournal(runtime.journal, scope.codes, scope.cutoff)
    assert not calls

    def run(extractor=None, *, publish=False, now=_ADOPTED):
        monkeypatch.setattr(runtime.facts, "_adoption_clock", lambda: now)
        return RunCompanySupplement(
            paths=paths, event_policy=CompanyEventPolicyFixture(), sqlite_policy=SQLitePolicyFixture(),
            read_document=documents.read, now=lambda: now, monotonic=lambda: 0, deadline=120,
            cancel_requested=lambda: False, extractor=extractor, manual_run="fixture",
            checkpoint=tmp_path / "checkpoint.json", publisher=runtime.normalized if publish else None,
        )

    def refresh(*, latest_only):
        later = _ADOPTED + timedelta(minutes=1 if latest_only else 2)
        restarted, current, mocked, _ = BuildCompanyRuntime(paths.company.parent)
        monkeypatch.setattr(restarted.facts, "_adoption_clock", lambda: later)
        with mocked, restarted.journal.writer_session():
            restarted.initialize(scope.codes, later)
            result = restarted.run(scope.codes, later, CompanySyncBudget(100, 20, 20, 120),
                                   latest_only=latest_only, cancel_requested=lambda: False, monotonic=lambda: 0)
            assert (result.latest is not None) == latest_only
            assert not result.cancelled and not result.budget_exhausted
            assert any(item.family == CompanySyncFamily.FIELDS and not item.result.failure for item in result.families)
            if not latest_only:
                assert result.processing_complete
            return current.read(scope.codes)[0]

    return paths, reader, run, refresh


class _Locator:
    def __init__(self, **changes):
        self.changes = changes
        self.calls = 0

    def extract(self, **request):
        self.calls += 1
        assert not request.get("search_domains")
        payload = json.loads(request["input_text"])
        assert "归属于上市公司股东的净利润" not in request["input_text"]
        line = next(row for row in payload["lines"] if "每股净资产" in row["text"])
        header = next(row for row in payload["lines"] if "上年度末" in row["text"])
        cell = {key: payload[key] for key in ("code", "subject", "period", "url", "disclosed_at", "revision")}
        cell.update(field="book_value_per_share", currency="CNY", unit="CNY/share", raw="9.00", normalized="9",
                    header=header["text"], line=line["line"], page=line["page"])
        cells = [cell | self.changes]
        if "revenue_growth_pct" in payload["fields"]:
            assert payload["fields"] == ["book_value_per_share", "revenue_growth_pct"]
            line = next(row for row in payload["lines"] if "营业收入" in row["text"])
            header = next(row for row in payload["lines"] if "年初至报告期末比" in row["text"])
            cells.append(dict(cell, field="revenue_growth_pct", raw="21.00%", normalized="21",
                              unit="percentage_points", line=line["line"], page=line["page"], header=header["text"]))
        parsed = request["parse"]({"status": "located", "locations": cells})
        return OpenAIResult(parsed, attempts=1, usage=OpenAIUsage(100, 10, 0, 0, 0))


def test_python_first_preview_never_writes_and_complete_reports_never_request(tmp_path, monkeypatch):
    paths, reader, run, _ = _setup(tmp_path, monkeypatch, _BODY)
    locator = _Locator()
    before = paths.company.read_bytes(), paths.company_sources.read_bytes()
    preview = run()
    assert preview.python_resolved == preview.pending == 8
    assert preview.requests == preview.cost_nusd == preview.published == 0
    assert before == (paths.company.read_bytes(), paths.company_sources.read_bytes())
    assert not (tmp_path / "checkpoint.json").exists()
    result = run(locator, publish=True)
    assert result.python_resolved == result.published == 8
    assert result.pending == result.requests == locator.calls == 0
    assert reader.read(("600001",))[0].latest_financial.book_value_per_share == 9.0
    repeat = run(locator, publish=True)
    assert repeat.pending == repeat.requests == repeat.published == locator.calls == 0


def test_candidate_coordinates_cannot_change_amount_and_original_receipt_remains_visible(tmp_path, monkeypatch):
    paths, reader, run, refresh = _setup(tmp_path, monkeypatch, _TABS)
    locator = _Locator()
    result = run(locator, publish=True)
    assert result.python_resolved == 7
    assert result.requests == locator.calls == 1 and result.cost_nusd == 150000
    assert result.pending == 0 and result.published == 8
    facts, = reader.read(("600001",))
    assert facts.latest_financial.book_value_per_share == 9.0 and facts.published_at == _ADOPTED
    assert "cninfo" not in (tmp_path / "checkpoint.json").read_text()
    for latest_only in (True, False):
        assert refresh(latest_only=latest_only).latest_financial == facts.latest_financial
    with SQLiteSession(paths.company_sources) as source, SQLiteSession(paths.company) as formal:
        args = source, formal, facts.latest_financial
        extraction = formal.run("SELECT extraction_hash FROM company_publication").require_one()[0]
        assert ReadCompanyFinancialIssuerEvidence(*args, _CUTOFF, extraction) is None
        assert ReadCompanyFinancialIssuerEvidence(*args, _ADOPTED, extraction) is not None


@pytest.mark.parametrize("change", ({"url": "https://untrusted.invalid"}, {"period": "2026-06-30"},
                                     {"unit": "CNY"}, {"raw": "99", "normalized": "99"}))
def test_untrusted_coordinates_do_not_fill_the_missing_cell_and_are_not_rebilled(tmp_path, monkeypatch, change):
    _, reader, run, _ = _setup(tmp_path, monkeypatch, _TABS)
    locator = _Locator(**change)
    first = run(locator, publish=True)
    assert first.published == 7 and first.pending == 1
    assert dict(first.reasons)["candidate_unverified"] == 1
    assert reader.read(("600001",))[0].latest_financial.book_value_per_share is None
    assert run(locator, publish=True).requests == 0 and locator.calls == 1


def test_budget_stop_retry_cooldown_and_revalidation_resume_without_rebilling(tmp_path, monkeypatch):
    paths, reader, run, _ = _setup(tmp_path, monkeypatch, _TWO_CELLS)
    locator = _Locator()
    assert dict(run(locator, now=_ADOPTED + timedelta(days=1)).reasons) == {"daily_sync_required": 8}
    assert not locator.calls
    tasks = []

    class Delayed:
        def extract(self, **request):
            tasks.append(request["task"])
            if len(tasks) == 1:
                return OpenAIResult(error="budget_exhausted")
            if len(tasks) == 2:
                return OpenAIResult(error="timeout", attempts=2, usage=OpenAIUsage(100, 10, 0, 0, 0))
            return locator.extract(**request)

    delayed = Delayed()
    blocked = run(delayed)
    assert blocked.requests == 0 and blocked.pending == 8 and dict(blocked.reasons)["budget_exhausted"] == 2
    first = run(delayed)
    assert first.python_resolved == 6 and first.requests == 2 and first.cost_nusd == 150000
    assert dict(first.reasons)["usage_unconfirmed"] == 1 and dict(first.reasons)["timeout"] == 2
    assert dict(run(delayed).reasons)["retry_cooldown"] == 2
    later = _ADOPTED + timedelta(minutes=6)
    # Preview stores only the verified line coordinates, so resuming the same report reopens the original.
    preview = run(delayed, now=later)
    assert preview.requests == 1 and preview.pending == 8
    assert len(tasks) == 3 and tasks[0] == tasks[1] != tasks[2]
    checkpoint = (tmp_path / "checkpoint.json").read_text()
    assert "located|" in checkpoint and "21.00" not in checkpoint and "营业收入" not in checkpoint
    assert paths.company.exists() and reader.read(("600001",))[0].latest_financial is None
    result = run(delayed, publish=True, now=later)
    assert result.requests == 0 and result.published == 8 and result.pending == 0 and locator.calls == 1
    assert reader.read(("600001",))[0].latest_financial.revenue_growth_pct == 21


def test_changed_source_during_request_discards_stale_approval_and_recounts(tmp_path, monkeypatch):
    paths, reader, run, _ = _setup(tmp_path, monkeypatch, _TABS)

    class Changing(_Locator):
        def extract(self, **request):
            response = super().extract(**request)
            with SQLiteSession(paths.company_sources) as source:
                WriteCompanyFinancialObservations(source, (AdmissionObservation(growth=22),))
            return response

    before = paths.company.read_bytes()
    result = run(Changing(), publish=True)
    assert result.requests == 1 and result.published == result.python_resolved == 0
    assert result.pending == 8 and dict(result.reasons)["source_revision_conflict"] == 8
    assert dict(result.reasons)["publication_recheck_required"] == 8
    assert paths.company.read_bytes() == before and reader.read(("600001",))[0].latest_financial is None


def test_current_round_excludes_retained_codes_and_refuses_unverified_or_missing_scope(tmp_path, monkeypatch):
    paths, reader, run, _ = _setup(tmp_path, monkeypatch, _TABS, retained=("600002",))
    assert len(reader.read(("600001", "600002"))) == 2
    preview = run()
    assert preview.scanned_stocks == 1 and preview.pending == 8 and preview.python_resolved == 7
    locator = _Locator()
    with SQLiteSession(paths.company_sync) as journal:
        journal.run("INSERT INTO company_sync_code SELECT round_id, '600002' FROM company_sync_round WHERE active=1")
    with pytest.raises(ValueError, match="scope_unverified"):
        run(locator, publish=True)
    with SQLiteSession(paths.company_sync) as journal:
        journal.run("UPDATE company_sync_round SET active=0")
    with pytest.raises(ValueError, match="scope_missing"):
        run(locator, publish=True)
    assert not locator.calls and not (tmp_path / "checkpoint.json").exists()


@pytest.mark.parametrize(("cell", "reason"), (("不适用", "not_applicable"), ("20.00%", "source_value_conflict")))
def test_terminal_and_conflicting_cells_never_trigger_a_request(tmp_path, monkeypatch, cell, reason):
    _, _, run, _ = _setup(tmp_path, monkeypatch, _BODY.replace("21.00%", cell))
    locator = _Locator()
    result = run(locator)
    assert result.python_resolved == 7 and dict(result.reasons)[reason] == 1
    assert result.requests == locator.calls == result.published == 0


def _two_cell_original():
    supplier = AdmissionObservation(growth=21)
    report = ReportDocument(_TWO_CELLS)
    issuer = replace(report.disclosure, url="https://static.cninfo.com.cn/report/issuer.pdf", digest="1" * 64)
    period = supplier.financial.report_date
    proof = CompanyFinancialRevisionProof(issuer, period, period, _CUTOFF, supplier.record_hash, bytes(32))
    return CompanyQualifiedFinancialOriginal(supplier, replace(report, disclosure=issuer), bytes(32), proof)


def test_one_answer_from_batch_does_not_rebill_other_field_when_requested_alone(tmp_path):
    class Partial(_Locator):
        def extract(self, **request):
            response = super().extract(**request)
            return replace(response, value=replace(response.value, locations=response.value.locations[:1]))

    partial = Partial()
    review = CompanyCandidateReview(partial, "fixture", tmp_path / "checkpoint.json", bytes(32))
    original = _two_cell_original()
    batch = review.locate(original, LOCATABLE_FIELDS, _ADOPTED, 120)
    assert batch.reasons == ("candidate_incomplete",) and batch.attempts == 1
    later = _ADOPTED + timedelta(days=1)
    remainder = review.locate(original, LOCATABLE_FIELDS[1:], later, 120)
    assert remainder.reasons == ("checkpoint_reviewed",) and remainder.attempts == 0
    restored = review.locate(original, LOCATABLE_FIELDS[:1], later, 120)
    assert restored.result.locations[0].field == "book_value_per_share" and partial.calls == 1


@pytest.mark.parametrize("error", ("temporary_limit", "authentication", "quota"))
def test_account_and_rate_limits_stop_current_run_without_disqualifying_evidence(tmp_path, error):
    class Denied:
        def extract(self, **_request):
            return OpenAIResult(error=error, attempts=1)

    review = CompanyCandidateReview(Denied(), "fixture", tmp_path / "checkpoint.json", bytes(32))
    original = _two_cell_original()
    attempt = review.locate(original, LOCATABLE_FIELDS, _ADOPTED, 120)
    assert attempt.stop and attempt.reasons == (error, error)
    assert review.locate(original, LOCATABLE_FIELDS[:1], _ADOPTED, 120).reasons == ("retry_cooldown",)
    assert review.locate(original, LOCATABLE_FIELDS, _ADOPTED + timedelta(minutes=6), 120).attempts == 1
