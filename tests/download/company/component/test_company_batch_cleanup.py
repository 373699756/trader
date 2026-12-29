"""Publication receipts bound disk use without losing confirmed or unresolved facts."""

import gzip
import hashlib
import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from tests.helpers.download.company import company_evidence as fixtures
from tests.helpers.download.company_resources import CompanyDocumentFilesFixture as CompanyDocumentFiles
from tests.helpers.download.company_resources import SQLiteCompanyEvidenceReaderFixture as SQLiteCompanyEvidenceReader
from trader.download.domain.company_evidence import CompanySyncConfiguration, DisclosurePage, DisclosurePartition
from trader.infra.serialization import sealing
from trader.infra.sqlite_connection import SQLiteConnectionOptions, SQLiteSession, SQLiteTransaction

NOW = fixtures.NOW
_CASE = "本公司收到证监会立案告知书〔2026〕调查1号，决定立案。"


def _put(index, item, body):
    partition = DisclosurePartition("sse", item.published_at.date(), item.published_at.date())
    index.commit_page(partition, DisclosurePage((item,), 1, False), NOW)
    assert index.commit_document(item, fixtures.DocumentExtraction(body), NOW)


def test_committed_text_is_deleted_and_facts_survive_raw_unavailability(tmp_path):
    index = fixtures.BuildCompanyEvidence(tmp_path)
    item = fixtures.DisclosureFixture("case", "关于收到立案告知书的公告", digest="a" * 64)
    _put(index, item, _CASE)
    assert tuple((tmp_path / "text").rglob("*.gz"))
    index.publish(("600001",), NOW)
    index.clean_material(NOW)
    assert not tuple((tmp_path / "text").rglob("*.gz"))
    reader = SQLiteCompanyEvidenceReader(index.facts_path)
    before = reader.read(("600001",))
    assert before[0].risk_events[0].risk_level == 4
    with SQLiteSession(index.path) as connection:
        assert tuple(connection.run("SELECT body_checked,body_retained FROM disclosures").require_one()) == (1, 0)
        assert connection.run("SELECT COUNT(*) FROM document_publications").require_one()[0] == 0
    index.path.unlink()
    assert reader.read(("600001",)) == before
    links = reader.read_document_links(("600001",))
    assert len(links.links) == 1 and links.links[0].link.evidence_id == "case"




def test_shared_document_waits_for_every_requested_issuer_before_cleanup(tmp_path):
    index = fixtures.BuildCompanyEvidence(tmp_path)
    index.prepare_and_publish(("600001", "600002"), NOW)
    item = replace(fixtures.DisclosureFixture("shared", "关于收到立案告知书的公告"), codes=("600001", "600002"))
    _put(index, item, _CASE)
    index.publish(("600001",), NOW)
    index.clean_material(NOW)
    assert tuple((tmp_path / "text").rglob("*.gz"))
    index.publish(("600002",), NOW)
    index.clean_material(NOW)
    assert not tuple((tmp_path / "text").rglob("*.gz"))
    assert all(row.risk_events for row in SQLiteCompanyEvidenceReader(index.facts_path).read(item.codes))


def test_failed_formal_commit_does_not_delete_input_and_retry_cleans_it(tmp_path):
    index = fixtures.BuildCompanyEvidence(tmp_path)
    item = fixtures.DisclosureFixture("case", "关于收到立案告知书的公告")
    _put(index, item, _CASE)
    with SQLiteSession(index.facts_path) as connection, SQLiteTransaction(connection):
        connection.run(
            "CREATE TRIGGER refuse_commit BEFORE INSERT ON company_publication BEGIN SELECT RAISE(ABORT,'fixture'); END"
        )
    with pytest.raises(sqlite3.IntegrityError, match="fixture"):
        index.publish(item.codes, NOW)
    assert tuple((tmp_path / "text").rglob("*.gz"))
    with pytest.raises(RuntimeError, match="company_snapshot_unreadable"):
        SQLiteCompanyEvidenceReader(index.facts_path).read(item.codes)
    with SQLiteSession(index.facts_path) as connection:
        connection.run("DROP TRIGGER refuse_commit")
    assert SQLiteCompanyEvidenceReader(index.facts_path).read(item.codes) == ()
    index.publish(item.codes, NOW)
    index.clean_material(NOW)
    assert not tuple((tmp_path / "text").rglob("*.gz"))


def test_revised_ordinary_title_keeps_locator_for_existing_formal_evidence(tmp_path):
    index = fixtures.BuildCompanyEvidence(tmp_path)
    item = fixtures.DisclosureFixture("case", "关于收到立案告知书的公告", digest="a" * 64)
    _put(index, item, _CASE)
    index.publish(item.codes, NOW)
    revised = replace(item, title="更正公告", digest="b" * 64)
    partition = DisclosurePartition("sse", item.published_at.date(), item.published_at.date())
    index.commit_page(partition, DisclosurePage((revised,), 1, False), NOW)
    index.publish(item.codes, NOW)
    reader = SQLiteCompanyEvidenceReader(index.facts_path)
    assert reader.read(item.codes)[0].risk_events
    links = reader.read_document_links(("600001",)).links
    assert len(links) == 1 and links[0].record_hash == item.digest


def test_cleanup_preserves_single_issuer_reports_and_shared_financial_revision_notices(tmp_path):
    index = fixtures.BuildCompanyEvidence(tmp_path)
    original = fixtures.DisclosureFixture("original", "2026年第三季度报告全文")
    revision = fixtures.DisclosureFixture("revision", "关于修订2026年第三季度财务报告的公告")
    boundary = NOW - timedelta(days=365)
    index.register_disclosures((
        original,
        revision,
        fixtures.DisclosureFixture("income-correction", "关于更正合并利润表的公告"),
        fixtures.DisclosureFixture("cash-correction", "关于更正现金流量表的公告"),
        fixtures.DisclosureFixture("boundary", "2025年第三季度报告全文", when=boundary),
        fixtures.DisclosureFixture("expired", "2025年第三季度报告全文", when=boundary - timedelta(days=1)),
        fixtures.DisclosureFixture("future", original.title, when=NOW + timedelta(minutes=1)),
        fixtures.DisclosureFixture("unclassified"),
        fixtures.DisclosureFixture("transaction-revision", "关于重大资产重组报告书修订说明的公告"),
        replace(original, identity="multi", codes=("600001", "600002")),
        replace(revision, identity="shared-revision", title="关于撤销2026年三季报的公告", codes=("600001", "600002")),
        replace(original, identity="other-source", source="issuer_disclosure"),
    ))
    index.publish(("600001",), NOW)

    index.clean_material(NOW)

    with SQLiteSession(index.path) as connection:
        assert tuple(tuple(row) for row in connection.run(
            "SELECT source_key,body_checked,body_retained FROM disclosures ORDER BY source_key"
        )) == (("boundary", 0, 0), ("cash-correction", 0, 0), ("income-correction", 0, 0),
               ("original", 0, 0), ("revision", 0, 0), ("shared-revision", 0, 0))
        assert connection.run("SELECT COUNT(*) FROM company_document_requirements").require_one()[0] == 0
    assert not tuple((tmp_path / "text").rglob("*.gz"))

    index.clean_material(NOW + timedelta(days=1))

    with SQLiteSession(index.path) as connection:
        assert tuple(row[0] for row in connection.run(
            "SELECT source_key FROM disclosures ORDER BY source_key"
        )) == ("cash-correction", "income-correction", "original", "revision", "shared-revision")








@pytest.mark.parametrize("failure", ["gzip", "hash", "utf8"])
def test_invalid_retained_body_is_rejected_without_replacing_original(tmp_path, failure):
    files = CompanyDocumentFiles(tmp_path / "text", reserve_bytes=1)
    text = fixtures.DocumentExtraction(_CASE).text
    raw = b"\xff" * 80 if failure == "utf8" else text.encode()
    digest = hashlib.sha256(raw).digest()
    path = files.root / digest.hex()[:2] / (digest.hex() + ".txt.gz")
    path.parent.mkdir(parents=True)
    payload = b"invalid-gzip" if failure == "gzip" else gzip.compress(
        b"wrong-body" if failure == "hash" else raw, compresslevel=1, mtime=0,
    )
    path.write_bytes(payload)
    before = path.stat()
    with pytest.raises((OSError, ValueError, EOFError)):
        if failure == "utf8":
            files.read(digest)
        else:
            with files.prepare(text):
                pytest.fail("damaged retained body must be preserved instead of replaced")
    assert (path.stat().st_ino, path.stat().st_mtime_ns, path.read_bytes()) == (
        before.st_ino, before.st_mtime_ns, payload,
    )


@pytest.mark.parametrize("matches_digest", [True, False])
def test_body_race_verifies_the_winner_without_overwriting_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, matches_digest: bool
) -> None:
    files = CompanyDocumentFiles(tmp_path / "text", reserve_bytes=1)
    raw = _CASE.encode()
    digest = hashlib.sha256(raw).digest()
    target = files.root / digest.hex()[:2] / (digest.hex() + ".txt.gz")
    winner = gzip.compress(raw if matches_digest else b"wrong-body", compresslevel=9, mtime=1)
    link = sealing.os.link

    def race(temporary: Path, destination: Path) -> None:
        destination.write_bytes(winner)
        link(temporary, destination)

    monkeypatch.setattr(sealing.os, "link", race)
    if matches_digest:
        assert files.write(_CASE) == digest
    else:
        with pytest.raises(ValueError, match="company_document_integrity_invalid"):
            files.write(_CASE)
    assert target.read_bytes() == winner
    assert list(target.parent.iterdir()) == [target]


def test_body_interrupted_before_publication_leaves_no_files(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    files = CompanyDocumentFiles(tmp_path / "text", reserve_bytes=1)
    pending: list[Path] = []

    def interrupt(_descriptor: int) -> None:
        pending.extend(files.root.glob("*/*"))
        raise InterruptedError("interrupted before publication")

    monkeypatch.setattr(sealing.os, "fsync", interrupt)
    with pytest.raises(InterruptedError):
        files.write(_CASE)
    assert not tuple(files.root.glob("*/*"))
    # A hard exit skips finally. Recovery must recognize the same temporary name.
    orphan, = pending
    orphan.touch()
    files.release(frozenset())
    assert not orphan.exists()


def test_nested_body_preparation_pins_material_until_last_context_exits(tmp_path):
    files = CompanyDocumentFiles(tmp_path / "text", reserve_bytes=1)
    text = fixtures.DocumentExtraction(_CASE).text
    with files.prepare(text) as digest:
        path = files.root / digest.hex()[:2] / (digest.hex() + ".txt.gz")
        with files.prepare(text) as same:
            assert same == digest
            files.release(frozenset())
            assert path.exists()
        files.release(frozenset())
        assert path.exists()
    files.release(frozenset())
    assert not path.exists()


@pytest.mark.parametrize("revise_during_prepare", [False, True])
def test_body_preparation_releases_sql_writer_and_rechecks_exact_version(tmp_path, monkeypatch, revise_during_prepare):
    index = fixtures.BuildCompanyEvidence(tmp_path)
    item = fixtures.DisclosureFixture("version", "关于调查终结的公告")
    index.commit_page(
        DisclosurePartition("sse", NOW.date(), NOW.date()), DisclosurePage((item,), 1, False), NOW,
    )
    prepare = index._documents.prepare
    checked = []

    @contextmanager
    def prepare_with_writer(text, **kwargs):
        with prepare(text, **kwargs) as digest:
            with SQLiteSession(
                index.path, SQLiteConnectionOptions(timeout_seconds=0.1), sqlite_policy=index._sqlite_policy,
            ) as connection, SQLiteTransaction(connection, immediate=True):
                checked.append(True)
                if revise_during_prepare:
                    connection.run("UPDATE disclosures SET record_hash='revision' WHERE source_key=?", (item.identity,))
            yield digest

    monkeypatch.setattr(index._documents, "prepare", prepare_with_writer)
    extraction = fixtures.DocumentExtraction("本公司收到证监会〔2026〕调查1号通知，调查终结。")
    assert index.commit_document(item, extraction, NOW) is not revise_during_prepare
    assert checked == [True]
    with SQLiteSession(index.path) as connection:
        row = connection.run("SELECT record_hash,body_checked,body_hash FROM disclosures").require_one()
        assert row[0] == ("revision" if revise_during_prepare else item.digest)
        assert row[1] == int(not revise_during_prepare)
        assert (row[2] is None) is revise_during_prepare
        assert connection.run("SELECT COUNT(*) FROM document_extractions").require_one()[0] == int(not revise_during_prepare)
        assert connection.run("SELECT COUNT(*) FROM document_link_candidates").require_one()[0] == int(not revise_during_prepare)


def test_body_preparation_releases_pin_after_sql_transaction_rolls_back(tmp_path):
    index = fixtures.BuildCompanyEvidence(tmp_path)
    item = fixtures.DisclosureFixture("rollback", "关于收到立案告知书的公告")
    index.commit_page(
        DisclosurePartition("sse", NOW.date(), NOW.date()), DisclosurePage((item,), 1, False), NOW,
    )
    with SQLiteSession(index.path) as connection:
        connection.run(
            "CREATE TRIGGER reject_extraction BEFORE INSERT ON document_extractions "
            "BEGIN SELECT RAISE(ABORT,'fixture'); END"
        )
    with pytest.raises(RuntimeError, match="company_evidence_persistence_unavailable"):
        index.commit_document(item, fixtures.DocumentExtraction(_CASE), NOW)
    paths = tuple((tmp_path / "text").glob("*/*.txt.gz"))
    assert len(paths) == 1
    with SQLiteSession(index.path) as connection:
        assert tuple(connection.run("SELECT body_checked,body_hash FROM disclosures").require_one()) == (0, None)
        assert connection.run("SELECT COUNT(*) FROM document_extractions").require_one()[0] == 0
    index._documents.release(frozenset())
    assert not paths[0].exists(), "failed reference transaction must release its material pin"


@dataclass(frozen=True)
class _DocumentContext:
    observed_at: datetime
    started: float
    configuration: CompanySyncConfiguration






@pytest.mark.parametrize("boundary", ["compressed", "decompressed"])
def test_body_read_enforces_both_limits_and_preserves_oversized_material(tmp_path, boundary):
    files = CompanyDocumentFiles(tmp_path / "text", max_text_characters=1, reserve_bytes=1)
    raw = b"x" * 5
    digest = hashlib.sha256(raw).digest()
    path = files.root / digest.hex()[:2] / (digest.hex() + ".txt.gz")
    path.parent.mkdir(parents=True)
    payload = b"x" * 4101 if boundary == "compressed" else gzip.compress(raw, mtime=0)
    path.write_bytes(payload)
    with pytest.raises(ValueError, match="size_limit|integrity_invalid"):
        files.read(digest)
    assert path.read_bytes() == payload
