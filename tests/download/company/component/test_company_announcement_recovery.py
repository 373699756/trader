"""Resume unsettled directory requests, PDF transfers and local reproof without duplicate fetches."""

import hashlib
import json
from dataclasses import replace

import pytest

from tests.helpers.download.company.announcement_material import ISSUER_INVESTIGATION, CommitAnnouncement
from tests.helpers.download.company.company_sources import Session
from tests.helpers.download.company.sync_runtime import BuildCompanyRuntime
from tests.helpers.download.company.sync_scope import SYNC_SCOPE
from tests.helpers.download.configuration import CompanySyncConfigurationFixture
from tests.helpers.shared.configuration import SQLitePolicyFixture
from trader.download.application.company_sync import ResumeCompanySyncPendingStep, RunCompanySyncRound
from trader.download.domain.company_evidence import (
    BuildCompanyDocumentPolicies,
    CompanyDocumentExtraction,
    Disclosure,
    DisclosurePage,
    DisclosureQuery,
)
from trader.download.domain.company_sync import (
    CompanyDisclosureDownloadProgress,
    CompanySyncBudget,
    CompanySyncFamily,
    CompanySyncPhaseState,
    CompanySyncStepResult,
)
from trader.download.infra.company_disclosure_source import CninfoMarketDisclosureSource
from trader.download.infra.company_facts_index import CompanyInputReceipt
from trader.download.infra.company_field_publication import CompanyFieldProofRulesHash
from trader.download.infra.company_raw_files import CompanyRawFiles
from trader.download.infra.company_sync_journal import SQLiteCompanySyncRoundJournal
from trader.download.infra.company_sync_producers import CompanyAnnouncementProducer
from trader.infra.http_contracts import HttpRequest, HttpResponse
from trader.infra.http_transport import RequestsHttpTransport
from trader.infra.serialization.canonical_codec import CanonicalDigest
from trader.infra.sqlite_connection import SQLiteSession


@pytest.mark.parametrize(
    "terminal,already_accepted,receipt_fault,child_rows",
    ((False, False, None, 0), (True, False, None, 0), (True, True, None, 0),
     (True, False, "digest", 0), (True, False, "missing", 0),
     (False, False, None, 1), (True, True, None, 1), (False, False, None, 3001), (True, True, None, 3001)),
)
def test_directory_response_recovers_exact_unsettled_slot_without_fetch(
    tmp_path, terminal, already_accepted, receipt_fault, child_rows,
):
    runtime, reader, fixture_transport, _ = BuildCompanyRuntime(tmp_path)
    fixture_transport.close()
    scope = replace(SYNC_SCOPE, families=(CompanySyncFamily.ANNOUNCEMENTS,))
    runtime.initialize(scope.codes, scope.cutoff)
    journal = runtime.journal
    policy = SQLitePolicyFixture()
    config = CompanySyncConfigurationFixture()
    physical = []
    payload = {
        "totalRecordNum": child_rows or 1,
        "hasMore": child_rows > 1,
        "announcements": [{
            "announcementId": "recovered",
            "secCode": scope.codes[0],
            "announcementTitle": "普通公告",
            "announcementTime": int(scope.cutoff.timestamp() * 1000),
            "adjunctUrl": "finalpage/2026-11-17/recovered.PDF",
        }],
    }

    def execute(request):
        physical.append(request)
        return HttpResponse(200, json.dumps(payload).encode("utf-8"))

    def source_for(transport):
        return CninfoMarketDisclosureSource(
            transport, monotonic=lambda: 0, sleeper=lambda _: None, timeout_seconds=1,
            document_download_timeout_seconds=1, document_parse_timeout_seconds=1, request_interval_seconds=0,
            document_limits=config.document_limits, extended_document_limits=config.extended_document_limits,
        )

    with runtime.material.keep_wal_open(), RequestsHttpTransport(
        authorize=journal.authorize_request, inspect_response=journal.retain_directory_response,
        execute_request=execute, monotonic=lambda: 0,
    ) as transport:
        source = source_for(transport)
        events = []
        producer = CompanyAnnouncementProducer(
            runtime.inputs, runtime.material, source, scope, sqlite_policy=policy,
            extraction_hash=runtime.facts.extraction_hash, observe_download=events.append,
        )
        budget = CompanySyncBudget(1, 1, 1, 10)
        round_id = journal.begin(scope, (producer.plan,), max_source_calls=budget.max_source_calls)
        journal.start(round_id, CompanySyncFamily.ANNOUNCEMENTS, producer.state(scope))
        initialized = producer.advance(scope, cancel_requested=lambda: False, deadline=budget.deadline)
        journal.finish(round_id, CompanySyncFamily.ANNOUNCEMENTS, initialized)
        partition = producer._partitions[0]
        if child_rows:
            # The split happened only after an ordinary prefix was already saved.
            # The new first-page probe must be replayable even after that prefix is gone.
            page = source_for(Session(payload)).fetch(partition, order="desc")
            digest = CanonicalDigest(partition)
            assert runtime.material.recover_directory_page(partition, replace(page, total=3001, has_more=True),
                                                           scope.cutoff, digest) is None
            runtime.material.commit_page(partition, replace(page, total=2999, has_more=True), scope.cutoff)
            second, = runtime.material.pending_partitions(partition)
            main, star = runtime.material.split_query(second, (DisclosureQuery("shmb"), DisclosureQuery("shkcp")))
            runtime.material.commit_page(main, DisclosurePage(page.rows, 1, False), scope.cutoff)
            assert runtime.material.recover_directory_page(partition, page, scope.cutoff, digest) is None
            if child_rows > 3000:
                for number in range(100):
                    rows = tuple(replace(page.rows[0], identity=f"star-{i}", codes=("688001",), digest=f"{i:064x}")
                                 for i in range(number * 30, number * 30 + 30))
                    child = replace(star, page=number + 1, received_rows=number * 30, expected_rows=3000 if number else None)
                    runtime.material.commit_page(child, DisclosurePage(rows, 3000, number < 99), scope.cutoff)
                changed = replace(page, rows=(replace(page.rows[0], digest="e" * 64),))
                assert runtime.material.recover_directory_page(partition, changed, scope.cutoff, digest) is None
            else:
                runtime.material.commit_page(star, DisclosurePage((), 0, False), scope.cutoff)
            assert runtime.material.disclosure_queries(partition) == ()
            assert producer.state(scope).identity == digest
        journal.start(round_id, CompanySyncFamily.ANNOUNCEMENTS, producer.state(scope))
        if already_accepted:
            result = producer.advance(scope, cancel_requested=lambda: False, deadline=budget.deadline)
            assert result.accepted_inputs == (0 if child_rows else 1)
        else:
            source.fetch(partition, order="desc")
        if terminal:
            journal.finish(round_id, CompanySyncFamily.ANNOUNCEMENTS, CompanySyncStepResult(
                False, False, gaps=("source_attempt_unconfirmed",), failure="source_attempt_unconfirmed",
            ))
        receipt_path = journal.path.with_name(journal.path.name + ".directory-response.json")
        if receipt_fault == "digest":
            receipt_path.write_text(receipt_path.read_text().replace('"content_hash":"', '"content_hash":"x'))
        elif receipt_fault == "missing":
            receipt_path.unlink()

    # The original source now holds a closed transport. Recovery can only use local data.
    restarted = SQLiteCompanySyncRoundJournal(
        journal.path, sqlite_policy=policy, publication_identity=reader.publication_identity,
    )
    if not terminal:
        assert ResumeCompanySyncPendingStep(
            restarted, (producer,), scope, round_id, budget, monotonic=lambda: 0,
            cancel_requested=lambda: False, recover_directory=producer.recover_directory,
        )
    else:
        RunCompanySyncRound(
            restarted, (producer,), scope, budget, monotonic=lambda: 0,
            cancel_requested=lambda: False, recover_directory=producer.recover_directory,
        )
    family = restarted.family(round_id, CompanySyncFamily.ANNOUNCEMENTS)
    assert len(physical) == restarted.source_calls(round_id) == family.source_calls == 1
    if receipt_fault:
        assert family.unknown_attempts == 1 and family.result.failure == "source_attempt_unconfirmed"
        assert runtime.material.pending_partitions(partition) == (partition,)
        return
    assert family.unknown_attempts == 0 and family.result.failure is None
    assert events[-1] == CompanyDisclosureDownloadProgress(
        partition, "reconciled" if child_rows else "recovered", child_rows or 1, child_rows or 1,
    )
    assert family.accepted_inputs == (0 if child_rows else 1) and "source_attempt_unconfirmed" not in family.result.gaps
    assert all(not gap.startswith("directory_response_recovered:") for gap in family.result.gaps)
    assert runtime.material.pending_partitions(partition) == ()
    assert restarted.directory_response(round_id) is None
    with SQLiteSession(restarted.path) as connection:
        assert tuple(connection.run("SELECT attempt,observed,status FROM company_sync_request").require_one()) == (1, 1, 200)
        if terminal:
            history = tuple(connection.run(
                "SELECT failure,gaps FROM company_sync_step WHERE family='announcements' AND step>=2 ORDER BY step",
            ))
            assert history[0][0] == "source_attempt_unconfirmed"
            assert "directory_response_recovered:2" in json.loads(history[1][1])


@pytest.mark.parametrize("terminal,damage,resumed", (
    (False, None, False), (True, None, False), (True, None, True), (True, "bytes", False), (True, "receipt", False),
    (False, "already_adopted", False), (False, "bytes", False),
))
def test_verified_pdf_stream_recovers_original_slot_without_another_get(tmp_path, terminal, damage, resumed):
    runtime, reader, unused, _ = BuildCompanyRuntime(tmp_path)
    unused.close()
    scope = replace(SYNC_SCOPE, families=(CompanySyncFamily.ANNOUNCEMENTS,))
    runtime.initialize(scope.codes, scope.cutoff)
    cfg = CompanySyncConfigurationFixture()
    policies = BuildCompanyDocumentPolicies(cfg, "ocr-test")
    item = Disclosure("cninfo", "original", scope.codes, "关于收到立案告知书的公告", scope.cutoff,
                      "https://static.cninfo.com.cn/finalpage/2026-11-17/original.PDF", "a" * 64)
    runtime.material.register_disclosures((item,))
    raw = CompanyRawFiles(tmp_path / "raw", capacity=cfg.raw_capacity_bytes, analysis_reserve=cfg.raw_analysis_reserve_bytes,
                          free_reserve=1, maximum_document_bytes=cfg.extended_document_limits.max_bytes)
    journal = runtime.journal
    content = b"%PDF-1.4\nstream receipt\n%%EOF"
    calls = []
    if resumed:
        directory = raw.directory(item)
        directory.mkdir(parents=True)
        (directory / "download.part").write_bytes(content[:8])
        (directory / "download.json").write_text(json.dumps({"validator": '"unchanged"'}))

    def execute(request):
        calls.append(request.url)
        if resumed:
            assert dict(request.headers)["Range"] == "bytes=8-"
            return HttpResponse(206, content[8:], (("Content-Range", f"bytes 8-{len(content)-1}/{len(content)}"), ("ETag", '"unchanged"')))
        return HttpResponse(200, content, (("Content-Length", str(len(content))),))

    def interrupt(_attempt):
        raise RuntimeError("interrupted_before_observation")

    with RequestsHttpTransport(authorize=journal.authorize_request, observe=interrupt, execute_request=execute,
                               monotonic=lambda: 0) as transport:
        source = CninfoMarketDisclosureSource(transport, monotonic=lambda: 0, sleeper=lambda _: None, timeout_seconds=1,
            document_download_timeout_seconds=1, document_parse_timeout_seconds=1, request_interval_seconds=0,
            document_limits=cfg.document_limits, extended_document_limits=cfg.extended_document_limits,
            raw_files=raw, text_reserve_bytes=128, ocr_reserve_bytes=128, retain_document_response=journal.retain_document_response)
        producer = CompanyAnnouncementProducer(runtime.inputs, runtime.material, source, scope,
            sqlite_policy=SQLitePolicyFixture(), extraction_hash=runtime.facts.extraction_hash, configuration=cfg,
            policies=policies, wall_clock=lambda: scope.cutoff)
        phase = CompanySyncPhaseState(CanonicalDigest((item, policies)), True)
        round_id = journal.begin(scope, (producer.plan,), max_source_calls=1)
        journal.start(round_id, CompanySyncFamily.ANNOUNCEMENTS, phase)
        with pytest.raises(RuntimeError, match="interrupted_before_observation"):
            source.download_document(item, attempt_limit=1)
        if terminal:
            journal.finish(round_id, CompanySyncFamily.ANNOUNCEMENTS, CompanySyncStepResult(
                False, False, failure="source_attempt_unconfirmed", gaps=("source_attempt_unconfirmed",)))
        if damage == "bytes":
            (raw.directory(item) / "download.part").write_bytes(content.replace(b"receipt", b"corrupt"))
        elif damage == "receipt":
            journal.path.with_name(journal.path.name + ".document-response.json").write_text("{}")
        elif damage == "already_adopted":
            runtime.material.commit_document(item, CompanyDocumentExtraction(ISSUER_INVESTIGATION, "text", hashlib.sha256(content).digest(), "test_text"),
                                             scope.cutoff)
            (raw.directory(item) / "download.part").unlink()
        restarted = SQLiteCompanySyncRoundJournal(journal.path, sqlite_policy=SQLitePolicyFixture(),
                                                   publication_identity=reader.publication_identity)
        RunCompanySyncRound(restarted, (producer,), scope, CompanySyncBudget(1, 1, 1, 10), monotonic=lambda: 0,
                            cancel_requested=lambda: False, recover_document=producer.recover_document)
        result = restarted.family(round_id, CompanySyncFamily.ANNOUNCEMENTS)
        assert result.source_calls == len(calls) == 1
        rejected = damage in ("bytes", "receipt")
        assert result.unknown_attempts == int(rejected)
        assert result.result.failure == ("source_attempt_unconfirmed" if rejected else None)
        assert result.accepted_inputs == int(damage == "already_adopted")
        recovered = raw.local(item)
        assert (recovered.payload_hash if recovered else None) == (None if damage else hashlib.sha256(content).digest())
        if not rejected:
            with SQLiteSession(journal.path) as ledger:
                assert tuple(ledger.run("SELECT observed,status FROM company_sync_request").require_one()) == (1, 206 if resumed else 200)


@pytest.mark.parametrize("has_valid", (True, False))
def test_observed_required_get_recovers_between_text_commit_and_reproof_registration(tmp_path, has_valid):
    runtime, reader, transport, physical = BuildCompanyRuntime(tmp_path)
    scope = replace(SYNC_SCOPE, families=(CompanySyncFamily.ANNOUNCEMENTS,))
    runtime.initialize(scope.codes, scope.cutoff)
    runtime.material.set_population(scope.codes)
    notice = CommitAnnouncement(runtime, ISSUER_INVESTIGATION)
    body_hash = hashlib.sha256(ISSUER_INVESTIGATION.encode()).digest()
    pdf_hash = b"p" * 32
    if has_valid:
        receipt = CompanyInputReceipt(notice.source, notice.identity, notice.codes[0], notice.digest,
            runtime.facts.extraction_hash, body_hash, scope.cutoff, "valid")
        runtime.normalized.publish_prepared(scope.codes, reader.read(scope.codes), (), (receipt,), (), scope.cutoff,
            sources=((notice.identity, notice.source),), field_rules_hash=CompanyFieldProofRulesHash())
    with SQLiteSession(runtime.material.path) as collected:
        collected.run("""INSERT INTO company_material_dependencies SELECT id,?,record_hash,body_hash,?,'risk','conclusion_unverified'
            FROM disclosures WHERE source_key=?""", (notice.codes[0], runtime.facts.extraction_hash, notice.identity))
    cfg = CompanySyncConfigurationFixture()
    source = CninfoMarketDisclosureSource(transport, monotonic=lambda: 0, sleeper=lambda _: None, timeout_seconds=1,
        document_download_timeout_seconds=1, document_parse_timeout_seconds=1, request_interval_seconds=0,
        document_limits=cfg.document_limits, extended_document_limits=cfg.extended_document_limits,
        raw_files=CompanyRawFiles(tmp_path / "raw", capacity=cfg.raw_capacity_bytes, analysis_reserve=cfg.raw_analysis_reserve_bytes,
            free_reserve=1, maximum_document_bytes=cfg.extended_document_limits.max_bytes), text_reserve_bytes=128, ocr_reserve_bytes=128)
    producer = CompanyAnnouncementProducer(runtime.inputs, runtime.material, source, scope,
        sqlite_policy=SQLitePolicyFixture(), extraction_hash=runtime.facts.extraction_hash, configuration=cfg,
        policies=BuildCompanyDocumentPolicies(cfg, "ocr-test"), wall_clock=lambda: scope.cutoff)
    journal = runtime.journal
    round_id = journal.begin(scope, (producer.plan,), max_source_calls=1)
    state_hash = CanonicalDigest((notice, body_hash.hex(), pdf_hash.hex()))
    journal.start(round_id, CompanySyncFamily.ANNOUNCEMENTS, CompanySyncPhaseState(state_hash, True))
    with transport:
        transport.execute(HttpRequest("GET", notice.url, 1))
    journal.finish(round_id, CompanySyncFamily.ANNOUNCEMENTS, CompanySyncStepResult(
        False, False, gaps=("source_attempt_unconfirmed",), failure="source_attempt_unconfirmed"))
    RunCompanySyncRound(journal, (producer,), scope, CompanySyncBudget(1, 1, 1, 10), monotonic=lambda: 0,
                        cancel_requested=lambda: False, recover_document=producer.recover_document)
    family = journal.family(round_id, CompanySyncFamily.ANNOUNCEMENTS)
    assert len(physical) == family.source_calls == 1
    assert family.accepted_inputs == int(has_valid)
    assert family.result.failure == (None if has_valid else "source_attempt_unconfirmed")
    assert len(runtime.inputs.pending_recovered(scope.identity)) == int(has_valid)
    assert runtime.inputs.task_done(scope.identity, "announcements", "document:" + state_hash) == has_valid
