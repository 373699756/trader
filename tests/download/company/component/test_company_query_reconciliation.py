"""An intraday directory can acquire a row after split queries are complete."""

import json
from dataclasses import replace
from datetime import timedelta
from urllib.parse import parse_qsl, urlencode

import pytest

from tests.helpers.download.company.company_sources import Session
from tests.helpers.download.company.sync_scope import SYNC_SCOPE
from tests.helpers.download.company.sync_runtime import BuildCompanyRuntime
from tests.helpers.download.company_resources import CninfoMarketDisclosureSourceFixture
from tests.helpers.shared.configuration import SQLitePolicyFixture
from trader.download.application.company_sync import RunCompanySyncRound
from trader.download.domain.company_evidence import (
    CompanyDocumentExtraction,
    CompanyInputValidationFailure,
    Disclosure,
    DisclosurePage,
    DisclosurePartition,
    DisclosureQuery,
    DisclosureSecurity,
)
from trader.download.domain.company_sync import CompanyDisclosureDownloadProgress, CompanyDownloadIssue, CompanySyncBudget, CompanySyncFamily
from trader.download.infra.company_announcement_preparation import (
    IsCompanyAnnouncementDirectoryComplete,
    ReadCompanyAnnouncementCoverage,
)
from trader.download.infra.company_disclosure_source import DecodeCninfoDirectoryResponse
from trader.download.infra.company_sync_producers import CompanyAnnouncementProducer
from trader.infra.http_contracts import HttpResponse
from trader.infra.http_transport import RequestsHttpTransport
from trader.infra.serialization.canonical_codec import CanonicalDigest
from trader.infra.sqlite_connection import SQLiteSession, SQLiteTransaction


def test_directory_and_field_preflight_require_the_same_cutoff_receipt(tmp_path):
    runtime, _, transport, _ = BuildCompanyRuntime(tmp_path)
    cutoff = SYNC_SCOPE.cutoff + timedelta(hours=10)
    runtime.initialize(SYNC_SCOPE.codes, cutoff)
    today = cutoff.date()
    window = DisclosurePartition("sse", today - timedelta(days=365), today)
    with (
        transport,
        SQLiteSession(runtime.material.path) as raw,
        SQLiteTransaction(raw),
        SQLiteSession(runtime.facts.path) as formal,
    ):
        raw.run(
            "INSERT INTO coverage VALUES('sse',?,?,?)",
            (window.start.isoformat(), (today - timedelta(days=1)).isoformat(), cutoff.isoformat()),
        )
        for offset in (-1, 1, 0):
            observed = cutoff + timedelta(minutes=offset)
            raw.run(
                "INSERT OR REPLACE INTO coverage VALUES('sse',?,?,?)",
                (today.isoformat(), today.isoformat(), observed.isoformat()),
            )
            fields = ReadCompanyAnnouncementCoverage(
                raw,
                formal,
                SYNC_SCOPE.codes,
                cutoff,
                runtime.facts.extraction_hash,
                lambda: None,
            )
            assert fields[SYNC_SCOPE.codes[0]].directory_complete is (offset == 0)
            assert IsCompanyAnnouncementDirectoryComplete(raw, window, cutoff) is (offset == 0)
        for delta in (timedelta(days=-1), timedelta(seconds=1)):
            raw.run(
                "UPDATE coverage SET checked_at=? WHERE start_date=?",
                ((cutoff + delta).isoformat(), window.start.isoformat()),
            )
            assert not IsCompanyAnnouncementDirectoryComplete(raw, window, cutoff)


def test_only_a_new_sample_of_a_closed_day_replans_issuer_queries(tmp_path):
    runtime, _, transport, _ = BuildCompanyRuntime(tmp_path)
    cutoff = SYNC_SCOPE.cutoff
    runtime.initialize(SYNC_SCOPE.codes, cutoff)
    index = runtime.material
    parent = DisclosurePartition("sse", cutoff.date(), cutoff.date())
    issuer = DisclosureSecurity(SYNC_SCOPE.codes[0], "gssh0600001")
    notice = Disclosure("cninfo", "morning", SYNC_SCOPE.codes, "上午公告", cutoff, "", "a" * 64)
    index.register_partition(parent, cutoff, daily=True)
    child, = index.split_query(parent, (DisclosureQuery("shmb", (issuer,)),))
    index.commit_page(child, DisclosurePage((notice,), 2, True), cutoff)
    later = cutoff + timedelta(minutes=10)
    index.register_partition(parent, later, daily=True)
    second, = index.disclosure_queries(parent)
    assert second == replace(child, page=2, received_rows=1, expected_rows=2)
    other = replace(notice, identity="afternoon", digest="b" * 64)
    index.commit_page(second, DisclosurePage((other,), 2, False), cutoff)
    result = index.commit_query_coverage(parent, DisclosurePage((notice, other), 2, False), cutoff)
    assert result.complete and result.accepted_inputs == 0
    index.register_partition(parent, cutoff)
    assert not index.pending_partitions(parent)
    index.register_partition(parent, later, daily=True)
    assert index.pending_partitions(parent) == (parent,)
    assert index.disclosure_queries(parent, include_completed=True) is None
    with SQLiteSession(index.path) as db:
        assert db.run("SELECT COUNT(*) FROM coverage").require_one()[0] == 0
        assert db.run("SELECT COUNT(*) FROM disclosure_query_contracts WHERE scope<>''").require_one()[0] == 0
        assert db.run("SELECT COUNT(*) FROM disclosure_codes").require_one()[0] == 2
    index.commit_page(parent, DisclosurePage((other,), 1, False), later)
    with SQLiteSession(index.path) as db:
        key, = db.run("SELECT source_key FROM disclosures JOIN disclosure_codes ON disclosure_id=id").require_one()
        assert key == other.identity
    transport.close()


def test_latest_sync_reads_new_days_separately_then_fill_resumes_annual_range(tmp_path, monkeypatch):
    runtime, _, transport, _ = BuildCompanyRuntime(tmp_path)
    cutoff = SYNC_SCOPE.cutoff
    runtime.initialize(SYNC_SCOPE.codes, cutoff)
    index = runtime.material
    prior = cutoff - timedelta(days=4)
    parent = DisclosurePartition("sse", prior.date(), prior.date())
    index.register_partition(parent, prior)
    child, = index.split_query(parent, (DisclosureQuery("shmb"),))
    empty = DisclosurePage((), 0, False)
    index.commit_page(child, empty, prior)
    assert index.commit_query_coverage(parent, empty, prior).complete
    requested = []
    original = runtime._official_source.fetch

    def fetch(partition, *, order):
        requested.append(partition)
        return original(partition, order=order)

    monkeypatch.setattr(runtime._official_source, "fetch", fetch)
    budget = CompanySyncBudget(None, None, None, float("inf"))
    with transport:
        result = runtime.run(
            SYNC_SCOPE.codes,
            cutoff,
            budget,
            monotonic=lambda: 0,
            cancel_requested=lambda: False,
            latest_only=True,
        )
        assert result.latest.ready
        days = (cutoff.date() - timedelta(days=i) for i in range(5))
        assert requested == [DisclosurePartition("sse", day, day) for day in days]
        requested.clear()
        runtime.run(SYNC_SCOPE.codes, cutoff, budget, monotonic=lambda: 0, cancel_requested=lambda: False)
    assert requested == [
        DisclosurePartition("sse", cutoff.date() - timedelta(days=365), prior.date() - timedelta(days=1))
    ]


def test_corrected_parent_sample_invalidates_child_body_with_same_notice_id(tmp_path):
    runtime, _, transport, requests = BuildCompanyRuntime(tmp_path)
    cutoff = SYNC_SCOPE.cutoff
    runtime.initialize(SYNC_SCOPE.codes, cutoff)
    index = runtime.material
    parent = DisclosurePartition("sse", cutoff.date(), cutoff.date())
    notice = Disclosure("cninfo", "same-id", SYNC_SCOPE.codes, "普通公告", cutoff, "old.pdf", "a" * 64)
    corrected = replace(notice, url="new.pdf", digest="b" * 64)
    with transport:
        index.register_partition(parent, cutoff)
        child, = index.split_query(parent, (DisclosureQuery("shmb"),))
        index.commit_page(child, DisclosurePage((notice,), 1, False), cutoff)
        text = CompanyDocumentExtraction("公告正文" * 30, "text", b"a" * 32, "text")
        assert index.commit_document(notice, text, cutoff)
        page = DisclosurePage((corrected,), 1, False)
        result = index.commit_query_coverage(parent, page, cutoff)
        with SQLiteSession(index.path) as db:
            assert tuple(db.run("SELECT url,record_hash,body_checked,body_hash FROM disclosures").require_one()) == (
                corrected.url, corrected.digest, 0, None,
            )
            assert db.run("SELECT count(*) FROM document_extractions").require_one()[0] == 0
        assert not index.commit_document(notice, text, cutoff)
        assert not requests and not index.pending_partitions(parent)
        assert result.complete and result.accepted_inputs == 1 and not result.reconciled
        assert index.recover_directory_page(parent, page, cutoff, CanonicalDigest(parent)) == result


@pytest.mark.parametrize("total", (0, 1))
def test_single_page_parent_reread_reports_an_accepted_page_even_when_empty(tmp_path, monkeypatch, total):
    runtime, _, transport, requests = BuildCompanyRuntime(tmp_path)
    cutoff = SYNC_SCOPE.cutoff
    runtime.initialize(SYNC_SCOPE.codes, cutoff)
    index = runtime.material
    events = []
    producer = CompanyAnnouncementProducer(
        runtime.inputs, index, runtime._official_source, SYNC_SCOPE, sqlite_policy=SQLitePolicyFixture(),
        extraction_hash=runtime.facts.extraction_hash, observe_download=events.append,
    )
    notice = Disclosure("cninfo", "one", SYNC_SCOPE.codes, "公告", cutoff, "", "a" * 64)
    page = DisclosurePage((replace(notice, digest="b" * 64),) if total else (), total, False)
    monkeypatch.setattr(runtime._official_source, "fetch", lambda partition, *, order: page)
    with transport:
        producer.advance(SYNC_SCOPE, cancel_requested=lambda: False, deadline=10)
        parent = producer._partitions[0]
        child, = index.split_query(parent, (DisclosureQuery("shmb"),))
        index.commit_page(child, DisclosurePage((notice,), 1, False), cutoff)
        step = producer.advance(SYNC_SCOPE, cancel_requested=lambda: False, deadline=10)
        assert step.accepted_inputs == total and step.source_calls == 1
        assert events[-1] == CompanyDisclosureDownloadProgress(parent, "accepted", total, total)
        assert not any(isinstance(event, CompanyDownloadIssue) for event in events)
        replay = index.recover_directory_page(parent, page, cutoff, CanonicalDigest(parent))
        assert replay.complete and not replay.reconciled and replay.accepted_inputs == total
        assert not requests and not index.pending_partitions(parent)


def test_parent_sample_rejects_contradictory_counts_and_duplicate_links_before_and_after_coverage(tmp_path):
    runtime, _, transport, requests = BuildCompanyRuntime(tmp_path)
    cutoff = SYNC_SCOPE.cutoff
    runtime.initialize(SYNC_SCOPE.codes, cutoff)
    index = runtime.material
    parent = DisclosurePartition("sse", cutoff.date(), cutoff.date())
    digest = CanonicalDigest(parent)
    raw = [{"announcementId": str(i), "secCode": SYNC_SCOPE.codes[0], "announcementTitle": "公告",
            "announcementTime": int(cutoff.timestamp() * 1000)} for i in range(31)]
    session = Session({"totalRecordNum": 2, "announcements": raw[:2], "hasMore": False})
    source = CninfoMarketDisclosureSourceFixture(session, monotonic=lambda: 0, sleeper=lambda _: None)
    valid = source.fetch(parent, order="desc")
    body = urlencode(session.requests[0]["data"]).encode("ascii")
    session.payload = {"totalRecordNum": 1, "hasMore": False,
                       "announcements": [{**raw[0], "secCode": "600001,600001"}]}
    with pytest.raises(CompanyInputValidationFailure, match="cninfo_duplicate_page_links"):
        source.fetch(parent, order="desc")
    assert DecodeCninfoDirectoryResponse(body, HttpResponse(200, json.dumps(session.payload).encode())) is None
    invalid = []
    for ids, total, more in (((), 2, False), ((0,), 2, False), ((0, 1), 2, True), ((0, 0), 2, False),
                             (tuple(range(31)), 31, False)):
        session.payload = {"totalRecordNum": total, "announcements": [raw[i] for i in ids], "hasMore": more}
        with pytest.raises(CompanyInputValidationFailure):
            source.fetch(parent, order="desc")
        response = HttpResponse(200, json.dumps(session.payload).encode())
        assert DecodeCninfoDirectoryResponse(body, response, children_complete=lambda _: True) is None
        rows = tuple(replace(valid.rows[i % 2], identity=str(i)) for i in ids)
        invalid.append(DisclosurePage(rows, total, more))
    with transport:
        index.register_partition(parent, cutoff)
        child, = index.split_query(parent, (DisclosureQuery("shmb"),))
        with pytest.raises(CompanyInputValidationFailure, match="cninfo_query_incomplete"):
            index.commit_query_coverage(parent, valid, cutoff)
        index.commit_page(child, valid, cutoff)
        for page in invalid:
            assert index.recover_directory_page(parent, page, cutoff, digest) is None
            with pytest.raises(CompanyInputValidationFailure):
                index.commit_query_coverage(parent, page, cutoff)
            with pytest.raises(CompanyInputValidationFailure):
                index.refresh_disclosure_query(replace(child, expected_rows=page.total), page)
        assert index.pending_partitions(parent) == (parent,) and index.disclosure_queries(parent) == ()
        with SQLiteSession(index.path) as db:
            assert db.run("SELECT count(*) FROM coverage").require_one()[0] == 0
            assert db.run("SELECT count(*) FROM disclosure_query_rows").require_one()[0] == 2
        assert index.commit_query_coverage(parent, valid, cutoff).reconciled
        assert index.recover_directory_page(parent, valid, cutoff, digest).reconciled
        for page in invalid:
            assert index.recover_directory_page(parent, page, cutoff, digest) is None
        with SQLiteSession(index.path) as db:
            db.run("UPDATE disclosure_queries SET received_rows=1")
        assert index.recover_directory_page(parent, valid, cutoff, digest) is None
        assert not requests


def test_parent_requires_every_issuer_link_of_a_shared_child_record(tmp_path):
    runtime, _, transport, _ = BuildCompanyRuntime(tmp_path)
    cutoff = SYNC_SCOPE.cutoff
    runtime.initialize(SYNC_SCOPE.codes, cutoff)
    index = runtime.material
    parent = DisclosurePartition("sse", cutoff.date(), cutoff.date())
    notice = Disclosure("cninfo", "shared", ("600001", "600002"), "公告", cutoff, "", "a" * 64)
    page = DisclosurePage((notice,), 1, False)
    with transport:
        index.register_partition(parent, cutoff)
        child, = index.split_query(parent, (DisclosureQuery("shmb"),))
        index.commit_page(child, page, cutoff)
        with SQLiteSession(index.path) as db:
            db.run("DELETE FROM disclosure_query_rows WHERE code='600002'")
        # The surviving link contains the same serialized record key. It cannot
        # prove both links, so this bounded parent must be accepted directly.
        result = index.commit_query_coverage(parent, page, cutoff)
        assert result.complete and not result.reconciled and result.accepted_inputs == 1
        with SQLiteSession(index.path) as db:
            assert db.run("SELECT count(*) FROM disclosure_codes").require_one()[0] == 2


def test_over_limit_issuer_probe_resumes_without_coverage_then_reconciles_the_exact_union(tmp_path):
    runtime, _, unused, _ = BuildCompanyRuntime(tmp_path)
    unused.close()
    scope = replace(SYNC_SCOPE, families=(CompanySyncFamily.ANNOUNCEMENTS,))
    runtime.initialize(scope.codes, scope.cutoff)
    index, journal = runtime.material, runtime.journal
    current = DisclosureSecurity("600001", "same-issuer")
    historical = DisclosureSecurity("900901", "same-issuer")
    requests = []

    def send(request):
        form = dict(parse_qsl(request.body.decode(), keep_blank_values=True))
        requests.append((form["plate"], form["stock"]))
        if form["stock"]:
            assert form["stock"] == "900901,same-issuer"
        row = {"announcementId": "missing", "secCode": historical.code, "orgId": historical.org_id,
               "announcementTitle": "历史公告", "announcementTime": int(scope.cutoff.timestamp() * 1000)}
        total = 1 if form["stock"] else 3001
        return HttpResponse(200, json.dumps({"totalRecordNum": total, "hasMore": total > 1, "announcements": [row]}).encode())

    with RequestsHttpTransport(
        monotonic=lambda: 0, authorize=journal.authorize_request, observe=journal.observe_attempt,
        inspect_response=journal.retain_directory_response, execute_request=send,
    ) as transport:
        source = CninfoMarketDisclosureSourceFixture(transport, monotonic=lambda: 0, sleeper=lambda _: None)
        producer = CompanyAnnouncementProducer(
            runtime.inputs, index, source, scope, sqlite_policy=SQLitePolicyFixture(), extraction_hash=runtime.facts.extraction_hash,
        )
        producer.advance(scope, cancel_requested=lambda: False, deadline=10)
        parent = producer._partitions[0]
        child, = index.split_query(parent, (DisclosureQuery("shmb", (current,)),))
        for page in range(100):
            rows = tuple(Disclosure("cninfo", f"known-{n}", scope.codes, "公告", scope.cutoff, "", f"{n:064x}")
                         for n in range(page * 30, page * 30 + 30))
            index.commit_page(child, DisclosurePage(rows, 3000, page < 99), scope.cutoff)
            if page < 99:
                child, = index.disclosure_queries(parent)

        # Interrupt after the observed probe, before saving a query or acknowledging the parent step.
        round_id = journal.begin(scope, (producer.plan,), max_source_calls=10)
        journal.start(round_id, producer.plan.family, producer.state(scope))
        source.fetch(parent, order="desc")
        assert source.repair_queries(parent, (current,), missing_rows=1) == (DisclosureQuery("shmb", (historical,)),)
        receipt = journal.directory_response(round_id)
        assert receipt and producer.recover_directory(scope, replace(receipt, state_hash=CanonicalDigest(child))) is None

        def run(steps):
            result = RunCompanySyncRound(
                journal, (producer,), scope, CompanySyncBudget(steps, 10, steps, 10),
                monotonic=lambda: 0, cancel_requested=lambda: False, recover_directory=producer.recover_directory,
            )
            return result.families[0]

        restored = run(1)
        assert restored.source_calls == 2 and restored.accepted_inputs == restored.unknown_attempts == 0
        assert index.disclosure_queries(parent) == () and index.pending_partitions(parent) == (parent,)
        repaired = run(1)
        assert repaired.source_calls == 4 and repaired.accepted_inputs == 0 and repaired.result.failure is None
        added, = index.disclosure_queries(parent)
        assert added.query == DisclosureQuery("shmb", (historical,))
        with SQLiteSession(index.path) as db:
            assert db.run("SELECT count(*) FROM coverage").require_one()[0] == 0
            assert db.run("SELECT count(*) FROM disclosure_query_rows").require_one()[0] == 3000
        assert run(1).accepted_inputs == 1 and index.pending_partitions(parent) == (parent,)
        final = run(1)
        assert final.source_calls == len(requests) == 6 and final.unknown_attempts == 0
        assert final.accepted_inputs == 1 and final.result.accepted_inputs == 0 and final.result.failure is None
        assert not index.pending_partitions(parent) and requests[-1] == ("sh", "")


@pytest.mark.parametrize("with_members", (True, False))
def test_over_limit_live_parent_with_missing_child_rows_reports_a_rejected_step(tmp_path, monkeypatch, with_members):
    runtime, _, transport, requests = BuildCompanyRuntime(tmp_path)
    scope = replace(SYNC_SCOPE, families=(CompanySyncFamily.ANNOUNCEMENTS,))
    runtime.initialize(scope.codes, scope.cutoff)
    index = runtime.material
    producer = CompanyAnnouncementProducer(
        runtime.inputs, index, runtime._official_source, scope, sqlite_policy=SQLitePolicyFixture(),
        extraction_hash=runtime.facts.extraction_hash,
    )
    notice = Disclosure("cninfo", "one", scope.codes, "公告", scope.cutoff, "", "a" * 64)
    original = runtime._official_source.fetch

    def fetch(partition, *, order):
        original(partition, order=order)
        return DisclosurePage((notice,), 3001, True)

    monkeypatch.setattr(runtime._official_source, "fetch", fetch)
    if with_members:
        monkeypatch.setattr(runtime._official_source, "repair_queries", lambda *args, **kwargs: ())
    with transport:
        producer.advance(scope, cancel_requested=lambda: False, deadline=10)
        parent = producer._partitions[0]
        members = (DisclosureSecurity(scope.codes[0], "current"),) if with_members else ()
        child, = index.split_query(parent, (DisclosureQuery("shmb", members),))
        index.commit_page(child, DisclosurePage((notice,), 1, False), scope.cutoff)
        result = RunCompanySyncRound(
            runtime.journal, (producer,), scope, CompanySyncBudget(1, 1, 1, 10),
            monotonic=lambda: 0, cancel_requested=lambda: False,
        )
        family, = result.families
        assert family.result.failure == "cninfo_query_coverage_mismatch"
        assert family.accepted_inputs == 0 and family.source_calls == len(requests) == 1
        assert index.pending_partitions(parent) == (parent,) and index.disclosure_queries(parent) == ()
        with SQLiteSession(index.path) as db:
            assert db.run("SELECT count(*) FROM coverage").require_one()[0] == 0
            assert db.run("SELECT count(*) FROM disclosure_query_rows").require_one()[0] == 1


@pytest.mark.parametrize("total", (0, 1, 31))
def test_reconciled_parent_replays_only_matching_coverage_without_counting_child_rows(tmp_path, total):
    runtime, _, transport, requests = BuildCompanyRuntime(tmp_path)
    cutoff = SYNC_SCOPE.cutoff
    runtime.initialize(SYNC_SCOPE.codes, cutoff)
    index = runtime.material
    parent = DisclosurePartition("sse", cutoff.date(), cutoff.date())
    rows = tuple(Disclosure("cninfo", f"id-{number}", SYNC_SCOPE.codes, "公告", cutoff, "", f"{number:064x}")
                 for number in range(total))
    page = DisclosurePage(rows[:30], total, total > 30)
    digest = CanonicalDigest(parent)
    with transport:
        index.register_partition(parent, cutoff)
        child, = index.split_query(parent, (DisclosureQuery("shmb"),))
        index.commit_page(child, page, cutoff)
        if page.has_more:
            last, = index.disclosure_queries(parent)
            index.commit_page(last, DisclosurePage(rows[30:], total, False), cutoff)
        accepted = index.recover_directory_page(parent, page, cutoff, digest)
        replay = index.recover_directory_page(parent, page, cutoff, digest)
        assert accepted == replay and replay.complete and replay.accepted_inputs == 0
        assert not requests and not index.pending_partitions(parent)
        assert index.recover_directory_page(parent, page, cutoff, "wrong") is None
        assert index.recover_directory_page(parent, page, cutoff + timedelta(seconds=1), digest) is None
        assert index.recover_directory_page(parent, replace(page, total=total + 1), cutoff, digest) is None
        if rows:
            edited = replace(page, rows=(replace(rows[0], digest="e" * 64), *page.rows[1:]))
            assert index.recover_directory_page(parent, edited, cutoff, digest) is None
        with SQLiteSession(index.path) as db:
            db.run("DELETE FROM coverage")
        assert index.recover_directory_page(parent, page, cutoff, digest) is None


@pytest.mark.parametrize("total", (31, 3000))
def test_completed_child_union_resumes_parent_from_exact_saved_response(tmp_path, total):
    runtime, _, transport, requests = BuildCompanyRuntime(tmp_path)
    cutoff = SYNC_SCOPE.cutoff
    runtime.initialize(SYNC_SCOPE.codes, cutoff)
    index = runtime.material
    parent = DisclosurePartition("sse", cutoff.date(), cutoff.date())
    index.register_partition(parent, cutoff)
    child, = index.split_query(parent, (DisclosureQuery("shmb"),))
    rows = tuple(Disclosure("cninfo", f"announcement-{number}", SYNC_SCOPE.codes, "普通公告", cutoff, "", f"{number:064x}")
                 for number in range(31))
    index.commit_page(child, DisclosurePage(rows[:30], 30, False), cutoff)
    assert index.disclosure_queries(parent) == ()
    head = DisclosurePage(rows[:30], total, True)
    with transport:
        assert index.recover_directory_page(parent, head, cutoff, "wrong") is None
        result = index.recover_directory_page(parent, head, cutoff, CanonicalDigest(parent))
        assert not result.complete and result.accepted_inputs == 30
        assert index.recover_directory_page(parent, head, cutoff, CanonicalDigest(parent)) == result
        assert not requests and index.disclosure_queries(parent) is None
        with SQLiteSession(index.path) as db:
            assert db.run("SELECT count(*) FROM coverage").require_one()[0] == 0
            assert db.run("SELECT count(*) FROM disclosure_query_rows").require_one()[0] == 30
        second, = index.pending_partitions(parent)
        assert second == replace(parent, page=2, expected_rows=total, received_rows=30)
        if total == 3000:
            return
        # A separate temporary transport cooldown must not discard the saved parent cursor.
        old_retry = cutoff + timedelta(minutes=15)
        short_retry = cutoff + timedelta(seconds=1)
        index.defer_partition(second, old_retry)
        index.partition_failure(second, "source_timeout")
        assert index.partition_retry(second, drift_retry_by=short_retry).retry_at == old_retry
        index.partition_failure(second, "cninfo_partition_changed")
        assert index.partition_retry(second, drift_retry_by=short_retry).retry_at == short_retry
        assert index.partition_retry(second).retry_at == short_retry
        assert index.disclosure_queries(parent) is None
        index.commit_page(second, DisclosurePage(rows[30:], 31, False), cutoff)
    with SQLiteSession(index.path) as db:
        assert db.run("SELECT count(*) FROM coverage").require_one()[0] == 1
        assert db.run("SELECT count(*) FROM disclosure_codes").require_one()[0] == 31
    assert not index.pending_partitions(parent)
