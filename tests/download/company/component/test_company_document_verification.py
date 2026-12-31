"""Independent CNInfo GETs must preserve the original observation and budget history."""

import hashlib
import json
from dataclasses import replace
from datetime import timedelta
from functools import partial

import pytest

from tests.helpers.download.company.sync_runtime import BuildCompanyRuntime
from tests.helpers.download.company.sync_scope import SYNC_SCOPE
from tests.helpers.download.configuration import CompanySyncConfigurationFixture
from tests.helpers.shared.configuration import SQLitePolicyFixture
from trader.download.application.company_sync import RunCompanySyncRound
from trader.download.domain.company_evidence import BuildCompanyDocumentPolicies, Disclosure
from trader.download.domain.company_sync import (
    CompanySyncBudget,
    CompanySyncFamily,
    CompanySyncPhaseState,
    CompanySyncStepResult,
)
from trader.download.infra.company_disclosure_source import CninfoMarketDisclosureSource
from trader.download.infra.company_raw_files import CompanyRawFiles
from trader.download.infra.company_sync_producers import CompanyAnnouncementProducer
from trader.infra.http_contracts import HttpAttempt, HttpRequest, HttpResponse, HttpTimeout
from trader.infra.http_transport import RequestsHttpTransport
from trader.infra.serialization.canonical_codec import CanonicalDigest
from trader.infra.sqlite_connection import SQLiteSession


def _verify_interrupted_get(tmp_path, case, *, empty):
    runtime, _, unused, _ = BuildCompanyRuntime(tmp_path)
    unused.close()
    family = CompanySyncFamily.ANNOUNCEMENTS
    scope = replace(SYNC_SCOPE, families=(family,))
    runtime.initialize(scope.codes, scope.cutoff)
    cfg = CompanySyncConfigurationFixture()
    policies = BuildCompanyDocumentPolicies(cfg, "ocr-test")
    journal = runtime.journal
    item = Disclosure("cninfo", "partial", scope.codes, "关于收到立案告知书的公告", scope.cutoff,
                      "https://static.cninfo.com.cn/finalpage/2026-11-17/partial.PDF", "a" * 64)
    runtime.material.register_disclosures((item,))
    raw = CompanyRawFiles(tmp_path / "raw", capacity=cfg.raw_capacity_bytes, analysis_reserve=cfg.raw_analysis_reserve_bytes,
                          free_reserve=1, maximum_document_bytes=cfg.extended_document_limits.max_bytes)
    directory = raw.directory(item)
    directory.mkdir(parents=True)
    body = b"%PDF-1.4\noriginal\n%%EOF"
    part = directory / "download.part"
    if case != "missing":
        part.write_bytes(b"" if empty else body)
    if case != "unbound":
        (directory / "download.json").write_text(json.dumps({"validator": "old-date"}))
    calls = []
    clock = [scope.cutoff]

    def get(request):
        assert request.url == item.url
        assert dict(request.headers) == {
            "User-Agent": "Mozilla/5.0",
            "Referer": "https://www.cninfo.com.cn/",
            "Accept-Encoding": "identity",
        }
        calls.append(request.url)
        if case == "second_interruption":
            raise RuntimeError("no_verification_response")
        if case.startswith("retry_") and len(calls) == 1:
            if case == "retry_timeout":
                raise HttpTimeout("fixture_timeout")
            return HttpResponse(429 if case == "retry_429" else 503, b"")
        if case == "denied":
            return HttpResponse(403, b"")
        content = body
        if case == "html":
            content = b"<html>"
        elif case == "truncated":
            content = body[:-5]
        elif case == "changed":
            content = body.replace(b"original", b"conflict")
        length = len(content) + int(case == "short")
        return HttpResponse(200, content, (("Content-Length", str(length)),
            ("Last-Modified", "other-date" if case == "validator" else "old-date")))

    def observed(attempt):
        if case == "second_interruption":
            raise RuntimeError("no_verification_response")
        if case == "crash":
            raise RuntimeError("crash_after_matched_body")
        journal.observe_attempt(attempt)
        if case == "retry_crash" and len(calls) == 1:
            raise RuntimeError("crash_after_observed_failure")

    with RequestsHttpTransport(authorize=journal.authorize_request, observe=observed, execute_request=get,
                               monotonic=lambda: 0) as transport:
        source = CninfoMarketDisclosureSource(transport, monotonic=lambda: 0, sleeper=lambda _: None, timeout_seconds=1,
            document_download_timeout_seconds=1, document_parse_timeout_seconds=1, request_interval_seconds=0,
            document_limits=cfg.document_limits, extended_document_limits=cfg.extended_document_limits, raw_files=raw,
            text_reserve_bytes=128, ocr_reserve_bytes=128, retain_document_response=journal.retain_document_response)
        producer = CompanyAnnouncementProducer(runtime.inputs, runtime.material, source, scope, sqlite_policy=SQLitePolicyFixture(),
            extraction_hash=runtime.facts.extraction_hash, configuration=cfg, policies=policies, wall_clock=lambda: clock[0])
        maximum = 1 if case == "budget" else 2 if case == "retry_budget" else 8
        round_id = journal.begin(scope, (producer.plan,), max_source_calls=maximum)
        journal.start(round_id, family, CompanySyncPhaseState(CanonicalDigest((item, policies)), True))
        journal.authorize_request(HttpRequest("GET", item.url + ".other" if case == "other_url" else item.url, 1))
        if case != "unknown" and not empty:
            journal.observe_attempt(HttpAttempt("static.cninfo.com.cn", "GET", 1, len(body), 200, ""))
        if case != "pending":
            journal.finish(round_id, family, CompanySyncStepResult(False, False, failure="source_attempt_unconfirmed",
                                                                   gaps=("source_attempt_unconfirmed",)))

        def run():
            return RunCompanySyncRound(journal, (producer,), scope, CompanySyncBudget(1, maximum, 1, 10),
                monotonic=lambda: 0, cancel_requested=lambda: False, source_ready=lambda: case != "window",
                recover_document=producer.recover_document,
                verify_document=partial(producer.verify_document, attempt_context=journal.verify_document_request))

        if case == "crash":
            with pytest.raises(RuntimeError, match="crash_after_matched_body"):
                run()
        if case == "second_interruption":
            with pytest.raises(RuntimeError, match="no_verification_response"):
                run()
        if case == "retry_crash":
            with pytest.raises(RuntimeError, match="crash_after_observed_failure"):
                run()
        with journal.writer_session():
            run()
            projected = journal.family(round_id, family)
        assert projected == journal.family(round_id, family)
        if case.startswith("retry_"):
            assert not journal.can_refresh(round_id) and not journal.can_refresh(round_id, source_removed=True)
            assert not journal.can_handoff_backfill(round_id, scope.cutoff + timedelta(days=1), latest_only=True)
            assert journal.document_request(round_id).retry.retry_at == clock[0] + timedelta(seconds=cfg.document_transient_retry_seconds)
            run()
            assert len(calls) == 1 and part.read_bytes() == (b"" if empty else body)
            clock[0] += timedelta(seconds=cfg.document_transient_retry_seconds)
            run()
        if case in ("changed", "validator", "denied", "html", "short", "truncated", "budget", "window", "unbound",
                    "second_interruption", "other_url"):
            assert not journal.can_refresh(round_id)
            run()
    return journal, round_id, raw, item, body, part, calls


@pytest.mark.parametrize(("case", "expected", "success"), (
    ("same", 1, True), ("missing", 1, True), ("pending", 1, True), ("crash", 1, True), ("retry_503", 2, True),
    ("unbound", 0, False), ("window", 0, False), ("budget", 0, False), ("validator", 1, False),
    ("html", 1, False), ("short", 1, False), ("truncated", 1, False), ("denied", 1, False),
    ("other_url", 0, False), ("second_interruption", 1, False),
))
def test_unobserved_get_with_missing_body_requires_bound_replacement(tmp_path, case, expected, success):
    journal, round_id, raw, item, body, part, calls = _verify_interrupted_get(tmp_path, case, empty=True)
    family = CompanySyncFamily.ANNOUNCEMENTS
    result = journal.family(round_id, family)
    assert result.source_calls == 1 + len(calls) == 1 + expected
    unresolved = 2 if case == "second_interruption" else int(not success)
    assert (result.unknown_attempts, result.replaced_attempts) == (unresolved, int(success))
    with SQLiteSession(journal.path) as ledger:
        rows = tuple(tuple(row) for row in ledger.run("SELECT observed,status,failure FROM company_sync_request ORDER BY attempt"))
    assert rows[0] == (0, None, "unobserved_document_replaced" if success else "")
    if success:
        assert rows[-1] == (1, 200, "") and result.result.can_continue and result.result.failure is None
        assert "source_attempt_unconfirmed" not in result.result.gaps and journal.document_request(round_id) is None
        assert raw.local(item).payload_hash == hashlib.sha256(body).digest() and not part.exists()
        journal.start(round_id, family, CompanySyncPhaseState("b" * 64, False))
        journal.finish(round_id, family, CompanySyncStepResult(True, False))
        assert journal.can_refresh(round_id)
    else:
        assert not journal.can_refresh(round_id) and raw.local(item) is None and part.read_bytes() == b""


@pytest.mark.parametrize("case", ("same", "changed", "validator", "budget", "window", "unknown", "missing", "crash",
                                  "retry_429", "retry_503", "retry_timeout", "retry_crash", "retry_budget", "denied"))
def test_old_observed_get_requires_an_independent_budgeted_matching_full_pdf(tmp_path, case):
    journal, round_id, raw, item, body, part, calls = _verify_interrupted_get(tmp_path, case, empty=False)
    family = CompanySyncFamily.ANNOUNCEMENTS
    verified_after_retry = case.startswith("retry_") and case != "retry_budget"
    expected_calls = 2 if verified_after_retry else int(case in ("same", "crash", "changed", "validator", "denied", "retry_budget"))
    assert journal.source_calls(round_id) == 1 + expected_calls and len(calls) == expected_calls
    result = journal.family(round_id, family)
    assert result.unknown_attempts == int(case == "unknown")
    if case in ("same", "crash") or verified_after_retry:
        assert result.result.failure is None and "source_attempt_unconfirmed" not in result.result.gaps
        assert raw.local(item).payload_hash == hashlib.sha256(body).digest() and not part.exists()
    else:
        expected_failure = {"changed": "disclosure_document_verification_mismatch", "validator": "disclosure_document_verification_mismatch",
                            "retry_budget": "http_503", "denied": "access_denied"}.get(case, "source_attempt_unconfirmed")
        assert result.result.failure == expected_failure and "source_attempt_unconfirmed" in result.result.gaps
        assert raw.local(item) is None and (case == "missing" or part.read_bytes() == body)
