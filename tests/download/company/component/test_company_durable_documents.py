"""Crash boundaries and physical requests, independent of terminal counters."""

import hashlib
import multiprocessing
import os
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from threading import Event

import pytest

from tests.helpers.download.company import company_evidence as fixtures
from tests.helpers.download.company.company_document_parser import CreateCompanyPdf
from tests.helpers.download.company.sync_scope import SYNC_SCOPE
from tests.helpers.download.company_resources import CninfoMarketDisclosureSourceFixture
from tests.helpers.download.configuration import CompanyEventPolicyFixture, CompanySyncConfigurationFixture
from tests.helpers.shared.configuration import SQLitePolicyFixture
from trader.download.domain.company_evidence import (
    BuildCompanyDocumentPolicies,
    CompanyDocumentFailure,
    CompanySyncConfiguration,
)
from trader.download.domain.company_sync import (
    CompanySourceCancelled,
    CompanySyncFamily,
    CompanySyncPhasePlan,
    CompanySyncPhaseState,
)
from trader.download.infra.company_raw_files import CompanyRawCapacityError, CompanyRawFiles
from trader.download.infra.company_sync_journal import SQLiteCompanySyncRoundJournal
from trader.infra.http_contracts import HttpResponse, HttpTimeout
from trader.infra.http_transport import RequestsHttpTransport


def _document_configuration() -> CompanySyncConfiguration:
    return replace(CompanySyncConfigurationFixture(), document_workers=1)


def _raw(root):
    return CompanyRawFiles(root, capacity=2 * 1024**3, analysis_reserve=512 * 1024**2, free_reserve=1,
                           maximum_document_bytes=64 * 1024**2)


def _item():
    return replace(fixtures.DisclosureFixture("1000000001", "关于收到立案告知书的公告"),
                   url="https://static.cninfo.com.cn/finalpage/fixture.pdf")


def _read_fifo(path, result):
    try:
        _raw(path.parent).digest(path)
    except ValueError as exc:
        result.send(str(exc))
    finally:
        result.close()


@pytest.mark.skipif(os.name != "posix", reason="POSIX named pipe boundary")
def test_raw_named_pipe_fails_in_a_bounded_child_and_is_preserved(tmp_path):
    path = tmp_path / "input.pdf"
    os.mkfifo(path)
    context = multiprocessing.get_context("spawn")
    receive, send = context.Pipe(duplex=False)
    process = context.Process(target=_read_fifo, args=(path, send))
    process.start()
    send.close()
    try:
        assert receive.poll(5), "regular input validation blocked on a named pipe"
        assert receive.recv() == "regular_file_required"
        process.join(5)
        assert process.exitcode == 0
        assert path.lstat().st_size == 0
    finally:
        receive.close()
        if process.is_alive():
            process.terminate()
            process.join(5)


def test_raw_document_reads_enforce_single_document_limit_without_modifying_file(tmp_path):
    path = tmp_path / "input.pdf"
    payload = b"%PDF-" + b"x" * 30
    path.write_bytes(payload)
    raw = CompanyRawFiles(tmp_path, capacity=1000, analysis_reserve=100, free_reserve=1, maximum_document_bytes=32)
    with pytest.raises(ValueError, match="regular_file_size_limit"):
        raw.digest(path)
    with pytest.raises(ValueError, match="regular_file_size_limit"):
        raw.complete(_item(), path)
    assert path.read_bytes() == payload


def test_raw_document_hash_honors_cancellation_between_chunks(tmp_path):
    path = tmp_path / "input.pdf"
    payload = b"%PDF-" + b"x" * 200000
    path.write_bytes(payload)
    calls = 0

    def check():
        nonlocal calls
        calls += 1
        if calls == 3:
            raise InterruptedError("fixture_cancelled")

    with pytest.raises(InterruptedError, match="fixture_cancelled"):
        _raw(tmp_path).digest(path, check=check)
    assert calls == 3 and path.read_bytes() == payload


def test_complete_accepts_exact_document_limit_without_hashing_the_header_twice(tmp_path):
    path = tmp_path / "download.part"
    payload = b"%PDF-" + b"x" * 27
    path.write_bytes(payload)
    raw = CompanyRawFiles(tmp_path, capacity=1000, analysis_reserve=100, free_reserve=1, maximum_document_bytes=32)
    local = raw.complete(_item(), path)
    assert local.payload_hash == hashlib.sha256(payload).digest()
    assert local.size == len(payload) == 32 and local.path.read_bytes() == payload


def test_complete_checks_the_verified_input_again_before_publishing(tmp_path, monkeypatch):
    from trader.download.infra import company_raw_files

    path = tmp_path / "download.part"
    original, changed = b"%PDF-original", b"%PDF-changed"
    path.write_bytes(original)
    replacement = tmp_path / "replacement"
    replacement.write_bytes(changed)
    fsync = os.fsync

    def replace_after_sync(descriptor):
        fsync(descriptor)
        os.replace(replacement, path)

    monkeypatch.setattr(company_raw_files.os, "fsync", replace_after_sync)
    with pytest.raises(ValueError, match="regular_file_identity_changed"):
        _raw(tmp_path).complete(_item(), path)
    assert path.read_bytes() == changed
    assert not (tmp_path / (hashlib.sha256(original).hexdigest() + ".pdf")).exists()


def test_cached_raw_input_does_not_bypass_source_cancellation(tmp_path):
    raw = _raw(tmp_path)
    item = _item()
    directory = raw.directory(item)
    directory.mkdir(parents=True)
    payload = CreateCompanyPdf()
    path = directory / (hashlib.sha256(payload).hexdigest() + ".pdf")
    path.write_bytes(payload)
    cancelled = Event()
    cancelled.set()
    with RequestsHttpTransport(execute_request=lambda _: pytest.fail("cached input needs no HTTP")) as transport:
        source = CninfoMarketDisclosureSourceFixture(
            transport, raw_files=raw, monotonic=lambda: 0, sleeper=lambda _: None, cancel_requested=cancelled.is_set,
        )
        with pytest.raises(CompanySourceCancelled):
            source.download_document(item)
    assert path.read_bytes() == payload


def test_usage_tolerates_scratch_directory_removed_during_scan(tmp_path, monkeypatch):
    scratch = tmp_path / "documents" / "text-scratch"
    scratch.mkdir(parents=True)
    retained = tmp_path / "failed" / "kept.pdf"
    retained.parent.mkdir()
    retained.write_bytes(b"retained-input")
    original = os.scandir

    def scandir(path):
        if Path(path) == scratch and scratch.exists():
            scratch.rmdir()
        return original(path)

    monkeypatch.setattr(os, "scandir", scandir)
    assert _raw(tmp_path).usage() == len(b"retained-input")


def test_usage_does_not_hide_permission_errors_and_underestimate_capacity(tmp_path, monkeypatch):
    def scandir(_path):
        raise PermissionError("fixture directory not readable")

    monkeypatch.setattr(os, "scandir", scandir)
    with pytest.raises(PermissionError, match="not readable"):
        _raw(tmp_path).usage()


@pytest.mark.parametrize("declared", [True, False])
def test_small_pdf_fits_remaining_download_space_and_oversized_response_stays_pending(tmp_path, declared):
    item = _item()
    payload = b"%PDF-1.4\nsmall\n%%EOF"
    metadata = b'{"validator":""}'
    raw = CompanyRawFiles(
        tmp_path,
        capacity=len(metadata) + 65536 + len(payload) + 100,
        analysis_reserve=100,
        free_reserve=1,
        maximum_document_bytes=64 * 1024**2,
    )
    raw.directory(item).mkdir(parents=True)
    (raw.directory(item) / "download.json").write_bytes(metadata)
    attempts = []
    response = payload + b"x"

    def send(request):
        headers = (("Content-Length", str(len(response))),) if declared else ()
        return HttpResponse(200, response, headers)

    with RequestsHttpTransport(execute_request=send, observe=attempts.append, monotonic=lambda: 0) as transport:
        source = CninfoMarketDisclosureSourceFixture(transport, raw_files=raw, monotonic=lambda: 0, sleeper=lambda _: None)
        with pytest.raises(CompanyRawCapacityError) as caught:
            source.download_document(item)
        assert caught.value.snapshot.limit == "download_headroom"
        assert caught.value.snapshot.requested_bytes == 65536 + len(response)
        assert raw.local(item) is None and (raw.directory(item) / "download.part").stat().st_size == 0
        assert len(attempts) == 1
        response = payload
        source.download_document(item)
        assert raw.local(item).path.read_bytes() == payload
        assert len(attempts) == 2 and raw.usage() <= raw.capacity - raw.analysis_reserve


def test_restart_after_stream_capacity_observation_keeps_charge_and_reopens_step(tmp_path):
    family = CompanySyncFamily.ANNOUNCEMENTS
    scope = replace(SYNC_SCOPE, families=(family,))
    plans = (CompanySyncPhasePlan(family, "a" * 64),)
    path = tmp_path / "sync.sqlite3"
    journal = SQLiteCompanySyncRoundJournal(path, sqlite_policy=SQLitePolicyFixture(), publication_identity=lambda: "")
    journal.initialize()
    round_id = journal.begin(scope, plans, max_source_calls=2)
    journal.start(round_id, family, CompanySyncPhaseState("b" * 64, True))
    raw = _raw(tmp_path)
    raw.capacity = raw.analysis_reserve + 65536 + 100
    with RequestsHttpTransport(
        authorize=journal.authorize_request,
        observe=journal.observe_attempt,
        execute_request=lambda request: HttpResponse(200, b"%PDF-" + b"x" * 100),
        monotonic=lambda: 0,
    ) as transport:
        source = CninfoMarketDisclosureSourceFixture(transport, raw_files=raw, monotonic=lambda: 0, sleeper=lambda _: None)
        with pytest.raises(CompanyRawCapacityError):
            source.download_document(_item())
    # No producer finish call before restarting.
    restarted = SQLiteCompanySyncRoundJournal(path, sqlite_policy=SQLitePolicyFixture(), publication_identity=lambda: "")
    assert restarted.begin(scope, plans, max_source_calls=2) == round_id
    assert restarted.outstanding_family(round_id) is None
    result = restarted.family(round_id, family)
    assert result.source_calls == 1 and result.unknown_attempts == result.accepted_inputs == 0
    assert result.result.can_continue and result.work_gap == "company_raw_capacity_unavailable"
    assert not restarted.can_refresh(round_id)


def test_response_validator_must_fit_checkpoint_before_modifying_the_partial_file(tmp_path):
    raw = _raw(tmp_path)
    item = _item()
    directory = raw.directory(item)
    directory.mkdir(parents=True)
    part = directory / "download.part"
    part.write_bytes(b"%PDF-")
    with RequestsHttpTransport(
        execute_request=lambda request: HttpResponse(200, b"%PDF-1.4", (("ETag", "\\" * 5000),)),
        monotonic=lambda: 0,
    ) as transport:
        source = CninfoMarketDisclosureSourceFixture(transport, raw_files=raw, monotonic=lambda: 0, sleeper=lambda _: None)
        with pytest.raises(CompanyDocumentFailure, match="disclosure_document_response_invalid"):
            source.download_document(item)
    assert part.read_bytes() == b"%PDF-" and not (directory / "download.json").exists()


@pytest.mark.parametrize("declared", (True, False))
def test_resume_only_charges_growth_and_rejects_overflow_before_truncation(tmp_path, declared):
    item = _item()
    prefix, tail = b"%PDF-1.4\n", b"data\n%%EOF"
    length = len(prefix) + len(tail)
    raw = _raw(tmp_path)
    directory = raw.directory(item)
    directory.mkdir(parents=True)
    part = directory / "download.part"
    part.write_bytes(prefix)
    metadata = directory / "download.json"
    metadata.write_bytes(b'{"validator":"stable"}')
    raw.capacity = raw.usage() + raw.analysis_reserve + 65536 + len(tail)
    attempts = []

    def send(request):
        assert dict(request.headers)["Range"] == f"bytes={len(prefix)}-"
        attempts.append(request)
        if len(attempts) == 1:
            return (HttpResponse(200, b"", (("Content-Length", str(length + 1)),))
                    if declared else HttpResponse(200, prefix + tail + b"!", (("ETag", "replacement"),)))
        return HttpResponse(206, tail, (
            ("Content-Range", f"bytes {len(prefix)}-{length - 1}/{length}"), ("ETag", "stable"),
        ))

    with RequestsHttpTransport(execute_request=send, monotonic=lambda: 0) as transport:
        source = CninfoMarketDisclosureSourceFixture(transport, raw_files=raw, monotonic=lambda: 0, sleeper=lambda _: None)
        with pytest.raises(CompanyRawCapacityError):
            source.download_document(item)
        assert part.read_bytes() == prefix and metadata.read_bytes() == b'{"validator":"stable"}'
        source.download_document(item)
        assert raw.local(item).path.read_bytes() == prefix + tail
        assert len(attempts) == 2


def test_restart_reuses_pdf_after_analysis_failure_and_then_reuses_result(tmp_path):
    requests = []
    payload = CreateCompanyPdf()

    def send(request):
        requests.append(request)
        return HttpResponse(200, payload, (("Content-Length", str(len(payload))), ("ETag", '"one"')))

    raw = _raw(tmp_path)
    with RequestsHttpTransport(execute_request=send, monotonic=lambda: 0) as transport:
        source = CninfoMarketDisclosureSourceFixture(transport, raw_files=raw, monotonic=lambda: 0, sleeper=lambda _: None)
        item = _item()
        source.download_document(item)
        assert len(requests) == 1
        restarted = CninfoMarketDisclosureSourceFixture(transport, raw_files=_raw(tmp_path), monotonic=lambda: 0, sleeper=lambda _: None)
        restarted.download_document(item)
        result = restarted.extract_document(item)
        assert result.payload_hash == hashlib.sha256(payload).digest()
        assert restarted.extract_document(item) == result
        assert len(requests) == 1
        assert not tuple(tmp_path.rglob("text-*"))


def test_runtime_configuration_changes_preserve_successful_result(tmp_path):
    original = _document_configuration()
    tuned = replace(original, document_workers=4, text_workers=3, document_batch_size=80,
                    document_ocr_timeout_seconds=500, document_ocr_page_timeout_seconds=100,
                    document_parse_timeout_seconds=20, publication_interval_seconds=10)
    before = BuildCompanyDocumentPolicies(original, "ocr-fixture", text_identity="text-fixture")
    after = BuildCompanyDocumentPolicies(tuned, "ocr-fixture", text_identity="text-fixture")
    raw = _raw(tmp_path)
    item = _item()
    raw.directory(item).mkdir(parents=True)
    for policy in (before.standard, before.ocr):
        extraction = replace(fixtures.DocumentExtraction("本公司收到证监会立案告知书。"), policy_id=policy)
        raw.save_result(item, extraction)
        assert raw.result(item, (after.standard, after.ocr, after.limits)) == extraction
    assert before.ocr != after.ocr  # Failed tasks receive a new deadline budget.
    from trader.download.domain.company_evidence import CompanyDocumentOutputIdentity

    old = before.ocr.replace(":retry_layout=resolution_rotate_layout_each_page_bounded_attempts", "")
    assert CompanyDocumentOutputIdentity(before.ocr) == CompanyDocumentOutputIdentity(old)
    old_text = before.standard.replace(":retry_inputs=1", "")
    assert CompanyDocumentOutputIdentity(before.standard) == CompanyDocumentOutputIdentity(old_text)
    extraction = replace(fixtures.DocumentExtraction("本公司收到证监会立案告知书。"), policy_id=old_text)
    raw.save_result(item, extraction)
    assert raw.result(item, (after.standard, after.ocr, after.limits)) == extraction


def test_failed_input_survives_restart_success_cleanup_and_obsolete_revision(tmp_path):
    raw = _raw(tmp_path)
    item = _item()
    directory = raw.directory(item)
    directory.mkdir(parents=True)
    payload = CreateCompanyPdf()
    pdf = directory / (hashlib.sha256(payload).hexdigest() + ".pdf")
    pdf.write_bytes(payload)
    (directory / "page-checkpoint.json").write_text("{}")
    retained = raw.retain_failure(item, "disclosure_document_ocr_low_quality", "ocr-policy", fixtures.NOW.isoformat())
    assert "failed" in retained.parts and not directory.exists()
    restarted = _raw(tmp_path)
    assert restarted.local(item).path.read_bytes() == payload
    assert restarted.usage() >= len(payload)
    assert restarted.release(item)
    assert restarted.local(item) is not None
    assert (retained / "page-checkpoint.json").exists()
    assert len(tuple(retained.glob("failure-*.json"))) == 1
    new = replace(item, digest="new-version")
    restarted.directory(new).mkdir(parents=True)
    assert restarted.release(new)
    assert retained.exists()
    constrained = CompanyRawFiles(tmp_path, capacity=100, analysis_reserve=10, free_reserve=1,
                                  maximum_document_bytes=64 * 1024**2)
    with pytest.raises(RuntimeError, match="company_raw_capacity_exhausted"):
        with constrained.reserve(retained, 1):
            pass
    assert restarted.local(item) is not None




def test_same_content_revision_reuses_analysis_and_survives_other_task_cleanup(tmp_path):
    raw = _raw(tmp_path)
    old, new = _item(), replace(_item(), digest="revised-metadata")
    with RequestsHttpTransport(execute_request=lambda _: HttpResponse(200, CreateCompanyPdf()), monotonic=lambda: 0) as transport:
        source = CninfoMarketDisclosureSourceFixture(transport, raw_files=raw, monotonic=lambda: 0, sleeper=lambda _: None)
        source.download_document(old)
        result = source.extract_document(old)
        source.download_document(new)
        assert raw.local(old).path.samefile(raw.local(new).path)
        assert source.extract_document(new) == result
        assert raw.release(old)
        assert raw.local(new) is not None and source.extract_document(new) == result


@pytest.mark.parametrize("changes", (
    {"ocr_workers": 2}, {"document_queue_limit": 20}, {"document_ocr_page_timeout_seconds": 601},
    {"document_ocr_page_timeout_seconds": 0}, {"document_workers": 0},
))
def test_invalid_pipeline_resource_configuration_is_rejected(changes):
    with pytest.raises(ValueError, match="company_batch_configuration_invalid"):
        replace(_document_configuration(), **changes)






def test_missing_formal_database_is_not_silently_recreated(tmp_path):
    index = fixtures.BuildCompanyEvidence(tmp_path)
    index.facts_path.unlink()
    from trader.download.infra.company_material_index import SQLiteCompanyMaterialIndex
    material = SQLiteCompanyMaterialIndex(index.path,facts=index._facts,documents=index._documents,
        event_policy=index._event_policy,sqlite_policy=index._sqlite_policy)
    material.initialize()
    assert not index.facts_path.exists()




def test_partial_new_financial_report_keeps_complete_dated_report_without_mixing_fields():
    from trader.download.domain.company_events import CompanyDataState
    from trader.download.domain.company_evidence import CompanyEvidenceInput, CompanyFinancial
    from trader.download.domain.company_facts import CompileCompanyFacts

    now = fixtures.NOW
    old = CompanyFinancial("600001", now.date() - timedelta(days=180), now - timedelta(days=150), *([1.0] * 8))
    source = CompanyEvidenceInput("600001", now, now.date() - timedelta(days=365), now.date(), "test", (), True,
                                  (old,), None, (), False, (), False, ())
    previous = CompileCompanyFacts(source, CompanyEventPolicyFixture())
    partial = replace(old, report_date=now.date() - timedelta(days=30), published_at=now, basic_eps=None, book_value_per_share=9.0)
    current = CompileCompanyFacts(replace(source, financials=(partial,)), CompanyEventPolicyFixture(), previous=previous)
    assert current.financial == old and current.financial_state is CompanyDataState.PARTIAL
    complete = replace(partial, basic_eps=2.0)
    latest = CompileCompanyFacts(replace(source, financials=(complete,)), CompanyEventPolicyFixture(), previous=current)
    assert latest.financial == complete and latest.financial_state is CompanyDataState.COMPLETE


def test_incomplete_download_uses_validated_range_without_restarting_bytes(tmp_path):
    payload = CreateCompanyPdf()
    offsets = []

    class Transport:
        def execute(self, request):
            fields = dict(request.headers)
            assert fields["User-Agent"] == "Mozilla/5.0"
            assert fields["Referer"] == "https://www.cninfo.com.cn/"
            assert fields["Accept-Encoding"] == "identity"
            offset = int(fields["Range"].split("=")[1].split("-")[0]) if "Range" in fields else 0
            assert fields.get("If-Range") == ('"one"' if offset else None)
            offsets.append(offset)
            headers = (("ETag", '"one"'), ("Content-Length", str(len(payload) - offset)))
            if offset:
                headers += (("Content-Range", f"bytes {offset}-{len(payload) - 1}/{len(payload)}"),)
            request.receive_headers(206 if offset else 200, headers)
            request.receive_chunk(payload[offset:len(payload)//2] if not offset else payload[offset:])
            if not offset:
                raise HttpTimeout("http_timeout")
            return HttpResponse(206, b"", headers)

    source = CninfoMarketDisclosureSourceFixture(Transport(), raw_files=_raw(tmp_path), monotonic=lambda: 0, sleeper=lambda _: None)
    source.download_document(_item())
    assert offsets == [0, len(payload)//2]
    assert source._raw_files.local(_item()).payload_hash == hashlib.sha256(payload).digest()




def test_ocr_pages_resume_after_timeout_without_repeating_successful_pages(tmp_path, monkeypatch):
    from trader.download.infra.company_document_ocr import CompanyOcrCapability, CompanyOcrEngine

    path = tmp_path / "document.pdf"
    path.write_bytes(CreateCompanyPdf(32))
    digest = hashlib.sha256(path.read_bytes()).digest()
    pages = []
    current = [0]
    fail = [True]
    engine = CompanyOcrEngine(CompanyOcrCapability("fixture", "tesseract", "pdftoppm", "eng"),
                             timeout_seconds=600, page_timeout_seconds=120, max_pages=50, dpi=150)

    def run(command, *args, **kwargs):
        if command[0] == "pdfinfo":
            return ("Pages: 32\n" + "".join(f"Page {p} size: 200 x 200 pts\n" for p in range(1, 33))).encode()
        current[0] = int(command[command.index("-f") + 1])
        return b"rendered"

    def recognize(*args):
        pages.append(current[0])
        if current[0] == 22 and fail[0]:
            raise CompanyDocumentFailure("disclosure_document_ocr_timeout")
        return f"page {current[0]} " + "verified " * 12, [90.0]

    monkeypatch.setattr(engine, "_run", run)
    monkeypatch.setattr(engine, "_recognize", recognize)
    progress = []
    with pytest.raises(CompanyDocumentFailure, match="ocr_timeout"):
        engine.extract(path, digest, page_progress=lambda completed, total: progress.append((completed, total)))
    assert len(tuple(tmp_path.rglob("*.json"))) == 21
    assert progress == [(page, 32) for page in range(22)]
    fail[0] = False
    progress.clear()
    result, quality = engine.extract(path, digest, page_progress=lambda completed, total: progress.append((completed, total)))
    assert quality == 90 and "page 32" in result
    assert progress == [(page, 32) for page in range(33)]
    assert pages == [*range(1, 23), *range(22, 33)]
    assert not tuple(tmp_path.rglob("page.png"))
