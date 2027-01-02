"""Manual financial review uses the same retained reports, revision checks and publisher as normal sync."""

import hashlib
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
from tests.helpers.shared.configuration import RuntimeSettingsFixture, SQLitePolicyFixture
from tests.helpers.shared.reference_fixtures import PreparedFixture
from trader import bootstrap
from trader.download.domain.company_evidence import (
    Disclosure,
    DisclosurePage,
    DisclosurePartition,
    StructuredCompanyQuery,
)
from trader.download.domain.company_financial_admission import (
    CompanyFinancialRevisionProof,
    CompanyQualifiedFinancialOriginal,
)
from trader.download.domain.company_source_records import CompanyFinancialSourceRecordHash
from trader.download.domain.company_supplement import LOCATABLE_FIELDS
from trader.download.domain.company_sync import CompanySyncBudget, CompanySyncFamily, CompanySyncRoundScope
from trader.download.infra.company_document_files import CompanyDocumentFiles
from trader.download.infra.company_external_financial import PublishExternalCompanyFinancials
from trader.download.infra.company_financial_observations import (
    COMPANY_FINANCIAL_OBSERVATIONS_SCHEMA,
    WriteCompanyFinancialObservations,
)
from trader.download.infra.company_financial_publication import (
    ReadCompanyFinancialIssuerEvidence,
    ReadPublishedFinancialReferences,
)
from trader.download.infra.company_normalized_index import SQLiteCompanyNormalizedIndex
from trader.download.infra.company_supplement import RunCompanySupplement
from trader.download.infra.company_supplement_candidates import CompanyCandidateReview
from trader.download.infra.reference_index import SQLiteReferenceIndex
from trader.download.infra.share_inputs import PublishedShareInputs
from trader.download.infra.sync_projection_export import SyncProjectionExport
from trader.infra.openai.client import OpenAIClient
from trader.infra.openai.contracts import OpenAIModel, OpenAIResult, OpenAIUsage
from trader.infra.process_lock import ProcessLock, ProcessLockError
from trader.infra.settings.data_paths import DataPaths
from trader.infra.share_files import ReadShare
from trader.infra.sqlite_connection import EnsureSQLiteSchema, SQLiteConnectionOptions, SQLiteSession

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


def _setup(tmp_path, monkeypatch, body, *, retained=(), second_local=False, external_pdf=None):
    paths = _Paths(tmp_path)
    scope = CompanySyncRoundScope(("600001", "600002") if second_local else ("600001",), _CUTOFF)
    query = StructuredCompanyQuery("financial", _CUTOFF.date() - timedelta(days=365), _CUTOFF.date())
    original = Disclosure("cninfo", "issuer-1", ("600001",), "2026年第三季度报告", AT,
                          "https://static.cninfo.com.cn/report/issuer-1.pdf", "1" * 64)
    if external_pdf:
        original = replace(original, identity="123456")
    runtime, reader, transport, calls = BuildCompanyRuntime(paths.company.parent)
    documents = CompanyDocumentFiles(paths.company_documents, max_text_characters=100000, max_bytes=1000000, reserve_bytes=1)
    monkeypatch.setattr(runtime.facts, "_adoption_clock", lambda: _CUTOFF)
    report = replace(AdmissionObservation(growth=21), observed_at=_CUTOFF)
    reports = [report]
    documents_by_issuer = [(original, body)]
    if second_local:
        other = replace(report.financial, code="600002")
        digest = CompanyFinancialSourceRecordHash(
            other, "600002.SH", report.source_notice_at, report.source_updated_at, report.currency,
        )
        reports.append(replace(report, financial=other, source_security_identity="600002.SH", record_hash=digest))
        second = replace(original, identity="issuer-2", codes=("600002",), digest="2" * 64,
                         url="https://static.cninfo.com.cn/report/issuer-2.pdf")
        documents_by_issuer.append((second, _BODY.replace("600001", "600002")))

    with transport:
        runtime.initialize(scope.codes + retained, _CUTOFF)
        runtime.normalized.accept(query, FinancialPage(*reports), scope.codes, _CUTOFF)
        history = DisclosurePartition("sse", report.financial.report_date + timedelta(days=1), _CUTOFF.date() - timedelta(days=1))
        current = DisclosurePartition("sse", _CUTOFF.date(), _CUTOFF.date())
        runtime.material.register_partition(history, _CUTOFF)
        disclosures = tuple(item for item, _ in documents_by_issuer)
        runtime.material.commit_page(history, DisclosurePage(disclosures, len(disclosures), False), _CUTOFF)
        for document, text in documents_by_issuer:
            extraction = DocumentExtraction(text)
            if external_pdf:
                extraction = replace(extraction, payload_hash=hashlib.sha256(external_pdf).digest())
            runtime.material.commit_document(document, extraction, AT)
        runtime.prepare_local(scope, check=lambda: None, cancel_requested=lambda: False,
                              eligible_codes=scope.codes, financial_query=query)
        assert reader.read(scope.codes)[0].latest_financial is None
        runtime.material.register_partition(current, _CUTOFF)
        runtime.material.commit_page(current, DisclosurePage((), 0, False), _CUTOFF)
        if external_pdf:
            runtime.prepare_local(scope, check=lambda: None, cancel_requested=lambda: False,
                                  eligible_codes=scope.codes, financial_query=query)
        RegisterFinancialJournal(runtime.journal, scope.codes, scope.cutoff)
    assert not calls

    def run(extractor=None, *, publish=False, now=_ADOPTED, export=None, monotonic=lambda: 0):
        monkeypatch.setattr(runtime.facts, "_adoption_clock", lambda: now)
        return RunCompanySupplement(
            paths=paths, event_policy=CompanyEventPolicyFixture(), sqlite_policy=SQLitePolicyFixture(),
            read_document=documents.read, now=lambda: now, monotonic=monotonic, deadline=120,
            cancel_requested=lambda: False, extractor=extractor, manual_run="fixture",
            checkpoint=tmp_path / "checkpoint.json", publisher=runtime.normalized if publish else None, export=export,
        )

    def refresh(*, latest_only, after=_ADOPTED):
        later = after + timedelta(minutes=1 if latest_only else 2)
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


def test_manual_command_uses_the_normal_publisher_then_installs_the_verified_export(tmp_path, monkeypatch):
    paths, reader, _, _ = _setup(tmp_path, monkeypatch, _TWO_CELLS)
    runtime = replace(RuntimeSettingsFixture(), data_paths=paths)
    locator = _Locator()

    def respond(_client, request, *, deadline, parse):
        assert request.manual_run and request.model is OpenAIModel.SOL and not request.use_protected
        assert not request.search_domains and request.task.startswith("manual.company.")
        return locator.extract(input_text=request.input_text, parse=parse)

    security = replace(PreparedFixture(_CUTOFF).official_universe[0], code="600001", source_version="exchange_security_master")
    prepared = PreparedFixture(_CUTOFF, (security,))
    index = SQLiteReferenceIndex(paths.reference_database, sqlite_policy=SQLitePolicyFixture())
    index.publish(prepared, prepared.st_evidence, completion_clock=lambda: _CUTOFF)
    monkeypatch.setattr(bootstrap, "_utc_now", lambda: _ADOPTED)
    monkeypatch.setattr(OpenAIClient, "respond", respond)
    first = bootstrap.ExecuteCompanySupplement(runtime, cancel_requested=lambda: False)
    assert first.requests == locator.calls == 1 and first.published == 8 and not first.pending
    assert reader.read(("600001",))[0].latest_financial.book_value_per_share == 9.0
    assert first.export is not None and len(first.export.changed) == 10 and not first.export_failed
    repeated = bootstrap.ExecuteCompanySupplement(runtime, cancel_requested=lambda: False)
    assert repeated.published == repeated.requests == repeated.pending == 0 and locator.calls == 1
    assert repeated.export is not None and not repeated.export.changed
    snapshot = ReadShare(paths.share)
    assert snapshot.download_cutoff == _ADOPTED
    financial = json.loads(snapshot.content("company/financial.jsonl"))
    latest = next(row for row in financial["reports"] if "latest_financial" in row["uses"])
    assert latest["values"]["book_value_per_share"] == 9.0
    assert latest["values"]["revenue_growth_pct"] == 21.0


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


def test_export_failure_preserves_publication_and_retries_without_spending(tmp_path, monkeypatch):
    paths, reader, run, _ = _setup(tmp_path, monkeypatch, _TABS)
    locator = _Locator()
    parent = reader.publication_identity()

    def fail_export(publication):
        with (ProcessLock(paths.company_raw / "evidence.lock", label="test company export"),
              ProcessLock(paths.company_raw / "supplement.lock", label="test manual export")):
            assert publication == reader.publication_version() != parent
            raise OSError("unavailable")

    failed = run(locator, publish=True, export=fail_export)
    assert failed.published == 8 and failed.pending == 0 and failed.requests == locator.calls == 1
    assert failed.export is None and failed.export_failed and dict(failed.reasons)["shared_export_failed"] == 1
    assert reader.read(("600001",))[0].latest_financial.book_value_per_share == 9
    assert not paths.share.exists()

    company = reader.publication_version()
    security = replace(PreparedFixture(_CUTOFF).official_universe[0], source_version="exchange_security_master")
    reference = PreparedFixture(_CUTOFF, (security,))
    index = SQLiteReferenceIndex(paths.reference_database, sqlite_policy=SQLitePolicyFixture())
    index.publish(reference, reference.st_evidence, completion_clock=lambda: _CUTOFF)
    policy = CompanyEventPolicyFixture()
    exporter = SyncProjectionExport(paths, SQLitePolicyFixture(), policy, True, lambda: _ADOPTED, lambda: 0, lambda: False)

    def refresh_share(publication):
        return exporter.export_company(publication, has_pending_publication=lambda: False)

    with pytest.raises(ValueError, match="download_export_company_pending"):
        exporter.export_company(company, has_pending_publication=lambda: True)
    assert not paths.share.exists()
    recovered = run(locator, publish=True, export=refresh_share)
    assert recovered.export is not None and not recovered.export_failed
    assert recovered.requests == recovered.published == recovered.pending == 0 and locator.calls == 1
    assert recovered.export.company_published_at == _ADOPTED and "company/financial.jsonl" in recovered.export.changed
    shared = PublishedShareInputs(paths.share, policy, True, lambda: _ADOPTED)
    assert shared.publication_version() == reader.publication_version() == company
    facts = []
    shared.visit(("600001",), facts.append)
    assert tuple(facts) == reader.read(("600001",))
    repeat = run(locator, publish=True, export=refresh_share)
    assert repeat.export is not None and repeat.export.changed == () and locator.calls == 1
    monkeypatch.setattr(SQLiteCompanyNormalizedIndex, "has_pending_publication", lambda _: True)
    pending = run(locator, publish=True, export=lambda _: pytest.fail("blocked re-export"))
    assert pending.export is None and not pending.export_failed and pending.pending == 0
    assert dict(pending.reasons)["publication_recheck_required"] == 1


def test_transient_or_unauthorized_location_defers_only_that_issuer_and_can_resume(tmp_path, monkeypatch):
    _, reader, run, _ = _setup(tmp_path, monkeypatch, _TABS, second_local=True)

    class Retry(_Locator):
        failures = ["authorization_required", "timeout"]

        def extract(self, **request):
            assert request["deadline"] == 90
            if self.failures:
                error = self.failures.pop(0)
                return OpenAIResult(error=error, attempts=int(error == "timeout"))
            return super().extract(**request)

    locator = Retry()
    blocked = run(locator, publish=True)
    assert blocked.requests == 0 and blocked.published == 8 and blocked.pending == 8
    assert dict(blocked.reasons)["authorization_required"] == 1 and dict(blocked.reasons)["publication_deferred"] == 7
    missing, complete = reader.read(("600001", "600002"))
    assert missing.latest_financial is None and complete.latest_financial.book_value_per_share == 9
    interrupted = run(locator, publish=True)
    assert interrupted.requests == 1 and interrupted.published == 0 and interrupted.pending == 8
    assert dict(interrupted.reasons)["timeout"] == 1
    cooling = run(locator, publish=True)
    assert cooling.requests == cooling.published == 0 and dict(cooling.reasons)["retry_cooldown"] == 1
    assert reader.read(("600001",))[0] == missing
    resumed = run(locator, publish=True, now=_ADOPTED + timedelta(minutes=6))
    assert resumed.requests == 1 and resumed.published == 8 and resumed.pending == 0
    assert reader.read(("600001",))[0].latest_financial.book_value_per_share == 9


def test_request_deadline_stops_paid_work_but_allows_local_publication(tmp_path, monkeypatch):
    _, reader, run, _ = _setup(tmp_path, monkeypatch, _TABS, second_local=True)
    locator = _Locator()
    clock = iter((0,))
    result = run(locator, publish=True, monotonic=lambda: next(clock, 91))
    assert locator.calls == result.requests == 0 and dict(result.reasons)["deadline"] == 1
    assert result.published == result.pending == 8
    first, second = reader.read(("600001", "600002"))
    assert first.latest_financial is None and second.latest_financial.book_value_per_share == 9


@pytest.mark.parametrize("cause", ("rules", "pending"))
def test_ineligible_publication_is_rejected_before_any_paid_attempt(tmp_path, monkeypatch, cause):
    paths, reader, run, _ = _setup(tmp_path, monkeypatch, _TABS)
    before = reader.publication_identity()
    if cause == "rules":
        monkeypatch.setattr("trader.download.infra.company_supplement.CompanyFieldProofRulesHash", lambda: bytes(32))
    else:
        monkeypatch.setattr(SQLiteCompanyNormalizedIndex, "has_pending_publication", lambda _: True)
    locator = _Locator()
    result = run(locator, publish=True, export=lambda _: pytest.fail("unverified publisher"))
    assert result.requests == result.published == locator.calls == 0
    assert result.pending == 8 and dict(result.reasons)["publication_recheck_required"] == 8
    assert not result.export_failed and result.export is None
    assert before == reader.publication_identity() and paths.company.exists()
    assert not (tmp_path / "checkpoint.json").exists()


def test_supplement_respects_lock_and_scope_before_billing_or_export(tmp_path, monkeypatch):
    paths, _, run, _ = _setup(tmp_path, monkeypatch, _TABS)
    locator = _Locator()

    def forbidden(_publication):
        pytest.fail("unexpected share export")

    with pytest.raises(ValueError, match="export_requires_publisher"):
        run(locator, export=forbidden)
    for name in ("evidence.lock", "supplement.lock"):
        with ProcessLock(paths.company_raw / name, label="busy company task"), pytest.raises(ProcessLockError):
            run(locator, publish=True, export=forbidden)
    stale = run(locator, publish=True, now=_ADOPTED + timedelta(days=1), export=forbidden)
    assert stale.export is None and not stale.export_failed and dict(stale.reasons) == {"daily_sync_required": 8}
    assert stale.requests == stale.published == locator.calls == 0 and not (tmp_path / "checkpoint.json").exists()


@pytest.mark.parametrize(("failure", "reason"), (
    (InterruptedError, "shared_export_cancelled"), (TimeoutError, "shared_export_timeout"),
))
def test_export_stop_does_not_relabel_adopted_fields_as_pending(tmp_path, monkeypatch, failure, reason):
    _, reader, run, _ = _setup(tmp_path, monkeypatch, _BODY)

    def stop(publication):
        assert publication == reader.publication_version()
        raise failure()

    result = run(publish=True, export=stop)
    assert result.published == 8 and result.pending == result.requests == 0
    assert result.export_failed and result.export is None and dict(result.reasons)[reason] == 1


def test_external_review_requires_original_supplier_and_every_market_day_and_survives_sync(tmp_path, monkeypatch):
    pdf = b"%PDF-fixture"
    body = _TWO_CELLS.replace(
        "              本报告期      本报告期比上年同期增减      年初至报告期末      年初至报告期末比上年同期增减",
        "  本报告期比上年同期  年初至报告期末比上\n 本报告期  年初至报告期末\n  增减  年同期增减",
    )
    paths, reader, _, refresh = _setup(tmp_path, monkeypatch, body, external_pdf=pdf)
    report = reader.read(("600001",))[0].latest_financial
    assert report and report.revenue_growth_pct is None
    cutoff = _ADOPTED + timedelta(days=1)
    adopted = cutoff + timedelta(seconds=30)
    stamp = cutoff.isoformat()
    observation = replace(AdmissionObservation(growth=21), observed_at=cutoff)
    runtime, _, _, _ = BuildCompanyRuntime(paths.company.parent)
    monkeypatch.setattr(runtime.facts, "_adoption_clock", lambda: adopted)
    evidence = tmp_path / "external.sqlite3"
    with SQLiteSession(evidence) as db:
        EnsureSQLiteSchema(db, COMPANY_FINANCIAL_OBSERVATIONS_SCHEMA, allow_create=True)
        WriteCompanyFinancialObservations(db, (observation,))
        db.run("CREATE TABLE official_window(batch,queried_at,record_count,first_day,last_day,scope,digest)")
        db.run("CREATE TABLE financial_report_link(code,identity,report_date,classification,prior_identity,alert_identity,verified_link_at)")
        db.run("CREATE TABLE official_disclosure(code,identity,title,published_at,url,record_hash,observed_at)")
        db.run("CREATE TABLE official_document(identity,url,published_at,downloaded_at,pdf_sha256,pdf)")
        db.run("CREATE TABLE financial_source_row(code,scope,status,record_hash)")
        db.run("CREATE TABLE official_financial_revision(code,report_date)")
        db.run("CREATE TABLE official_financial_field(code,report_date,field)")
        url = "https://static.cninfo.com.cn/report/issuer-1.pdf"
        db.run("INSERT INTO financial_report_link VALUES('600001','123456','2026-09-30','quarterly',NULL,NULL,?)", (stamp,))
        db.run("INSERT INTO official_disclosure VALUES('600001','123456','2026年第三季度报告',?,?,?,?)",
               (AT.isoformat(), url, "1" * 64, stamp))
        db.run("INSERT INTO official_document VALUES('123456',?,?,?,?,?)",
               (url, AT.isoformat(), stamp, hashlib.sha256(pdf).hexdigest(), pdf))
        db.run("INSERT INTO financial_source_row VALUES('600001','market','supplier_observation',?)", (observation.record_hash,))
        for day in (_CUTOFF.date().isoformat(), cutoff.date().isoformat()):
            key = f"latest-sse-{day}"
            raw = json.dumps({"at": stamp, "disclosures": []}).encode()
            (tmp_path / f"{key}.json").write_bytes(raw)
            db.run("INSERT INTO official_window VALUES(?,?,0,?,?,'sse',?)", (key, stamp, day, day, hashlib.sha256(raw).hexdigest()))
    cells = tmp_path / "revenue.csv"
    coordinates = "code,identity,report_date,page,line,raw,header_lines\n600001,123456,2026-09-30,1,8,21.00%,3\n"
    cells.write_text(coordinates)
    parent = bytes.fromhex(reader.publication_identity())
    files = CompanyDocumentFiles(paths.company_documents, max_text_characters=100000, max_bytes=1000000, reserve_bytes=1)

    def publish(expected=parent):
        return PublishExternalCompanyFinancials(
            paths=paths, event_policy=CompanyEventPolicyFixture(), sqlite_policy=SQLitePolicyFixture(),
            publisher=runtime.normalized, read_document=files.read, cutoff=cutoff, now=lambda: adopted,
            check=lambda: None, evidence=evidence, directory=tmp_path, cells=cells, expected_publication=expected,
        )

    first_day = tmp_path / f"latest-sse-{_CUTOFF.date()}.json"
    first_day.write_bytes(b"{}")
    with pytest.raises(ValueError, match="window_digest_invalid"):
        publish()
    first_day.write_bytes(raw)
    with SQLiteSession(evidence) as db:
        db.run("UPDATE official_document SET pdf=?", (pdf + b"changed",))
    assert publish().rejected == (("600001", "revision_unverified"),)
    with SQLiteSession(evidence) as db:
        db.run("UPDATE official_document SET pdf=?", (pdf,))
        db.run("INSERT INTO official_financial_revision VALUES('600001','2026-09-30')")
    assert publish().rejected == (("600001", "revision_unverified"),)
    with SQLiteSession(evidence) as db:
        db.run("DELETE FROM official_financial_revision")
    cells.write_text(coordinates.replace("21.00%", "11.00%"))
    assert publish().rejected == (("600001", "cell_unverified"),)
    cells.write_text(coordinates)
    result = publish()
    assert result.admitted == ("600001",) and not result.rejected
    assert result.publication.content_hash != parent and result.publication.published_at == adopted
    updated = replace(report, revenue_growth_pct=21.0)
    assert reader.read(("600001",))[0].latest_financial == updated
    with SQLiteSession(paths.company, SQLiteConnectionOptions(read_only=True, query_only=True)) as formal:
        before = ReadPublishedFinancialReferences(formal, (updated,), cutoff, result.publication.extraction_hash)
        after = ReadPublishedFinancialReferences(formal, (updated,), adopted, result.publication.extraction_hash)
        assert len(before) == 1 and len(after) == 2
        assert all("revenue_growth_pct" not in item.fields for item in before)
        assert any(item.fields == ("revenue_growth_pct",) and item.adopted_at == adopted for item in after)
    with pytest.raises(ValueError, match="parent_changed"):
        publish()
    assert not publish(result.publication.content_hash).admitted
    for latest_only in (True, False):
        assert refresh(latest_only=latest_only, after=adopted).latest_financial == updated


def test_candidate_coordinates_cannot_change_amount_and_original_receipt_remains_visible(tmp_path, monkeypatch):
    paths, reader, run, refresh = _setup(tmp_path, monkeypatch, _TABS)
    locator = _Locator()
    result = run(locator, publish=True)
    assert result.python_resolved == 7
    assert result.requests == locator.calls == 1 and result.cost_nusd == 300000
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
    assert first.python_resolved == 6 and first.requests == 2 and first.cost_nusd == 300000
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
    result = run(Changing(), publish=True, export=lambda _: pytest.fail("must not export obsolete approvals"))
    assert result.export is None and not result.export_failed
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
