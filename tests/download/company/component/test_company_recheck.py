"""A targeted directory check records a hint and leaves unresolved evidence for explicit retry."""

import json
from contextlib import nullcontext
from dataclasses import replace
from datetime import timedelta

import pytest

from tests.download.company.component.test_company_supplement import _BODY, _CUTOFF, _setup
from tests.helpers.download.configuration import CompanyEventPolicyFixture
from tests.helpers.shared.configuration import SQLitePolicyFixture
from tests.helpers.shared.reference_fixtures import PreparedFixture
from trader.download.domain.company_events import CompanyDataState
from trader.download.domain.company_evidence import CompanySourceFailure, Disclosure
from trader.download.infra import company_recheck
from trader.download.infra.company_recheck import CompanyRecheck
from trader.download.infra.reference_index import SQLiteReferenceIndex
from trader.download.infra.share_inputs import PublishedShareInputs
from trader.download.infra.sync_projection_export import SyncProjectionExport
from trader.infra.sqlite_connection import SQLiteConnectionOptions, SQLiteSession

_CODES = ("600001",)
_AT = _CUTOFF.replace(hour=14, minute=35)
_CHECKED = _AT + timedelta(minutes=15)
_NOTICE = Disclosure(
    "cninfo", "987654321", _CODES, "关于收到中国证监会立案告知书的公告", _AT,
    f"https://static.cninfo.com.cn/finalpage/{_AT.date()}/987654321.pdf", "b" * 64,
)


@pytest.fixture
def published(tmp_path, monkeypatch):
    paths, reader, _, _ = _setup(tmp_path, monkeypatch, _BODY, external_pdf=b"%PDF-fixture")
    security = replace(PreparedFixture(_CUTOFF).official_universe[0], code=_CODES[0], source_version="exchange_security_master")
    reference = PreparedFixture(_CUTOFF, (security,))
    index = SQLiteReferenceIndex(paths.reference_database, sqlite_policy=SQLitePolicyFixture())
    index.publish(reference, reference.st_evidence, completion_clock=lambda: _CUTOFF)
    exporter = SyncProjectionExport(
        paths, SQLitePolicyFixture(), CompanyEventPolicyFixture(), True, lambda: _CHECKED, lambda: 0, lambda: False,
    )
    exporter.export_company(reader.publication_version(), has_pending_publication=lambda: False)
    return exporter, reader


def _worker(exporter):
    return CompanyRecheck(exporter, nullcontext, lambda _: pytest.fail("unexpected sleep"))


def _queue(exporter):
    return json.loads(exporter.reviews.path.read_bytes())


def _shared(exporter):
    return PublishedShareInputs(exporter.paths.share, exporter.event_policy, True, exporter.clock)


def test_notice_refresh_publishes_directory_link_and_hint_without_promoting_a_risk(published, monkeypatch):
    exporter, reader = published
    before, = reader.read(_CODES)
    assert before.financial is not None
    old = _shared(exporter)
    version = old.publication_version()
    assert version == reader.publication_version()
    calls = []

    def fetch(_http, codes, cutoff, **kwargs):
        calls.append((codes, cutoff))
        assert _queue(exporter) == {_CODES[0]: _AT.isoformat()}
        return _NOTICE, replace(_NOTICE, identity="987654322", title="董事会会议通知")

    monkeypatch.setattr(company_recheck, "FetchCompanyReviewDisclosures", fetch)
    worker = _worker(exporter)
    worker.notice(_CODES, _AT)
    assert not calls and not exporter.reviews.path.exists()
    worker.refresh()
    worker.refresh()
    assert calls == [(_CODES, _CHECKED)] and _queue(exporter) == {}
    after, = reader.read(_CODES)
    assert after.published_at == _CHECKED and after.announcement_state is CompanyDataState.PARTIAL
    assert after.pending_document_count == before.pending_document_count + 1
    assert replace(
        after, published_at=before.published_at, announcement_state=before.announcement_state,
        pending_document_count=before.pending_document_count, review_reasons=before.review_reasons,
    ) == before
    assert any(
        reason.reason_code == "document_pending" and reason.evidence_id == _NOTICE.identity
        and reason.detected_at == _CHECKED for reason in after.review_reasons
    )
    with SQLiteSession(exporter.paths.company, SQLiteConnectionOptions(read_only=True)) as db:
        receipt = db.run(
            "SELECT record_hash,body_hash,outcome FROM company_input_receipt WHERE code=? AND source_key=?",
            (_CODES[0], _NOTICE.identity),
        ).require_one()
        assert tuple(receipt) == (_NOTICE.digest, None, "directory_observed")

    shared = _shared(exporter)
    assert shared.publication_version() == reader.publication_version() != version
    assert old.publication_version() == version and not old.read_review_hints(_CODES, as_of=_CHECKED)
    facts = []
    shared.visit(_CODES, facts.append)
    assert facts == [after]
    links = shared.read_document_links(_CODES).links
    fresh, = (item for item in links if item.link.evidence_id == _NOTICE.identity)
    assert set(links) == {*old.read_document_links(_CODES).links, fresh}
    assert fresh.link.url == _NOTICE.url and fresh.link.published_at == _NOTICE.published_at
    assert not fresh.link.body_checked and fresh.record_hash == _NOTICE.digest
    assert not shared.read_review_hints(_CODES, as_of=_CHECKED - timedelta(microseconds=1))
    hint, = shared.read_review_hints(_CODES, as_of=_CHECKED)
    assert (hint.category, hint.summary, hint.observed_at) == ("notice", _NOTICE.title, _CHECKED)
    assert not shared.read_review_hints(_CODES, as_of=_CHECKED + timedelta(days=8))

    later = _CHECKED + timedelta(minutes=1)
    next_export = replace(exporter, clock=lambda: later)
    second = replace(_NOTICE, identity="987654323", url=_NOTICE.url.replace("987654321", "987654323"))
    monkeypatch.setattr(company_recheck, "FetchCompanyReviewDisclosures", lambda *args, **kwargs: (second,))
    subsequent = _worker(next_export)
    subsequent.notice(_CODES, later)
    subsequent.refresh()
    hints = _shared(next_export).read_review_hints(_CODES, as_of=later)
    assert sorted(item.observed_at for item in hints) == [_CHECKED, later]


def test_failed_check_remains_on_disk_until_explicit_retry(published, monkeypatch):
    exporter, reader = published
    version = reader.publication_version()
    calls = []

    def fetch(_http, codes, cutoff, **kwargs):
        calls.append(codes)
        if len(calls) == 1:
            raise CompanySourceFailure("timeout")
        return (_NOTICE,)

    monkeypatch.setattr(company_recheck, "FetchCompanyReviewDisclosures", fetch)
    worker = _worker(exporter)
    worker.notice(_CODES, _AT)
    worker.refresh()
    worker.refresh()
    restarted = _worker(exporter)
    restarted.refresh()
    assert calls == [_CODES] and _queue(exporter) == {_CODES[0]: _AT.isoformat()}
    assert reader.publication_version() == _shared(exporter).publication_version() == version
    restarted.retry_pending()
    restarted.refresh()
    assert calls == [_CODES, _CODES] and _queue(exporter) == {}
    assert reader.publication_version() == _shared(exporter).publication_version() != version


def test_newer_notice_arriving_during_check_survives_the_older_confirmation(published, monkeypatch):
    exporter, reader = published
    worker = _worker(exporter)
    calls = []

    def fetch(_http, codes, cutoff, **kwargs):
        calls.append(codes)
        if len(calls) == 1:
            worker.notice(_CODES, _CHECKED)
            exporter.reviews.record(_CODES, _CHECKED)
        return (_NOTICE,)

    monkeypatch.setattr(company_recheck, "FetchCompanyReviewDisclosures", fetch)
    worker.notice(_CODES, _AT)
    worker.refresh()
    assert _queue(exporter) == {_CODES[0]: _CHECKED.isoformat()}
    version = reader.publication_version()
    worker.refresh()
    assert calls == [_CODES, _CODES] and _queue(exporter) == {}
    assert reader.publication_version() == version
