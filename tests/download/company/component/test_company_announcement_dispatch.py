"""Announcement work selection, pacing and dispatch against isolated supplier fixtures."""

from dataclasses import replace
from datetime import timedelta

import pytest

from tests.helpers.download.company.announcement_material import (
    ISSUER_INVESTIGATION,
    OPTION_UNLOCK_NOTICE,
    OPTION_UNLOCK_TITLE,
    CommitAnnouncement,
    RunAnnouncementRound,
)
from tests.helpers.download.company.sync_runtime import BuildCompanyRuntime
from tests.helpers.download.company.sync_scope import SYNC_SCOPE
from tests.helpers.download.configuration import CompanySyncConfigurationFixture
from tests.helpers.shared.configuration import SQLitePolicyFixture
from trader.download.application.company_sync import RunCompanySyncRound
from trader.download.domain.company_events import CompanyDataState
from trader.download.domain.company_evidence import (
    BuildCompanyDocumentPolicies,
    CompanyDocumentExtraction,
    CompanyDocumentFailure,
    CompanyRatio,
    Disclosure,
    DisclosurePage,
    DisclosurePartition,
    StructuredCompanyPage,
    StructuredCompanyQuery,
)
from trader.download.domain.company_sync import CompanySyncBudget, CompanySyncFamily
from trader.download.entrypoints.company_evidence_progress import CompanyRoundProgress
from trader.download.entrypoints.sync_progress import SyncProgress
from trader.download.infra.company_http import CheckCompanyResponse
from trader.download.infra.company_raw_files import CompanyRawFiles
from trader.download.infra.company_sync_producers import CompanyAnnouncementProducer
from trader.download.infra.terminal_progress import RenderProgress
from trader.infra.http_contracts import HttpResponse
from trader.infra.http_transport import RequestsHttpTransport
from trader.infra.serialization.canonical_codec import CanonicalDigest
from trader.infra.sqlite_connection import SQLiteSession


@pytest.mark.parametrize("scenario", ("text", "parse_failure", "ocr", "resume_ocr", "ocr_low_quality"))
def test_new_original_dispatch_uses_one_attempt_and_continues_after_parser_failure(tmp_path, scenario):
    runtime, _, _, _ = BuildCompanyRuntime(tmp_path)
    runtime.initialize(SYNC_SCOPE.codes, SYNC_SCOPE.cutoff)
    item = Disclosure("cninfo", "new", SYNC_SCOPE.codes, "关于收到立案告知书的公告", SYNC_SCOPE.cutoff - timedelta(days=1), "https://example.test/new.PDF", "a" * 64)
    runtime.material.register_disclosures((item,))
    calls = []
    routes = []
    cached = scenario in {"resume_ocr", "ocr_low_quality"}

    class Source:
        def document_ready(self, disclosure):
            return cached

        def document_payload_hash(self, disclosure):
            return b"p" * 32 if cached else None

        def download_document(self, disclosure, *, attempt_limit):
            calls.append((disclosure.identity, attempt_limit))

        def extract_document(self, disclosure, *, route):
            routes.append(route)
            if scenario == "parse_failure":
                raise CompanyDocumentFailure("disclosure_document_text_empty")
            if scenario in {"ocr", "resume_ocr", "ocr_low_quality"}:
                if route == "standard":
                    raise CompanyDocumentFailure("disclosure_document_ocr_required")
                assert route == "ocr"
                if scenario == "ocr_low_quality":
                    raise CompanyDocumentFailure("disclosure_document_ocr_low_quality")
                return CompanyDocumentExtraction(ISSUER_INVESTIGATION, "ocr", b"p" * 32, "test_ocr", 95)
            return CompanyDocumentExtraction(ISSUER_INVESTIGATION, "text", b"p" * 32, "test_text")

    config = CompanySyncConfigurationFixture()
    policies = BuildCompanyDocumentPolicies(config, "ocr-test", text_identity="text-test")
    if cached:
        prior = "disclosure_document_ocr_required"
        runtime.material.document_failure(item, policies.standard, prior, SYNC_SCOPE.cutoff, SYNC_SCOPE.cutoff + timedelta(days=1))
        runtime.inputs.complete_task(SYNC_SCOPE.identity, "new_announcement_document", CanonicalDigest((item, policies)), 0, CanonicalDigest(prior))
    producer = CompanyAnnouncementProducer(runtime.inputs, runtime.material, Source(), SYNC_SCOPE,
        sqlite_policy=SQLitePolicyFixture(), extraction_hash=runtime.facts.extraction_hash, configuration=config,
        policies=policies, wall_clock=lambda: SYNC_SCOPE.cutoff)
    producer.advance(SYNC_SCOPE, cancel_requested=lambda: False, deadline=100)
    state = producer.state(SYNC_SCOPE)
    assert state.source_required is (not cached)
    result = producer.advance(SYNC_SCOPE, cancel_requested=lambda: False, deadline=100)
    assert calls == ([] if cached else [("new", 1)]) and result.can_continue and result.source_calls == int(not cached)
    assert routes == (["standard"] if scenario in {"text", "parse_failure"} else ["standard", "ocr"])
    error = {"parse_failure": "disclosure_document_text_empty", "ocr_low_quality": "disclosure_document_ocr_low_quality"}.get(scenario)
    assert result.failure == error
    assert ("announcement_document_failed" in result.gaps) == (error is not None)
    with SQLiteSession(runtime.material.path) as connection:
        row = connection.run("SELECT body_checked,body_retained FROM disclosures WHERE source_key='new'").require_one()
        assert tuple(row) == ((0, 0) if error else (1, 1))
        assert [row[0] for row in connection.run("SELECT failure FROM document_retries")] == ([error] if error else [])


@pytest.mark.parametrize(("prior_check", "denied"), [(False, False), (True, False), (False, True)])
def test_latest_announcements_cover_increment_fetch_current_and_preserve_year_cursor(tmp_path, prior_check, denied):
    from trader.download.domain.company_evidence import CompanySourceFailure

    runtime, _, _, _ = BuildCompanyRuntime(tmp_path)
    scope = SYNC_SCOPE
    runtime.initialize(scope.codes, scope.cutoff)
    today = scope.cutoff.date()
    prior = scope.cutoff - timedelta(days=2)
    historical_day = today - timedelta(days=340)
    historical_backfill = DisclosurePartition("sse", historical_day, historical_day)
    backfilled_at = prior - timedelta(days=1)
    runtime.material.register_partition(historical_backfill, backfilled_at)
    runtime.material.commit_page(historical_backfill, DisclosurePage((), 0, False), backfilled_at)
    if prior_check:
        older = scope.cutoff - timedelta(days=100)
        unrelated = DisclosurePartition("sse", older.date(), older.date())
        runtime.material.register_partition(unrelated, older)
        runtime.material.commit_page(unrelated, DisclosurePage((), 0, False), older)
        partition = DisclosurePartition("sse", prior.date(), prior.date())
        runtime.material.register_partition(partition, prior)
        runtime.material.commit_page(partition, DisclosurePage((), 0, False), prior)
    current = Disclosure("cninfo", "current-notice", scope.codes, "关于收到立案告知书的公告", scope.cutoff,
        "https://example.test/current.pdf", "a" * 64)
    historical = replace(current, identity="old-notice", published_at=scope.cutoff - timedelta(days=90))
    revised = replace(historical, identity="known-revised", digest="c" * 64)
    runtime.material.register_disclosures((historical, revised))
    with SQLiteSession(runtime.material.path, sqlite_policy=SQLitePolicyFixture()) as raw:
        raw.run("""INSERT INTO company_material_dependencies SELECT id,?, ?,?,?, 'risk','risk_material_missing'
            FROM disclosures WHERE source_key=?""",
            (scope.codes[0], "b" * 64, b"x" * 32, runtime.facts.extraction_hash, revised.identity))
    pages, downloads = [], []

    class Source:
        def fetch(self, partition, *, order):
            pages.append((partition.start, partition.end))
            docs = (current,) if partition.end == today else ()
            return DisclosurePage(docs, len(docs), False)

        def document_ready(self, item):
            return False

        def document_payload_hash(self, item):
            return None

        def download_document(self, item, *, attempt_limit):
            downloads.append(item.identity)
            if denied and item.identity == revised.identity:
                raise CompanySourceFailure("access_denied", status_code=403)

        def extract_document(self, item, **kwargs):
            return CompanyDocumentExtraction(ISSUER_INVESTIGATION, "text", b"p" * 32, "test_text")

    config = CompanySyncConfigurationFixture()
    def producer(latest):
        return CompanyAnnouncementProducer(runtime.inputs, runtime.material, Source(), scope, sqlite_policy=SQLitePolicyFixture(),
            extraction_hash=runtime.facts.extraction_hash, configuration=config,
            policies=BuildCompanyDocumentPolicies(config, "ocr-test", text_identity="text-test"),
            wall_clock=lambda: scope.cutoff, latest_only=latest)

    latest = producer(True)
    full = producer(False)
    assert latest.plan == full.plan
    latest.prepare_latest_coverage(scope)
    if prior_check:
        assert runtime.material.pending_partitions(unrelated) == ()
        assert runtime.material.pending_partitions(partition) == (partition,)
        with SQLiteSession(runtime.material.path) as raw:
            assert raw.run("SELECT checked_at FROM coverage WHERE market='sse' AND end_date=?",
                           (unrelated.end.isoformat(),)).require_one()[0] == older.isoformat()
    for _ in range(12):
        if latest.latest_inputs_settled(scope):
            break
        latest.advance(scope, cancel_requested=lambda: False, deadline=100)
        latest = producer(True)
        latest.freeze_latest_window(scope)
    assert latest.latest_inputs_settled(scope) and latest.latest_inputs_complete(scope) is (not denied)
    assert sorted(downloads) == sorted((revised.identity, current.identity))
    if denied:
        result = latest.advance(scope, cancel_requested=lambda: False, deadline=100)
        assert result.deferred and result.gaps == ("latest_announcement_original_unverified",)
    first = prior.date() if prior_check else today
    covered = {a + timedelta(days=i) for a, b in pages for i in range((b - a).days + 1)}
    assert covered == {first + timedelta(days=i) for i in range((today - first).days + 1)}
    following = replace(scope, cutoff=scope.cutoff + timedelta(days=3))
    # A subsequent historical reconciliation can replace the provisional coverage timestamp.
    with SQLiteSession(runtime.material.path, sqlite_policy=SQLitePolicyFixture()) as raw:
        raw.run("UPDATE coverage SET checked_at=? WHERE market='sse' AND end_date=?",
                ((scope.cutoff + timedelta(days=1)).isoformat(), today.isoformat()))
    assert runtime.inputs.freeze_latest_announcement_windows(following.identity, following.cutoff, ("sse",)) == (
        DisclosurePartition("sse", today, following.cutoff.date()),)
    full.advance(scope, cancel_requested=lambda: False, deadline=100)
    assert runtime.material.pending_partitions(DisclosurePartition("sse", today, today)) == ()
    assert runtime.material.pending_partitions(DisclosurePartition("sse", today - timedelta(days=365), today))


def test_explicit_annual_backfill_after_latest_resumes_the_old_left_edge_page(tmp_path):
    runtime, _, _, _ = BuildCompanyRuntime(tmp_path)
    old = SYNC_SCOPE
    scope = replace(old, cutoff=old.cutoff + timedelta(days=1))
    runtime.initialize(old.codes, old.cutoff)
    material = runtime.material
    edge = DisclosurePartition("sse", old.cutoff.date() - timedelta(days=365),
                               old.cutoff.date() - timedelta(days=1))
    row = Disclosure("cninfo", "left-first", old.codes, "公告", old.cutoff - timedelta(days=2),
                     "https://example.test/left.pdf", "a" * 64)
    material.register_partition(edge, old.cutoff)
    material.commit_page(edge, DisclosurePage((row,), 2, True), old.cutoff)
    fetched = []

    class Source:
        def fetch(self, partition, *, order):
            fetched.append(partition)
            if partition.start == edge.start:
                return DisclosurePage((replace(row, identity="left-second", digest="b" * 64),), 2, False)
            return DisclosurePage((), 0, False)

    def producer(latest):
        return CompanyAnnouncementProducer(runtime.inputs, material, Source(), scope, sqlite_policy=SQLitePolicyFixture(),
            extraction_hash=runtime.facts.extraction_hash, latest_only=latest)
    latest = producer(True)
    for _ in range(5):
        if latest.latest_inputs_complete(scope):
            break
        latest.advance(scope, cancel_requested=lambda: False, deadline=100)
    assert latest.latest_inputs_complete(scope) and all(item.start == scope.cutoff.date() for item in fetched)
    full = producer(False)
    for _ in range(5):
        full.advance(scope, cancel_requested=lambda: False, deadline=100)
        if fetched[-1].start == edge.start:
            break
    assert fetched[-1] == replace(edge, page=2, expected_rows=2, received_rows=1)
    with SQLiteSession(material.path) as raw:
        assert raw.run("SELECT received_rows,is_complete FROM partitions WHERE market=? AND start_date=? AND end_date=?",
                       ("sse", edge.start.isoformat(), edge.end.isoformat())).require_one()[:] == (2, 1)


def test_raw_quota_rejection_reports_the_reservation_before_network_dispatch(tmp_path):
    runtime, _, _, _ = BuildCompanyRuntime(tmp_path)
    runtime.initialize(SYNC_SCOPE.codes, SYNC_SCOPE.cutoff)
    item = Disclosure("cninfo", "quota", SYNC_SCOPE.codes, "关于收到立案告知书的公告", SYNC_SCOPE.cutoff,
        "https://example.test/quota.PDF", "a" * 64)
    runtime.material.register_disclosures((item,))
    raw = CompanyRawFiles(tmp_path / "raw", capacity=1000, analysis_reserve=200, free_reserve=10,
        maximum_document_bytes=1000)
    messages = []
    progress = CompanyRoundProgress(SyncProgress(messages.append, lambda: 0.0), lambda: 0.0)

    class Source:
        def document_ready(self, disclosure):
            return False

        def download_document(self, disclosure, *, attempt_limit):
            with raw.reserve(raw.directory(disclosure), 801):
                pytest.fail("request must not be dispatched")

    config = CompanySyncConfigurationFixture()
    producer = CompanyAnnouncementProducer(runtime.inputs, runtime.material, Source(), SYNC_SCOPE,
        sqlite_policy=SQLitePolicyFixture(), extraction_hash=runtime.facts.extraction_hash, configuration=config,
        policies=BuildCompanyDocumentPolicies(config, "ocr-test", text_identity="text-test"),
        wall_clock=lambda: SYNC_SCOPE.cutoff, observe_download=lambda event: progress.download(event, None))
    producer.advance(SYNC_SCOPE, cancel_requested=lambda: False, deadline=100)
    result = producer.advance(SYNC_SCOPE, cancel_requested=lambda: False, deadline=100)
    assert not result.can_continue and result.source_calls == 0
    assert result.gaps == ("company_raw_capacity_unavailable",)
    line = RenderProgress(messages[-1])
    for detail in ("[download_headroom]", "本次申请 801", "原件占用 0/1000", "已预约 0（含分析 0）",
                   "分析预留 200", "磁盘可用", "最低保留 10", "本次材料未接纳"):
        assert detail in line
    assert str(tmp_path) not in line


def test_ocr_timeout_budget_survives_restart_and_reopens_only_for_changed_ocr_policy(tmp_path):
    runtime, _, _, _ = BuildCompanyRuntime(tmp_path)
    scope = SYNC_SCOPE
    runtime.initialize(scope.codes, scope.cutoff)
    item = Disclosure("cninfo", "scan", scope.codes, "关于收到立案告知书的公告", scope.cutoff - timedelta(days=1),
        "https://example.test/scan.pdf", "a" * 64)
    runtime.material.register_disclosures((item,))
    config = CompanySyncConfigurationFixture()
    policies = BuildCompanyDocumentPolicies(config, "ocr-test")
    attempts = []

    class Source:
        def document_payload_hash(self, disclosure):
            return b"p" * 32

        def document_ready(self, disclosure):
            return True

        def extract_document(self, disclosure, *, route):
            if route == "standard":
                raise CompanyDocumentFailure("disclosure_document_ocr_required")
            attempts.append(route)
            if len(attempts) <= 2:
                raise CompanyDocumentFailure("disclosure_document_ocr_timeout", payload_hash=b"p" * 32)
            return CompanyDocumentExtraction(ISSUER_INVESTIGATION, "ocr", b"p" * 32, "verified", 95)

    def producer(now, policy):
        return CompanyAnnouncementProducer(runtime.inputs, runtime.material, Source(), scope,
            sqlite_policy=SQLitePolicyFixture(), extraction_hash=runtime.facts.extraction_hash, configuration=config,
            policies=policy, wall_clock=lambda: now)

    first = producer(scope.cutoff, policies)
    first.advance(scope, cancel_requested=lambda: False, deadline=100)
    today = scope.cutoff.date()
    for window in (DisclosurePartition("sse", today, today),
                   DisclosurePartition("sse", today - timedelta(days=365), today - timedelta(days=1))):
        rows = (item,) if window.start <= item.published_at.date() <= window.end else ()
        runtime.material.commit_page(window, DisclosurePage(rows, len(rows), False), scope.cutoff)
    assert first.advance(scope, cancel_requested=lambda: False, deadline=100).failure == "disclosure_document_ocr_timeout"
    assert not producer(scope.cutoff, policies).state(scope).local_input_verified
    later = scope.cutoff + timedelta(seconds=config.document_transient_retry_seconds)
    result = producer(later, policies).advance(scope, cancel_requested=lambda: False, deadline=100)
    assert result.failure == "disclosure_document_ocr_timeout_exhausted"
    assert runtime.material.document_ocr_timeouts(item, policies.ocr_retry) == 2
    assert not producer(later + timedelta(days=5), policies).state(scope).local_input_verified
    assert attempts == ["ocr", "ocr"]
    changed = producer(later, BuildCompanyDocumentPolicies(config, "different-engine"))
    assert changed.state(scope).local_input_verified
    result = changed.advance(scope, cancel_requested=lambda: False, deadline=100)
    assert result.accepted_inputs == 1 and result.source_calls == 0
    assert runtime.material.document_retry(item, policies.standard) is None


@pytest.mark.parametrize(("failure", "delay"), (
    ("temporary", 900.0), ("repeated", 5.0), ("unavailable", 900.0),
    ("directory_timeout", 900.0), ("directory_599", 5.0), ("directory_limit", 900.0),
))
def test_same_round_document_and_directory_cooldowns_keep_other_work_and_clear_recovered_errors(tmp_path, failure, delay):
    from trader.download.domain.company_evidence import CompanySourceFailure

    runtime, _, _, _ = BuildCompanyRuntime(tmp_path)
    scope = replace(SYNC_SCOPE, families=(CompanySyncFamily.ANNOUNCEMENTS,))
    runtime.initialize(scope.codes, scope.cutoff)
    item = Disclosure("cninfo", "retry-doc", scope.codes, "关于收到立案告知书的公告", scope.cutoff - timedelta(days=1),
        "https://example.test/retry.pdf", "a" * 64)
    runtime.material.register_disclosures((item,))
    clock = [0.0]
    downloads, pages = [], []

    class Source:
        def document_payload_hash(self, disclosure):
            return None
        def document_ready(self, disclosure):
            return False
        def download_document(self, disclosure, *, attempt_limit):
            downloads.append(clock[0])
            if failure == "unavailable":
                raise CompanyDocumentFailure("disclosure_document_unavailable")
            if failure == "repeated" and len(downloads) <= 4 or failure == "temporary" and len(downloads) == 1:
                raise CompanySourceFailure("http_transport_error")
        def extract_document(self, disclosure, **kwargs):
            return CompanyDocumentExtraction(ISSUER_INVESTIGATION, "text", b"p" * 32, "test_text")
        def fetch(self, partition, *, order):
            pages.append((partition, clock[0]))
            if failure == "directory_timeout" and len(pages) == 1:
                raise CompanySourceFailure("timeout")
            if failure == "directory_limit" and len(pages) == 1:
                raise CompanySourceFailure("rate_limited")
            if failure == "directory_599" and len(pages) == 1:
                raise CompanySourceFailure("http_error", status_code=599)
            rows = (item,) if partition.start <= item.published_at.date() <= partition.end else ()
            return DisclosurePage(rows, len(rows), False)

    config = replace(CompanySyncConfigurationFixture(), document_transient_retry_seconds=delay)
    policies = BuildCompanyDocumentPolicies(config, "ocr-test", text_identity="text-test")

    def sleep(seconds):
        assert (delay == 5 or failure == "directory_timeout") and pages and downloads
        clock[0] += seconds
        assert clock[0] <= 5 * config.document_transient_retry_seconds

    def run():
        producer = CompanyAnnouncementProducer(runtime.inputs, runtime.material, Source(), scope,
            sqlite_policy=SQLitePolicyFixture(), extraction_hash=runtime.facts.extraction_hash, configuration=config,
            policies=policies, wall_clock=lambda: scope.cutoff + timedelta(seconds=clock[0]))
        return RunCompanySyncRound(runtime.journal, (producer,), scope, CompanySyncBudget(None, None, None, float("inf")),
            monotonic=lambda: clock[0], cancel_requested=lambda: False, sleeper=sleep, transient_retry_seconds=delay)

    result = run()
    if failure in ("temporary", "directory_limit"):
        original = result.round_id
        assert result.needs_retry and clock[0] == 0 and downloads == [0] and len(pages) == 2
        assert result.families[0].result.retry_after_seconds == delay
        clock[0] = delay / 2
        early = run()
        assert early.round_id == original and early.families[0].result.retry_after_seconds == delay / 2
        assert downloads == [0] and len(pages) == 2
        clock[0] = delay
        result = run()
        assert result.round_id == original
    family, = result.families
    with SQLiteSession(runtime.material.path) as connection:
        checked = connection.run("SELECT body_checked FROM disclosures WHERE source_key=?", (item.identity,)).require_one()[0]
    if failure == "unavailable":
        assert downloads == [0] and clock[0] == 0 and not checked
        assert not family.result.can_continue and family.result.failure == "disclosure_document_unavailable"
    elif failure == "repeated":
        assert downloads == [n * config.document_transient_retry_seconds for n in range(5)] and checked
        assert family.result.failure is None and "announcement_retry_pending" not in family.result.gaps
    else:
        assert checked and family.result.failure is None and "announcement_document_failed" not in family.result.gaps
        assert clock[0] == (30 if failure == "directory_timeout" else config.document_transient_retry_seconds)
        if failure in ("directory_timeout", "directory_599", "directory_limit"):
            assert len(pages) == 3 and pages[0][0] == pages[2][0] and downloads == [0]
            assert pages[1][0] != pages[0][0] and pages[1][1] == 0 and pages[2][1] == clock[0]
        else:
            assert downloads == [0, config.document_transient_retry_seconds] and all(at == 0 for _, at in pages)


def test_repeated_pdf_rejections_pause_only_remote_bodies_and_survive_restart(tmp_path):
    runtime, _, fixture_transport, _ = BuildCompanyRuntime(tmp_path)
    fixture_transport.close()
    scope = replace(SYNC_SCOPE, families=(CompanySyncFamily.ANNOUNCEMENTS,))
    runtime.initialize(scope.codes, scope.cutoff)
    items = tuple(
        Disclosure(
            "cninfo",
            str(index),
            scope.codes,
            "关于收到立案告知书的公告",
            scope.cutoff,
            f"https://static.cninfo.com.cn/finalpage/2026-11-17/{index}.PDF",
            str(index) * 64,
        )
        for index in range(1, 9)
    )
    runtime.material.register_disclosures(items)
    config = replace(CompanySyncConfigurationFixture(), document_transient_retry_seconds=90)
    policies = BuildCompanyDocumentPolicies(config, "ocr-test")
    journal = runtime.journal
    elapsed = 0
    downloads, extracted, pages = [], [], []

    def respond(request):
        if request.method == "POST":
            pages.append(request.url)
            return HttpResponse(200, b"ok")
        downloads.append(request.url)
        if len(downloads) in (1, 2, 4, 5, 6):
            return HttpResponse(555, b"")
        return HttpResponse(200, b"%PDF-fixture")

    class Source:
        def fetch(self, partition, *, order):
            transport.post("https://www.cninfo.com.cn/new/hisAnnouncement/query", timeout=1)
            return DisclosurePage(items, len(items), False)

        def document_ready(self, item):
            return item == items[-1]

        def document_payload_hash(self, item):
            return b"p" * 32 if self.document_ready(item) else None

        def download_document(self, item, *, attempt_limit):
            assert attempt_limit == 1
            CheckCompanyResponse(transport.get(item.url, timeout=1))

        def extract_document(self, item, *, route):
            extracted.append(item.identity)
            return CompanyDocumentExtraction(ISSUER_INVESTIGATION, "text", b"p" * 32, "test_text")

    def run():
        producer = CompanyAnnouncementProducer(
            runtime.inputs,
            runtime.material,
            Source(),
            scope,
            sqlite_policy=SQLitePolicyFixture(),
            extraction_hash=runtime.facts.extraction_hash,
            configuration=config,
            policies=policies,
            wall_clock=lambda: scope.cutoff + timedelta(seconds=elapsed),
            latest_only=True,
        )
        producer.restore_document_cooldown(journal.recent_document_rejections())
        return RunCompanySyncRound(
            journal,
            (producer,),
            scope,
            CompanySyncBudget(30, None, None, float("inf")),
            monotonic=lambda: elapsed,
            cancel_requested=lambda: False,
            sleeper=lambda _: pytest.fail("long cooldown should return for resumption"),
        )

    with RequestsHttpTransport(
        authorize=journal.authorize_request, observe=journal.observe_attempt, execute_request=respond, monotonic=lambda: 0,
    ) as transport:
        paused = run()
        assert paused.needs_retry and paused.families[0].result.retry_after_seconds == 90
        assert "cninfo_document_cooldown" in paused.families[0].result.gaps
        messages = []
        progress = CompanyRoundProgress(SyncProgress(messages.append, lambda: 0), lambda: 0)
        progress.advance(paused.families[0])
        assert "巨潮正文连续返回 HTTP 555" in RenderProgress(messages[-1])
        assert downloads == [item.url for item in items[:6]]
        assert extracted == ["3", "8"] and len(pages) == 1
        assert runtime.material.document_retry(items[6], policies.standard) is None
        elapsed = 45
        early = run()
        assert early.round_id == paused.round_id and early.families[0].result.retry_after_seconds == 45
        assert journal.source_calls(paused.round_id) == 7
        elapsed = 90
        resumed = run()
        assert downloads == [item.url for item in items[:7]] and extracted == ["3", "8", "7"]
        assert "cninfo_document_cooldown" not in resumed.families[0].result.gaps
        assert journal.recent_document_rejections() == ()
        assert journal.source_calls(paused.round_id) == 8
        assert runtime.material.document_retry(items[0], policies.standard).failure == "http_555"


def test_directory_timeout_short_retry_survives_restart_then_uses_long_cooldown(tmp_path):
    from tests.helpers.download.company_resources import CninfoMarketDisclosureSourceFixture
    from trader.infra.http_contracts import HttpTimeout

    runtime, _, original, _ = BuildCompanyRuntime(tmp_path)
    original.close()
    scope = replace(SYNC_SCOPE, families=(CompanySyncFamily.ANNOUNCEMENTS,))
    runtime.initialize(scope.codes, scope.cutoff)
    config = replace(CompanySyncConfigurationFixture(), document_transient_retry_seconds=900)
    clock = [0.0]
    calls = []

    def sleep(seconds):
        clock[0] += seconds

    def execute(request):
        calls.append((request.body, clock[0]))
        if request.body == calls[0][0]:
            if len(calls) <= 3:
                raise HttpTimeout("fixture")
            if len(calls) <= 7:
                return HttpResponse(504, b"")
        return HttpResponse(200, b'{"totalRecordNum":0,"hasMore":false,"announcements":[]}')

    def run(limit=None):
        journal = runtime.journal
        with RequestsHttpTransport(
            authorize=journal.authorize_request, observe=journal.observe_attempt,
            execute_request=execute, monotonic=lambda: clock[0],
        ) as transport:
            source = CninfoMarketDisclosureSourceFixture(transport, monotonic=lambda: clock[0], sleeper=sleep)
            producer = CompanyAnnouncementProducer(
                runtime.inputs, runtime.material, source, scope, sqlite_policy=SQLitePolicyFixture(),
                extraction_hash=runtime.facts.extraction_hash, configuration=config,
                wall_clock=lambda: scope.cutoff + timedelta(seconds=clock[0]),
            )
            return RunCompanySyncRound(
                journal, (producer,), scope, CompanySyncBudget(limit, None, None, float("inf")),
                monotonic=lambda: clock[0], cancel_requested=lambda: False, sleeper=sleep,
            )

    first = run(2)
    assert first.budget_exhausted and len(calls) == 3 and clock[0] == 6
    second = run()
    assert second.round_id == first.round_id and second.families[0].result.retry_after_seconds == 900
    assert len(calls) == 7 and calls[3][0] != calls[0][0]
    assert [at for body, at in calls if body == calls[0][0]] == [0, 2, 6, 36, 38, 42]
    assert run().round_id == first.round_id and len(calls) == 7
    sleep(900)
    final = run()
    assert final.round_id == first.round_id and calls[-1] == (calls[0][0], 942)
    assert final.families[0].source_calls == len(calls) == 8 and final.families[0].unknown_attempts == 0
    assert final.families[0].result.failure is None and "announcement_directory_retry" not in final.families[0].result.gaps


@pytest.mark.parametrize("with_unlock", (False, True))
def test_risk_and_observed_unlock_originals_share_turns_without_starving_directory(tmp_path, with_unlock):
    runtime, _, _, _ = BuildCompanyRuntime(tmp_path)
    codes = tuple(f"600{index:03d}" for index in range(1, 130))
    scope = replace(SYNC_SCOPE, codes=codes)
    runtime.initialize(scope.codes, scope.cutoff)
    items = (
        Disclosure("cninfo", "positive", (codes[0],), "关于回购股份进展的公告",
            scope.cutoff - timedelta(days=1), "https://example.test/positive.PDF", "a" * 64),
        Disclosure("cninfo", "investigation", (codes[-2],), "关于立案调查及控股股东自愿承诺不减持的公告",
            scope.cutoff - timedelta(days=3), "https://example.test/investigation.PDF", "b" * 64),
        Disclosure("cninfo", "reduction-ended", (codes[-1],), "关于持股5%以上股东提前终止减持计划的公告",
            scope.cutoff - timedelta(days=2), "https://example.test/reduction-ended.PDF", "c" * 64),
        Disclosure("cninfo", "commitment", (codes[0],), "关于控股股东自愿承诺不减持公司股份的公告",
            scope.cutoff - timedelta(days=1), "https://example.test/commitment.PDF", "d" * 64),
        Disclosure("cninfo", "unlock", (codes[1],), OPTION_UNLOCK_TITLE,
            scope.cutoff - timedelta(days=4), "https://example.test/unlock.PDF", "e" * 64),
        Disclosure("cninfo", "date-only", (codes[1],), OPTION_UNLOCK_TITLE,
            scope.cutoff.replace(hour=0, minute=0, second=0, microsecond=0), "https://example.test/date-only.PDF", "f" * 64),
    )
    runtime.material.register_disclosures(items)
    day = scope.cutoff.date() + timedelta(days=10)
    observed_code = codes[1] if with_unlock else codes[0]
    runtime.inputs.accept_ratios(scope.identity, StructuredCompanyQuery("unlock", scope.cutoff.date(), day),
        StructuredCompanyPage("unlock", 1, 1, 1, ratios=(CompanyRatio(observed_code, day, 12),)), scope.cutoff)
    calls = []

    class Source:
        def document_ready(self, disclosure):
            return False

        def document_payload_hash(self, disclosure):
            return None

        def download_document(self, disclosure, *, attempt_limit):
            assert attempt_limit == 1
            calls.append(disclosure.identity)

        def extract_document(self, disclosure, **kwargs):
            return CompanyDocumentExtraction(ISSUER_INVESTIGATION, "text", b"p" * 32, "test_text")

        def fetch(self, partition, *, order):
            calls.append(partition)
            rows = tuple(sorted(
                (item for item in items if partition.start <= item.published_at.date() <= partition.end),
                key=lambda item: item.published_at,
                reverse=True,
            ))
            return DisclosurePage(rows, len(rows), False)

    config = CompanySyncConfigurationFixture()
    policies = BuildCompanyDocumentPolicies(config, "ocr-test", text_identity="text-test")
    producer = CompanyAnnouncementProducer(
        runtime.inputs,
        runtime.material,
        Source(),
        scope,
        sqlite_policy=SQLitePolicyFixture(),
        extraction_hash=runtime.facts.extraction_hash,
        configuration=config,
        policies=policies,
        wall_clock=lambda: scope.cutoff,
    )
    producer.advance(scope, cancel_requested=lambda: False, deadline=100)
    assert producer.state(scope).identity == CanonicalDigest((items[2], policies))
    producer.advance(scope, cancel_requested=lambda: False, deadline=100)
    first_partition = producer._partitions[0]
    assert producer.state(scope).identity == CanonicalDigest(first_partition)
    # A fresh producer must honor both the saved directory turn and the next document class.
    producer = CompanyAnnouncementProducer(runtime.inputs, runtime.material, Source(), scope,
        sqlite_policy=SQLitePolicyFixture(), extraction_hash=runtime.facts.extraction_hash,
        configuration=config, policies=policies, wall_clock=lambda: scope.cutoff)
    for _ in range(6 if with_unlock else 5):
        result = producer.advance(scope, cancel_requested=lambda: False, deadline=100)
        assert result.can_continue and result.source_calls == 1
    second_turn = "unlock" if with_unlock else "investigation"
    assert calls == ["reduction-ended", first_partition, second_turn, producer._partitions[1],
        *(["investigation"] if with_unlock else []), "commitment", "positive"]


@pytest.mark.parametrize("material", ("outside", "retained", "stale", "missing"))
def test_required_original_recovery_only_reads_its_distinct_frozen_issuers(tmp_path, monkeypatch, material):
    from trader.download.infra import company_sync_producers

    runtime, _, _, _ = BuildCompanyRuntime(tmp_path)
    scope = replace(SYNC_SCOPE, codes=("600001", "600002", "600003"))
    runtime.initialize(scope.codes, scope.cutoff)
    codes = ("600004",) if material == "outside" else ("600004", "600001", "600001", "600002")
    for index, code in enumerate(codes):
        item = CommitAnnouncement(runtime, ISSUER_INVESTIGATION, code=code, key=f"dependency-{index}")
        with SQLiteSession(runtime.material.path) as connection:
            connection.run("""INSERT INTO company_material_dependencies
                SELECT id,?,record_hash,body_hash,?,'risk','conclusion_unverified' FROM disclosures WHERE source_key=?""",
                (code, runtime.facts.extraction_hash, item.identity))
            if code == "600004" or (code == "600001" and material in {"stale", "missing"}):
                connection.run("UPDATE disclosures SET body_retained=0 WHERE source_key=?", (item.identity,))
            if code == "600001" and material == "stale":
                connection.run("""UPDATE document_extractions SET record_hash=?
                    WHERE disclosure_id=(SELECT id FROM disclosures WHERE source_key=?)""", ("e" * 64, item.identity))
    inspected = []
    real_recovery = company_sync_producers.ReadCompanyFieldRecovery

    def read_recovery(formal, collected, requested, *args, **kwargs):
        inspected.append(requested)
        return real_recovery(formal, collected, requested, *args, **kwargs)

    monkeypatch.setattr(company_sync_producers, "ReadCompanyFieldRecovery", read_recovery)
    configuration = CompanySyncConfigurationFixture()
    producer = CompanyAnnouncementProducer(runtime.inputs, runtime.material, runtime._official_source, scope,
        sqlite_policy=SQLitePolicyFixture(), extraction_hash=runtime.facts.extraction_hash,
        current_codes=("600002",), configuration=configuration, wall_clock=lambda: scope.cutoff,
        policies=BuildCompanyDocumentPolicies(configuration, "ocr-test", text_identity="text-test"))
    assert producer._document(scope) is None
    assert inspected == ([("600001",)] if material == "missing" else [])


def test_supplemental_unlock_original_dispatch_requires_the_same_scope_issuer_observation(tmp_path):
    runtime, reader, transport, physical = BuildCompanyRuntime(tmp_path)
    scope = SYNC_SCOPE
    runtime.initialize(scope.codes, scope.cutoff)
    notice = Disclosure(
        "cninfo", "supplemental-unlock", scope.codes, OPTION_UNLOCK_TITLE, scope.cutoff - timedelta(days=1),
        "https://example.test/unlock.PDF", "b" * 64,
    )
    calls = []

    class Source:
        def document_payload_hash(self, disclosure):
            return None

        def document_ready(self, disclosure):
            return False

        def download_document(self, disclosure, *, attempt_limit):
            assert attempt_limit == 1
            calls.append(disclosure.identity)

        def extract_document(self, disclosure, **kwargs):
            return CompanyDocumentExtraction(OPTION_UNLOCK_NOTICE, "text", b"p" * 32, "test_text")

    configuration = CompanySyncConfigurationFixture()
    policies = BuildCompanyDocumentPolicies(configuration, "ocr-test", text_identity="text-test")
    producer = CompanyAnnouncementProducer(
        runtime.inputs, runtime.material, Source(), scope,
        sqlite_policy=SQLitePolicyFixture(), extraction_hash=runtime.facts.extraction_hash,
        configuration=configuration, policies=policies, wall_clock=lambda: scope.cutoff,
    )
    producer.advance(scope, cancel_requested=lambda: False, deadline=100)
    for partition in producer._partitions:
        rows = (notice,) if partition.start <= notice.published_at.date() <= partition.end else ()
        runtime.material.commit_page(partition, DisclosurePage(rows, len(rows), False), scope.cutoff)
    assert not producer.state(scope).source_required

    day = scope.cutoff.date() + timedelta(days=10)
    observation = CompanyRatio(scope.codes[0], day, 0.0242738391)
    runtime.inputs.accept_ratios(
        scope.identity, StructuredCompanyQuery("unlock", scope.cutoff.date(), day),
        StructuredCompanyPage("unlock", 1, 1, 1, ratios=(observation,)), scope.cutoff,
    )
    assert producer.state(scope).identity == CanonicalDigest((notice, policies))
    result = producer.advance(scope, cancel_requested=lambda: False, deadline=100)
    assert result.source_calls == 1 and calls == [notice.identity]

    RunAnnouncementRound(runtime, transport)
    fact, = reader.read(scope.codes)
    assert fact.unlock_state is CompanyDataState.PARTIAL
    assert fact.unlock_schedule == (replace(observation, ratio_pct=0.024),)
    assert fact.unlock_checked_at is None and fact.unlock_coverage_end is None
    assert physical == []


def test_latest_unlock_dispatch_fetches_undated_originals_for_known_release(tmp_path):
    runtime, _, _, _ = BuildCompanyRuntime(tmp_path)
    scope = SYNC_SCOPE
    runtime.initialize(scope.codes, scope.cutoff)
    day = scope.cutoff.date() + timedelta(days=10)
    template = Disclosure("cninfo", "dated", scope.codes, f"{day}{OPTION_UNLOCK_TITLE}", scope.cutoff - timedelta(days=20),
                          "https://example.test/dated.PDF", "a" * 64)
    cached = replace(template, identity="cached", title=OPTION_UNLOCK_TITLE, digest="b" * 64)
    unrelated = replace(template, identity="unrelated", title=f"{day + timedelta(days=1)}{OPTION_UNLOCK_TITLE}", digest="c" * 64)
    undated = replace(template, identity="undated", title=OPTION_UNLOCK_TITLE.replace("限售", "限 售"), digest="d" * 64)
    runtime.material.register_disclosures((template, cached, unrelated, undated))
    runtime.inputs.accept_ratios(scope.identity, StructuredCompanyQuery("unlock", scope.cutoff.date(), day),
        StructuredCompanyPage("unlock", 1, 1, 1, ratios=(CompanyRatio(scope.codes[0], day, 12),)), scope.cutoff)
    reads, downloads = [], []

    class Source:
        def fetch(self, partition, *, order):
            return DisclosurePage((), 0, False)

        def document_payload_hash(self, item):
            return b"p" * 32 if item == cached else None

        def document_ready(self, item):
            return item == cached

        def download_document(self, item, *, attempt_limit):
            downloads.append(item.identity)

        def extract_document(self, item, **kwargs):
            reads.append(item.identity)
            return CompanyDocumentExtraction(OPTION_UNLOCK_NOTICE, "text", b"p" * 32, "test_text")

    config = CompanySyncConfigurationFixture()
    producer = CompanyAnnouncementProducer(runtime.inputs, runtime.material, Source(), scope, sqlite_policy=SQLitePolicyFixture(),
        extraction_hash=runtime.facts.extraction_hash, configuration=config, policies=BuildCompanyDocumentPolicies(config, "ocr"),
        wall_clock=lambda: scope.cutoff, latest_only=True)
    for _ in range(8):
        if producer.latest_inputs_complete(scope):
            break
        producer.advance(scope, cancel_requested=lambda: False, deadline=100)
    assert producer.latest_inputs_complete(scope)
    assert set(reads) == {"cached", "dated", "undated"} and downloads == ["dated", "undated"]


def test_summary_and_empty_schedule_share_ratio_turn_without_using_pre_close_balance(tmp_path):
    runtime, _, _, _ = BuildCompanyRuntime(tmp_path)
    scope = SYNC_SCOPE
    runtime.initialize(scope.codes, scope.cutoff)
    stamp = scope.cutoff - timedelta(days=4)
    title = "关于公司全体股东股份质 押情况汇总公告"
    notice = Disclosure("cninfo", "summary", scope.codes, title, stamp.replace(hour=16),
                        "https://example.test/summary.PDF", "a" * 64)
    early = replace(notice, identity="before_close", published_at=stamp.replace(hour=14), digest="b" * 64)
    schedule = replace(notice, identity="schedule", title="关于公司限售股份解禁安排公告",
                       published_at=stamp.replace(hour=10), digest="c" * 64)
    runtime.material.register_disclosures((early, schedule))
    config = CompanySyncConfigurationFixture()
    producer = CompanyAnnouncementProducer(runtime.inputs, runtime.material, runtime._official_source, scope,
        sqlite_policy=SQLitePolicyFixture(), extraction_hash=runtime.facts.extraction_hash, configuration=config,
        policies=BuildCompanyDocumentPolicies(config, "ocr"), wall_clock=lambda: scope.cutoff, latest_only=True)
    producer.freeze_latest_window(scope)
    assert producer._new_document(scope, priority_only=True, prefer_unlock=True) == schedule
    runtime.inputs.freeze_pledge_day(scope.identity, stamp.date(), scope.cutoff)
    runtime.inputs.accept_ratios(scope.identity, StructuredCompanyQuery("pledge", stamp.date(), stamp.date()),
        StructuredCompanyPage("pledge", 1, 1, 1, ratios=(CompanyRatio(scope.codes[0], stamp.date(), 0),)), scope.cutoff)
    assert producer._new_document(scope, priority_only=False, prefer_unlock=True) == schedule
    runtime.material.register_disclosures((notice,))
    assert producer._new_document(scope, priority_only=True, prefer_unlock=True) == notice


@pytest.mark.parametrize("guard", ("other_stock", "multi_stock", "future", "expired", "other_source", "ineligible"))
def test_new_original_dispatch_never_crosses_issuer_time_or_source_scope(tmp_path, guard):
    runtime, _, _, _ = BuildCompanyRuntime(tmp_path)
    runtime.initialize(SYNC_SCOPE.codes, SYNC_SCOPE.cutoff)
    codes = ("600002",) if guard == "other_stock" else ("600001", "600002") if guard == "multi_stock" else SYNC_SCOPE.codes
    when = SYNC_SCOPE.cutoff + timedelta(days=1) if guard == "future" else SYNC_SCOPE.cutoff - timedelta(days=366 if guard == "expired" else 1)
    item = Disclosure("issuer_disclosure" if guard == "other_source" else "cninfo", "outside", codes,
        "关于收到立案告知书的公告", when, "https://example.test/outside.PDF", "b" * 64)
    runtime.material.register_disclosures((item,))
    config = CompanySyncConfigurationFixture()

    class Source:
        def document_payload_hash(self, disclosure):
            pytest.fail("out_of_scope_original_must_not_be_selected")

    producer = CompanyAnnouncementProducer(runtime.inputs, runtime.material, Source(), SYNC_SCOPE,
        sqlite_policy=SQLitePolicyFixture(), extraction_hash=runtime.facts.extraction_hash, configuration=config,
        current_codes=() if guard == "ineligible" else SYNC_SCOPE.codes,
        policies=BuildCompanyDocumentPolicies(config, "ocr-test", text_identity="text-test"), wall_clock=lambda: SYNC_SCOPE.cutoff)
    producer.advance(SYNC_SCOPE, cancel_requested=lambda: False, deadline=100)
    producer.state(SYNC_SCOPE)
