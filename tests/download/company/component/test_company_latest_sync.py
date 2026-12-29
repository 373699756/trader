"""Current inputs can finish independently while directory backfill keeps its cursor."""

from dataclasses import replace
from datetime import date, timedelta

import pytest

from tests.helpers.download.company.announcement_material import DISCLOSURE_DETAIL, CommitAnnouncement
from tests.helpers.download.company.normalized_round import FinancialObservation, FinancialPage
from tests.helpers.download.company.sync_runtime import BuildCompanyRuntime
from tests.helpers.download.company.sync_scope import SYNC_SCOPE
from tests.helpers.download.company_round import CompanySyncRoundFixture
from tests.helpers.download.configuration import CompanySyncConfigurationFixture
from trader.download.application.company_financial_producer import BuildCompanyFinancialRoundQuery
from trader.download.domain.company_document_demand import IsCompanyResearchNotice
from trader.download.domain.company_evidence import (
    BuildCompanyDocumentPolicies,
    CompanyDocumentExtraction,
    CompanyDocumentFailure,
    CompanyRatio,
    CompanySourceFailure,
    Disclosure,
    DisclosurePage,
    DisclosurePartition,
    StructuredCompanyPage,
    StructuredCompanyQuery,
)
from trader.download.domain.company_sync import (
    CompanyDocumentGaps,
    CompanyDownloadIssue,
    CompanySyncBudget,
    CompanySyncFamily,
)
from trader.download.infra.company_sync_producers import CompanyAnnouncementProducer
from trader.download.infra.company_sync_runtime import _FieldProducer
from trader.infra.sqlite_connection import SQLiteSession


def test_older_supplier_batch_needs_its_own_receipt_and_visible_newer_report(tmp_path):
    runtime, reader, _, requests = BuildCompanyRuntime(tmp_path)
    codes, first = SYNC_SCOPE.codes, SYNC_SCOPE.cutoff
    next_day = first + timedelta(days=1)
    runtime.initialize(codes, first)
    query = StructuredCompanyQuery("financial", first.date() - timedelta(days=365), first.date())
    current = FinancialObservation(at=first - timedelta(days=10), cutoff=first)
    older = FinancialObservation(period=date(2026, 6, 30), at=first - timedelta(days=90), cutoff=next_day, eps=None)
    index = runtime.normalized
    index.accept(query, FinancialPage(current), codes, first)
    index.normalize(query, codes, first)
    index.publish_normalized(query, codes, first)
    assert index.publish_financial_scoring(query, codes, first, eligible_codes=codes, available_at=first)
    query = StructuredCompanyQuery("financial", next_day.date() - timedelta(days=365), next_day.date())
    index.accept(query, FinancialPage(older), codes, next_day)
    result = CompanySyncRoundFixture(next_day)

    def matched(visible):
        runtime._wall_clock = lambda: visible
        snapshot, _ = runtime._input_snapshot(result, result.scope, query, ())
        assert snapshot.financial_observed_stocks == 1 and snapshot.financial_missing_values == 1
        return snapshot.financial_published_stocks

    published = next_day + timedelta(minutes=1)
    assert matched(next_day) == 0
    assert index.publish_financial_scoring(query, codes, next_day, eligible_codes=codes, available_at=published)
    assert matched(next_day) == 0 and matched(published) == 1
    assert reader.read(codes)[0].latest_financial == current.financial
    assert not requests


@pytest.mark.parametrize("change_value", (False, True))
def test_latest_conflict_requires_a_visible_receipt_for_this_exact_revision(tmp_path, change_value):
    runtime, reader, _, _ = BuildCompanyRuntime(tmp_path)
    codes, first = SYNC_SCOPE.codes, SYNC_SCOPE.cutoff
    runtime.initialize(codes, first)
    index = runtime.normalized
    for day in range(3):
        cutoff = first + timedelta(days=day)
        query = StructuredCompanyQuery("financial", cutoff.date() - timedelta(days=365), cutoff.date())
        row = FinancialObservation(at=first - timedelta(days=10), cutoff=cutoff, update_delay=timedelta(days=day),
                                   eps=2.0 + day if change_value else 2.0)
        index.accept(query, FinancialPage(row), codes, cutoff)
        result = CompanySyncRoundFixture(cutoff)
        runtime._wall_clock = lambda: cutoff
        before, _ = runtime._input_snapshot(result, result.scope, query, ())
        assert before.financial_conflict_stocks == before.financial_published_stocks == 0
        assert index.publish_financial_scoring(query, codes, cutoff, eligible_codes=codes, available_at=cutoff)
        after, _ = runtime._input_snapshot(result, result.scope, query, ())
        assert after.financial_observed_stocks == 1
        assert after.financial_conflict_stocks == int(day > 0)
        assert after.financial_conflict_codes == (codes if day else ())
        assert after.financial_published_stocks == int(day == 0)
        before_receipt = reader.read_financial_scoring_observations(codes, as_of=cutoff - timedelta(microseconds=1))
        assert len(before_receipt) == int(day == 1)
        if day == 1:
            assert before_receipt[0].observation.financial.basic_eps == 2.0
        assert len(reader.read_financial_scoring_observations(codes, as_of=cutoff)) == int(day == 0)


@pytest.mark.parametrize("latest_only", [True, False])
@pytest.mark.parametrize("other_minutes", [0, 1])
def test_same_day_reopen_is_consumed_by_preflight_only(tmp_path, latest_only, other_minutes):
    runtime, _, transport, physical = BuildCompanyRuntime(tmp_path)
    earlier = SYNC_SCOPE.cutoff
    cutoff = earlier + timedelta(minutes=10)
    codes = ("000001", "600001")
    shanghai = DisclosurePartition("sse", cutoff.date(), cutoff.date())
    shenzhen = DisclosurePartition("szse", cutoff.date(), cutoff.date())
    with transport:
        runtime.initialize(codes, earlier)
        for partition, checked in ((shanghai, earlier), (shenzhen, cutoff + timedelta(minutes=other_minutes))):
            runtime.material.register_partition(partition, checked)
            runtime.material.commit_page(partition, DisclosurePage((), 0, False), checked)

        result = runtime.run(
            codes, cutoff, CompanySyncBudget(1, 20, 20, 10),
            cancel_requested=lambda: False, monotonic=lambda: 0, latest_only=latest_only,
        )
        assert result.paused and not physical
        assert runtime.material.pending_partitions(shanghai) == (shanghai,)
        assert runtime.material.pending_partitions(shenzhen) == ()
        # Registering today's work after preflight must not enqueue the same market again.
        for partition in (shanghai, shenzhen):
            runtime.material.register_partition(partition, cutoff, daily=latest_only)
        with SQLiteSession(runtime.material.path) as raw:
            assert raw.run("SELECT code FROM company_dirty_codes").fetchall() == []
            assert [row[0] for row in raw.run("SELECT market FROM coverage")] == ["szse"]


def test_latest_refresh_uses_new_same_day_cutoff_and_keeps_backfill_cursor(tmp_path, monkeypatch):
    runtime, _, transport, requests = BuildCompanyRuntime(tmp_path)
    day = SYNC_SCOPE.cutoff.date()
    window = DisclosurePartition("sse", day - timedelta(days=365), day - timedelta(days=1))
    doc = Disclosure("cninfo", "accepted-a", SYNC_SCOPE.codes, "普通公告", SYNC_SCOPE.cutoff - timedelta(days=2), "", "a" * 64)
    budget = CompanySyncBudget(None, None, None, float("inf"))

    def sync(cutoff):
        return runtime.run(SYNC_SCOPE.codes, cutoff, budget, monotonic=lambda: 0, cancel_requested=lambda: False,
                           latest_only=True)

    with transport:
        runtime.initialize(SYNC_SCOPE.codes, SYNC_SCOPE.cutoff)
        runtime.material.register_partition(window, SYNC_SCOPE.cutoff)
        runtime.material.commit_page(window, DisclosurePage((doc,), 2, True), SYNC_SCOPE.cutoff)
        pending = runtime.material.pending_partitions(window)
        first = sync(SYNC_SCOPE.cutoff)
        assert first.latest and first.latest.ready and not first.business_complete and not first.needs_retry
        assert first.latest.pledge.accepted_pages == first.latest.unlock.accepted_pages == 1
        first_requests = len(requests)
        repeated = sync(SYNC_SCOPE.cutoff)
        assert repeated.latest.ready and len(requests) == first_requests
        old_calls = runtime.journal.source_calls(first.round_id)
        next_cutoff = SYNC_SCOPE.cutoff + timedelta(minutes=10)
        refreshed = sync(next_cutoff)
        assert refreshed.latest and refreshed.latest.ready and refreshed.scope.cutoff == next_cutoff
        assert refreshed.round_id != first.round_id and runtime.journal.source_calls(first.round_id) == old_calls
        assert runtime.material.pending_partitions(window) == pending and pending[0].page == 2
        assert runtime.journal.family(refreshed.round_id, CompanySyncFamily.ANNUAL_INCOME).source_calls == 0
        following_day = sync(next_cutoff + timedelta(days=1))
        assert following_day.latest.ready and following_day.scope.cutoff == next_cutoff + timedelta(days=1)
        assert runtime.material.pending_partitions(window) == pending
        with SQLiteSession(runtime.material.path, sqlite_policy=runtime._sqlite_policy) as conn:
            assert conn.run("SELECT count(*) FROM disclosures WHERE source_key='accepted-a'").require_one()[0] == 1
        old_fetch = runtime._official_source.fetch
        resumed = []

        def fetch(query, **kwargs):
            page = old_fetch(query, **kwargs)
            if isinstance(query, DisclosurePartition) and query.start == window.start and query.end == window.end:
                resumed.append(query.page)
                return DisclosurePage((replace(doc, identity="accepted-b", digest="b" * 64),), 2, False)
            return page

        monkeypatch.setattr(runtime._official_source, "fetch", fetch)
        fill = runtime.run(SYNC_SCOPE.codes, following_day.scope.cutoff + timedelta(minutes=1), budget,
                           monotonic=lambda: 0, cancel_requested=lambda: False)
        assert resumed == [2] and runtime.material.pending_partitions(window) == ()
        assert fill.inputs_settled and fill.partial_evidence and not fill.needs_retry


def test_exhausted_report_lookup_is_not_an_incremental_document_failure(tmp_path, monkeypatch):
    runtime, _, transport, physical = BuildCompanyRuntime(tmp_path)
    scope = SYNC_SCOPE
    runtime._document_configuration = CompanySyncConfigurationFixture()
    runtime._document_policies = BuildCompanyDocumentPolicies(runtime._document_configuration, "ocr")
    runtime._wall_clock = lambda: scope.cutoff
    target = FinancialObservation(at=scope.cutoff - timedelta(days=10), cutoff=scope.cutoff, eps=None)

    def financial(query, *, observed_at):
        transport.get("https://example.test/market", timeout=1)
        return FinancialPage(target)

    def reports(request, *, observed_at):
        assert request.code == target.financial.code
        transport.get("https://example.test/reports", timeout=1)
        return ()

    monkeypatch.setattr(runtime._financial_source, "financial_observations", financial)
    monkeypatch.setattr(runtime._official_source, "financial_reports", reports)
    with transport:
        runtime.initialize(scope.codes, scope.cutoff)
        for _ in range(2):
            result = runtime.run(
                scope.codes,
                scope.cutoff,
                CompanySyncBudget(None, None, None, float("inf")),
                monotonic=lambda: 0,
                cancel_requested=lambda: False,
                latest_only=True,
            )
            assert result.inputs_settled and result.partial_evidence and not result.needs_retry
            assert result.latest.announcement_complete and not result.latest.ready
            assert result.latest.document_gaps == CompanyDocumentGaps(0, 0, scope.codes, scope.codes)
            step = next(item.result for item in result.families if item.family is CompanySyncFamily.ANNOUNCEMENTS)
            assert "financial_original_unverified" in step.gaps
            assert "latest_announcement_original_unverified" not in step.gaps
            assert replace(result, inputs_settled=False).needs_retry
        assert physical.count("https://example.test/reports") == 1


@pytest.mark.parametrize("elapsed", (timedelta(minutes=1), timedelta(days=1)))
@pytest.mark.parametrize("failure", ("ocr", "transport", "access_denied", "directory", "integrity"))
def test_one_body_retry_can_follow_latest_cutoff_but_missing_directory_cannot(tmp_path, monkeypatch, elapsed, failure):
    runtime, reader, transport, _ = BuildCompanyRuntime(tmp_path)
    scope = SYNC_SCOPE
    later = scope.cutoff + elapsed
    runtime._document_configuration = replace(CompanySyncConfigurationFixture(), document_transient_retry_seconds=900)
    runtime._document_policies = BuildCompanyDocumentPolicies(runtime._document_configuration, "ocr")
    old = Disclosure("cninfo", "scan", scope.codes, "关于立案调查的公告", scope.cutoff,
                     "https://example.test/scan.pdf", "a" * 64)
    following = replace(old, identity="sibling", url="https://example.test/sibling.pdf", digest="c" * 64)
    new = replace(old, identity="new", published_at=later, url="https://example.test/new.pdf", digest="b" * 64)
    source = runtime._official_source
    fetch = source.fetch
    attempts = []
    accepted = []
    now = scope.cutoff

    def directory(partition, *, order):
        fetch(partition, order=order)
        if failure == "directory":
            raise CompanySourceFailure("http_transport_error")
        rows = tuple(doc for doc in (old, following, new) if doc.published_at <= now
                     and partition.start <= doc.published_at.date() <= partition.end)
        return DisclosurePage(rows, len(rows), False)

    def download(item, *, attempt_limit):
        assert item == old and attempt_limit == 1
        attempts.append(now)
        source.transport.get(item.url, timeout=1)
        raise CompanySourceFailure("access_denied" if failure == "access_denied" else "http_transport_error")

    def extract(item, *, route):
        if item.identity == old.identity:
            if failure == "integrity":
                attempts.append(now)
                raise CompanyDocumentFailure("disclosure_document_verification_mismatch")
            if route == "standard":
                raise CompanyDocumentFailure("disclosure_document_ocr_required")
            attempts.append(now)
            raise CompanyDocumentFailure("disclosure_document_ocr_timeout", payload_hash=b"p" * 32)
        if item == following:
            assert attempts == [scope.cutoff]
        accepted.append(item.identity)
        return CompanyDocumentExtraction(DISCLOSURE_DETAIL * 3, "text", b"n" * 32, "text")

    def sync():
        return runtime.run(scope.codes, now, CompanySyncBudget(None, None, None, float("inf")),
                           monotonic=lambda: 0, cancel_requested=lambda: False, latest_only=True)

    def ready(item):
        return failure not in {"transport", "access_denied"} or item != old

    runtime._wall_clock = lambda: now
    events = []
    runtime._observe_download = events.append
    monkeypatch.setattr(source, "fetch", directory)
    monkeypatch.setattr(source, "document_payload_hash", lambda item: b"p" * 32 if ready(item) else None)
    monkeypatch.setattr(source, "document_ready", ready)
    monkeypatch.setattr(source, "download_document", download)
    monkeypatch.setattr(source, "extract_document", extract)
    with transport:
        runtime.initialize(scope.codes, now)
        first = sync()
        assert attempts == ([] if failure == "directory" else [now])
        if failure in {"directory", "integrity"}:
            assert first.needs_retry and not first.inputs_settled
            if failure == "integrity":
                return
        else:
            assert accepted == ["sibling"]
            assert first.partial_evidence and first.inputs_settled and not first.needs_retry
            assert not first.latest.announcement_complete and not first.latest.ready
            gaps = CompanyDocumentGaps(0, 1, ()) if failure == "ocr" else CompanyDocumentGaps(1, 0, ())
            assert first.latest.document_gaps == gaps
            issue, = (item for item in events if isinstance(item, CompanyDownloadIssue) and item.action == "skip")
            assert issue.retry_at == (None if failure == "access_denied" else now + timedelta(minutes=15))
            with SQLiteSession(runtime.journal.path) as journal:
                assert journal.run("SELECT count(*) FROM company_sync_step WHERE round_id=? AND family='announcements' "
                                   "AND failure IS NOT NULL", (first.round_id,)).require_one()[0] == 1
        calls = runtime.journal.source_calls(first.round_id)
        now = later
        second = sync()
        if failure == "directory":
            assert second.round_id == first.round_id and second.needs_retry and not accepted
            return
        assert second.scope.cutoff == later and second.round_id != first.round_id
        assert runtime.journal.source_calls(first.round_id) == calls
        assert second.latest.pledge.accepted_pages == second.latest.unlock.accepted_pages == 1
        assert second.partial_evidence and second.inputs_settled and not second.needs_retry
        assert not second.latest.announcement_complete and not second.latest.ready
        assert second.latest.document_gaps == gaps
        assert accepted == ["sibling", "new"]
        assert attempts == ([scope.cutoff] if elapsed < timedelta(minutes=15) else [scope.cutoff, later])
        assert reader.read(scope.codes)[0].pending_document_count == 1
        with SQLiteSession(runtime.material.path) as raw:
            assert dict(raw.run("SELECT source_key,body_checked FROM disclosures")) == {"scan": 0, "sibling": 1, "new": 1}


@pytest.mark.parametrize("title", (
    "关于回购公司股份进展暨股东减持计划的公告",
    "关于首次回购公司股份的更正公告",
    "关于终止回购股份方案的公告",
    "关于解除违规担保的公告",
    "关于签订重大合同及诉讼事项的公告",
))
def test_mixed_or_uncertain_titles_never_move_to_research(title):
    assert not IsCompanyResearchNotice(title)


def test_research_notice_stays_required_when_scored_or_linked(tmp_path):
    runtime, _, _, requests = BuildCompanyRuntime(tmp_path)
    scope = SYNC_SCOPE
    runtime.initialize(scope.codes, scope.cutoff)
    config = CompanySyncConfigurationFixture()
    notice = Disclosure("cninfo", "repurchase", scope.codes, "关于首次回购公司股份的公告",
                        scope.cutoff, "https://example.test/repurchase.pdf", "a" * 64)
    runtime.material.register_disclosures((notice,))

    def candidate(defer):
        producer = CompanyAnnouncementProducer(
            runtime.inputs, runtime.material, runtime._official_source, scope, sqlite_policy=runtime._sqlite_policy,
            extraction_hash=runtime.facts.extraction_hash, configuration=config,
            policies=BuildCompanyDocumentPolicies(config, "ocr", text_identity="text"),
            wall_clock=lambda: scope.cutoff, latest_only=True, defer_research=defer,
        )
        producer.freeze_latest_window(scope)
        return producer._new_document(scope, priority_only=False, prefer_unlock=False)

    assert candidate(False) == notice and candidate(True) is None
    with SQLiteSession(runtime.material.path) as raw:
        raw.run("INSERT INTO document_announcement_numbers "
                "SELECT id,record_hash,?,'2026-01',0,'number-rule' FROM disclosures WHERE source_key=?",
                (b"x" * 32, notice.identity))
    assert candidate(True) == notice
    assert not requests


def test_latest_only_postpones_research_and_fill_still_requires_it(tmp_path, monkeypatch):
    runtime, reader, transport, requests = BuildCompanyRuntime(tmp_path)
    scope = SYNC_SCOPE
    runtime._document_configuration = CompanySyncConfigurationFixture()
    runtime._document_policies = BuildCompanyDocumentPolicies(runtime._document_configuration, "ocr", text_identity="text")
    runtime._wall_clock = lambda: scope.cutoff
    runtime._defer_research = True
    notice = Disclosure("cninfo", "repurchase", scope.codes, "关于首次回购公司股份的公告",
                        scope.cutoff, "https://example.test/repurchase.pdf", "a" * 64)
    original_fetch = runtime._official_source.fetch

    def fetch(partition, *, order):
        original_fetch(partition, order=order)
        rows = (notice,) if partition.end == scope.cutoff.date() else ()
        return DisclosurePage(rows, len(rows), False)

    def sync(latest):
        return runtime.run(scope.codes, scope.cutoff, CompanySyncBudget(None, None, None, float("inf")),
                           monotonic=lambda: 0, cancel_requested=lambda: False, latest_only=latest)

    monkeypatch.setattr(runtime._official_source, "fetch", fetch)
    with transport:
        runtime.initialize(scope.codes, scope.cutoff)
        result = sync(True)
        assert result.partial_evidence and result.inputs_settled
        assert not result.needs_retry and not result.business_complete
        announcement = next(item for item in result.families if item.family is CompanySyncFamily.ANNOUNCEMENTS)
        assert "research_material_deferred" in announcement.result.gaps
        assert reader.read(scope.codes)[0].pending_document_count == 1
        assert runtime.material.pending_registered_documents(scope.codes, scope.cutoff) == 1
        previous = len(requests)
        assert not sync(True).needs_retry and len(requests) == previous
        # A real body failure during fill must remain actionable even after queue traversal.
        calls = []

        def denied(item, *, attempt_limit):
            calls.append(item.identity)
            raise CompanySourceFailure("access_denied")

        monkeypatch.setattr(runtime._official_source, "document_payload_hash", lambda item: None)
        monkeypatch.setattr(runtime._official_source, "document_ready", lambda item: False)
        monkeypatch.setattr(runtime._official_source, "download_document", denied)
        fill = sync(False)
        assert calls == [notice.identity]
        assert fill.needs_retry and not fill.inputs_settled


def test_local_pass_rechecks_only_changed_issuers_after_confirmed_snapshot(tmp_path, monkeypatch):
    runtime, reader, transport, requests = BuildCompanyRuntime(tmp_path)
    scope = replace(SYNC_SCOPE, codes=("600001", "600002", "600003"))
    producer = _FieldProducer(runtime, lambda: 0, scope.codes, BuildCompanyFinancialRoundQuery(scope.cutoff))

    def prepare():
        producer.state(scope)
        return producer.advance(scope, cancel_requested=lambda: False, deadline=10)

    with transport:
        runtime.initialize(scope.codes, scope.cutoff)
        runtime.material.set_population(scope.codes)
        contract = ("证券代码：600001 公告编号：2026-105\n本公司已签订正式合同，合同已生效。"
                    "合同金额人民币1亿元（不含税）。本合同的金额与公司2025年度经审计的营业收入进行比较。")
        CommitAnnouncement(runtime, contract + DISCLOSURE_DETAIL, key="contract", title="关于签订重大合同的公告")
        assert prepare().accepted_inputs == 3
        baseline = prepare()
        assert baseline.pending_count > 0
        original = reader.read(scope.codes)[0]
        notice = Disclosure("cninfo", "one-issuer", ("600002",), "关于立案调查的公告",
                            scope.cutoff, "https://example.test/one.pdf", "1" * 64)
        runtime.material.register_disclosures((notice,))
        publish = runtime.normalized.publish_prepared

        def fail(*args, **kwargs):
            raise ValueError("test_publication_interrupted")

        monkeypatch.setattr(runtime.normalized, "publish_prepared", fail)
        with pytest.raises(ValueError, match="test_publication_interrupted"):
            prepare()
        with SQLiteSession(runtime.material.path) as raw:
            assert [row[0] for row in raw.run("SELECT code FROM company_dirty_codes")] == ["600002"]
        monkeypatch.setattr(runtime.normalized, "publish_prepared", publish)
        assert prepare().accepted_inputs == 3
        prepare()
        runtime.material.register_disclosures((replace(notice, identity="second", digest="2" * 64),))
        result = prepare()
        assert result.accepted_inputs == 1 and result.changed_codes == ("600002",)
        assert result.pending_count == baseline.pending_count and reader.read(scope.codes)[0] == original
        assert [fact.pending_document_count for fact in reader.read(scope.codes)] == [0, 2, 0]
        with SQLiteSession(runtime.material.path) as raw:
            assert raw.run("SELECT COUNT(*) FROM company_dirty_codes").require_one()[0] == 0
    assert not requests


def test_field_preflight_keeps_pending_issuers_and_merges_new_work(tmp_path):
    runtime, reader, _, requests = BuildCompanyRuntime(tmp_path)
    scope = replace(SYNC_SCOPE, codes=("600001", "600002", "600003"))
    runtime.initialize(scope.codes, scope.cutoff)
    runtime.material.set_population(scope.codes)
    query = BuildCompanyFinancialRoundQuery(scope.cutoff)
    producer = _FieldProducer(runtime, lambda: 0, scope.codes, query)
    for index in range(19):
        text = f"证券代码：600001 公告编号：2026-{index:03d}\n本公司收到中国证券监督管理委员会立案告知书。"
        CommitAnnouncement(runtime, text + DISCLOSURE_DETAIL, key=f"case{index}")
    # Retained inputs may predate this round and have no pending source write.
    with SQLiteSession(runtime.material.path) as raw:
        raw.run("DELETE FROM company_dirty_codes")

    def advance():
        return producer.advance(scope, cancel_requested=lambda: False, deadline=10)

    first = advance()  # Preflight runs before the scheduler asks for state.
    assert (first.accepted_inputs, first.pending_count, first.can_continue) == (3, 11, True)
    with SQLiteSession(runtime.material.path) as raw:
        assert [r[0] for r in raw.run("SELECT code FROM company_dirty_codes")] == ["600001"]
    producer.state(scope)
    second = advance()
    assert (second.accepted_inputs, second.pending_count, second.processed_scope_complete) == (1, 3, False)
    runtime.material.register_disclosures((Disclosure("cninfo", "another-issuer", ("600002",),
        "关于立案调查的公告", scope.cutoff, "https://example.test/another.pdf", "1" * 64),))
    producer.state(scope)
    last = advance()
    assert (last.accepted_inputs, last.pending_count, last.processed_scope_complete) == (2, 0, True)
    assert [fact.pending_document_count for fact in reader.read(scope.codes)] == [0, 1, 0]
    with SQLiteSession(runtime.material.path) as raw:
        assert raw.run("SELECT COUNT(*) FROM company_dirty_codes").require_one()[0] == 0
    with SQLiteSession(runtime.facts.path) as formal:
        assert formal.run("SELECT COUNT(*) FROM company_input_receipt WHERE source_key GLOB 'case*'").require_one()[0] == 19
    before = reader.read(scope.codes)
    producer = _FieldProducer(runtime, lambda: 0, scope.codes, query)
    assert advance().accepted_inputs == 3
    assert reader.read(scope.codes) == before
    assert not requests


def test_partial_directory_keeps_pending_fields_and_complete_window_rechecks_whole_market(tmp_path, monkeypatch):
    runtime, reader, _, requests = BuildCompanyRuntime(tmp_path)
    scope = replace(SYNC_SCOPE, codes=("000001", "600001", "600002"))
    runtime.initialize(scope.codes, scope.cutoff)
    runtime.material.set_population(scope.codes)
    producer = _FieldProducer(runtime, lambda: 0, scope.codes, BuildCompanyFinancialRoundQuery(scope.cutoff))

    def prepare():
        producer.state(scope)
        return producer.advance(scope, cancel_requested=lambda: False, deadline=10)

    contract = ("证券代码：600001 公告编号：2026-105\n本公司已签订正式合同，合同已生效。"
                "合同金额人民币1亿元（不含税）。本合同的金额与公司2025年度经审计的营业收入进行比较。")
    CommitAnnouncement(runtime, contract + DISCLOSURE_DETAIL, key="contract", title="关于签订重大合同的公告")
    assert prepare().accepted_inputs == 3
    baseline = prepare()
    assert baseline.pending_count > 0
    published = reader.publication_identity()
    today = scope.cutoff.date()
    current = DisclosurePartition("sse", today, today)
    runtime.material.register_partition(current, scope.cutoff)
    runtime.material.commit_page(current, DisclosurePage((), 0, False), scope.cutoff)
    with monkeypatch.context() as guard:
        guard.setattr(runtime.normalized, "publish_prepared", lambda *args, **kwargs: pytest.fail("empty publication"))
        partial = prepare()
    assert partial.accepted_inputs == 0 and partial.processed_scope_complete
    assert (partial.gaps, partial.pending_count) == (baseline.gaps, baseline.pending_count)
    assert reader.publication_identity() == published
    history = DisclosurePartition("sse", today - timedelta(days=365), today - timedelta(days=1))
    runtime.material.register_partition(history, scope.cutoff)
    runtime.material.commit_page(history, DisclosurePage((), 0, False), scope.cutoff)
    complete = prepare()
    assert complete.accepted_inputs == 2 and "600002" in complete.changed_codes
    assert reader.read(("600002",))[0].announcement_coverage_end == today
    assert not requests


def test_new_unlock_observations_keep_previous_receipt_issuer_in_followup(tmp_path):
    runtime, _, _, requests = BuildCompanyRuntime(tmp_path)
    scope = replace(SYNC_SCOPE, codes=("600001", "600002", "600003"))
    runtime.initialize(scope.codes, scope.cutoff)
    runtime.material.set_population(scope.codes)
    producer = _FieldProducer(runtime, lambda: 0, scope.codes, BuildCompanyFinancialRoundQuery(scope.cutoff))
    day = scope.cutoff.date()
    ratios = (CompanyRatio("600001", day, 1.0), CompanyRatio("600002", day, 2.0))
    runtime.inputs.accept_ratios(scope.identity, StructuredCompanyQuery("unlock", day, day),
        StructuredCompanyPage("unlock", 1, 1, 2, ratios=ratios), scope.cutoff)

    def prepare():
        producer.state(scope)
        return producer.advance(scope, cancel_requested=lambda: False, deadline=10)

    prepare()
    prepare()
    for index, code in enumerate(scope.codes[:2], 1):
        text = f"证券代码：{code}\n关于限售股份上市流通的公告\n本次部分限售股份将于指定日期上市流通，具体事项详见下表。"
        notice = CommitAnnouncement(runtime, text + DISCLOSURE_DETAIL, key=f"unlock-{index}", code=code,
                                    title="关于限售股份上市流通的公告")
        result = prepare()
        assert result.accepted_inputs == index and result.changed_codes == ()
    prepare()
    runtime.material.register_disclosures((replace(notice, digest="b" * 64),))
    assert prepare().accepted_inputs == 1
    assert not requests


def test_partial_directory_rechecks_financial_proof_and_both_sides_of_changed_links(tmp_path):
    runtime, _, _, requests = BuildCompanyRuntime(tmp_path)
    scope = replace(SYNC_SCOPE, codes=("000001", "600001", "600002", "600003"))
    runtime.initialize(scope.codes, scope.cutoff)
    runtime.material.set_population(scope.codes)
    today = scope.cutoff.date()
    notice = Disclosure("cninfo", "shared", ("000001",), "关于立案调查的公告", scope.cutoff,
                        "https://example.test/shared.pdf", "1" * 64)
    runtime.material.register_disclosures((notice,))
    CommitAnnouncement(runtime, "关于2026年第三季度报告的更正公告" + DISCLOSURE_DETAIL * 2,
                       key="revision", title="2026年第三季度报告的更正公告")
    before = runtime.field_watermark(scope, scope.codes, lambda: None)
    with SQLiteSession(runtime.material.path) as raw:
        raw.run("DELETE FROM company_dirty_codes")
    runtime.material.register_disclosures((replace(notice, codes=("600002",)),))
    with SQLiteSession(runtime.material.path) as raw:
        assert {row[0] for row in raw.run("SELECT code FROM company_dirty_codes")} == {"000001", "600002"}
        raw.run("DELETE FROM company_dirty_codes")
    current = DisclosurePartition("sse", today, today)
    runtime.material.register_partition(current, scope.cutoff)
    runtime.material.commit_page(current, DisclosurePage((), 0, False), scope.cutoff)
    after = runtime.field_watermark(scope, scope.codes, lambda: None)
    assert after.changed_issuers(before, scope.codes) == {"600001"}
    with SQLiteSession(runtime.material.path) as raw:
        assert {row[0] for row in raw.run("SELECT code FROM company_dirty_codes")} == {"000001", "600001", "600002"}
    assert not requests
