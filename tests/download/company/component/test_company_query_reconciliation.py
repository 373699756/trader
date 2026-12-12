"""An intraday directory can acquire a row after split queries are complete."""

from dataclasses import replace
from datetime import timedelta

from tests.helpers.download.company.sync_scope import SYNC_SCOPE
from tests.helpers.download.company.sync_runtime import BuildCompanyRuntime
from trader.download.domain.company_evidence import (
    Disclosure,
    DisclosurePage,
    DisclosurePartition,
    DisclosureQuery,
    DisclosureSecurity,
)
from trader.download.domain.company_sync import CompanySyncBudget
from trader.download.infra.company_announcement_preparation import (
    IsCompanyAnnouncementDirectoryComplete,
    ReadCompanyAnnouncementCoverage,
)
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
    assert index.commit_query_coverage(parent, DisclosurePage((notice, other), 2, False), cutoff)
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
    assert index.commit_query_coverage(parent, empty, prior)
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


def test_completed_child_union_resumes_parent_from_exact_saved_response(tmp_path):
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
    head = DisclosurePage(rows[:30], 31, True)
    with transport:
        assert not index.recover_directory_page(parent, head, cutoff, "wrong")
        assert index.recover_directory_page(parent, head, cutoff, CanonicalDigest(parent))
        assert index.recover_directory_page(parent, head, cutoff, CanonicalDigest(parent))
        assert not requests and index.disclosure_queries(parent) is None
        with SQLiteSession(index.path) as db:
            assert db.run("SELECT count(*) FROM coverage").require_one()[0] == 0
            assert db.run("SELECT count(*) FROM disclosure_query_rows").require_one()[0] == 30
        second, = index.pending_partitions(parent)
        assert second == replace(parent, page=2, expected_rows=31, received_rows=30)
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
