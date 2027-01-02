"""The HTTP acceptance guard fails closed without substituting production services."""

from dataclasses import replace
from pathlib import Path

import pytest

from scripts.download.company import company_http_audit as audit
from tests.helpers.download.company.company_score_ledger import AT, BuildCompanyDocument, BuildCompanyFacts
from tests.helpers.download.company_resources import SQLiteCompanyFactsIndexFixture
from tests.helpers.recommendation.configuration import CompanyScoringPolicyFixture
from tests.helpers.shared.configuration import SQLitePolicyFixture
from tests.helpers.shared.reference_fixtures import PreparedFixture
from trader.download.domain.company_document_links import CompanyPublishedEvidenceLink
from trader.download.domain.company_events import CompanyEvidenceLink
from trader.download.infra.company_facts_index import CompanyInputReceipt
from trader.download.infra.company_shared_projection import ReadCompanyProjection
from trader.download.infra.reference_index import SQLiteReferenceIndex
from trader.download.infra.reference_shared_projection import ReadReferenceProjection
from trader.download.infra.shared_projection_stage import DownloadProjectionFiles
from trader.infra.share_files import ReadShareIdentity, UpdateShare
from trader.infra.sqlite_connection import SQLiteSession


def _guard(tmp_path):
    return audit._IoGuard((tmp_path.resolve(),), float("inf"))


def test_http_expected_links_require_a_verified_unchanged_share_without_source_database(tmp_path):
    policy = CompanyScoringPolicyFixture()
    sqlite = SQLitePolicyFixture()
    writer = SQLiteCompanyFactsIndexFixture(tmp_path / "published.sqlite3", event_policy=policy.events)
    writer.initialize()
    case = BuildCompanyDocument("case", "关于收到立案告知书的公告", "本公司收到证监会立案告知书〔2026〕调查1号。")
    fact = BuildCompanyFacts((case,))
    document = CompanyPublishedEvidenceLink(
        fact.code, "cninfo", "a" * 64, CompanyEvidenceLink("case", case.disclosure.title, case.disclosure.url, AT, True),
    )
    receipt = CompanyInputReceipt("cninfo", "case", fact.code, document.record_hash, writer.extraction_hash, bytes(32), AT)
    writer.publish((fact,), {"case": "cninfo"}, None, AT, receipts=(receipt,), document_links=(document,))
    projected = ReadCompanyProjection(
        writer.path, event_policy=policy.events, sqlite_policy=sqlite, include_positives=policy.enabled,
        cancel_requested=lambda: False,
    )
    index = SQLiteReferenceIndex(tmp_path / "company_st.sqlite3", sqlite_policy=sqlite)
    security = replace(PreparedFixture(AT).official_universe[0], source_version="exchange_security_master")
    reference = PreparedFixture(AT, (security,))
    index.publish(reference, reference.st_evidence, completion_clock=lambda: AT)
    metadata = ReadReferenceProjection(index.path, cutoff=AT, sqlite_policy=sqlite, cancel_requested=lambda: False)
    root = tmp_path / "share"
    UpdateShare(root, DownloadProjectionFiles(projected.files, metadata.files), AT)
    writer.path.rename(tmp_path / "detached.sqlite3")
    identity = ReadShareIdentity(root)
    assert identity is not None
    snapshot = audit._share_links(root, identity, policy, (fact.code,), _guard(tmp_path))
    assert snapshot.publication_hash == projected.publication and snapshot.links == (document,)
    assert not writer.path.exists()
    with pytest.raises(ValueError, match="share_changed"):
        audit._share_links(root, "0" * 64, policy, (fact.code,), _guard(tmp_path))
    coverage = root / "company" / "coverage.jsonl"
    coverage.write_bytes(coverage.read_bytes().replace(b"case", b"fake"))
    with pytest.raises(ValueError, match="share_file_mismatch"):
        audit._share_links(root, identity, policy, (fact.code,), _guard(tmp_path))


@pytest.mark.parametrize("event,args,counter", [
    ("open", ("example", "r", 0), "handler_file_attempts"),
    ("os.listdir", ("example",), "handler_file_attempts"),
    ("sqlite3.connect", ("example",), "handler_sql_attempts"),
    ("socket.connect", (None, ("127.0.0.1", 1)), "handler_network_attempts"),
])
def test_handler_io_is_denied_and_counted(tmp_path, event, args, counter):
    guard = _guard(tmp_path)
    token = audit._HANDLER.set(True)
    try:
        with pytest.raises(PermissionError):
            guard.audit(event, args)
    finally:
        audit._HANDLER.reset(token)
    assert getattr(guard, counter) == 1


def test_actual_python_file_open_is_blocked_by_the_scoped_audit_hook(tmp_path):
    path = tmp_path / "source"
    path.write_text("retained")
    guard = _guard(tmp_path)
    audit._install_hook()
    current = audit._CURRENT.set(guard)
    handler = audit._HANDLER.set(True)
    try:
        with pytest.raises(PermissionError, match="handler_file"):
            path.read_bytes()
    finally:
        audit._HANDLER.reset(handler)
        audit._CURRENT.reset(current)
    assert guard.handler_file_attempts == 1
    assert path.read_text() == "retained"


def test_actual_sqlite_connection_is_blocked_in_the_handler(tmp_path):
    guard = _guard(tmp_path)
    audit._install_hook()
    current = audit._CURRENT.set(guard)
    handler = audit._HANDLER.set(True)
    try:
        with pytest.raises(PermissionError, match="handler_sql"), SQLiteSession(":memory:"):
            pytest.fail("handler opened a SQLite session")
    finally:
        audit._HANDLER.reset(handler)
        audit._CURRENT.reset(current)
    assert guard.handler_sql_attempts == 1


def test_source_write_is_denied_before_the_file_is_created(tmp_path):
    path = tmp_path / "new-source"
    guard = _guard(tmp_path)
    audit._install_hook()
    current = audit._CURRENT.set(guard)
    try:
        with pytest.raises(PermissionError, match="business_write"):
            path.write_text("forbidden")
    finally:
        audit._CURRENT.reset(current)
    assert not path.exists() and guard.business_write_attempts == 1


def test_external_connect_is_refused_but_the_real_loopback_client_is_allowed(tmp_path):
    guard = _guard(tmp_path)
    guard.audit("socket.connect", (None, ("127.0.0.1", 1)))
    with pytest.raises(PermissionError, match="external_network"):
        guard.audit("socket.connect", (None, ("example.test", 443)))
    assert guard.external_network_attempts == 1


def test_writable_sqlite_uri_is_refused_without_reinterpreting_the_location(tmp_path):
    guard = _guard(tmp_path)
    with pytest.raises(PermissionError, match="write_connection"):
        guard.audit("sqlite3.connect", ((tmp_path / "source.sqlite3").as_uri() + "?mode=rw",))
    guard.audit("sqlite3.connect", ((tmp_path / "source.sqlite3").as_uri() + "?mode=ro",))
    assert guard.business_write_attempts == 1


def test_invalid_scope_is_rejected_before_building_a_system(tmp_path):
    with pytest.raises(ValueError, match="arguments_invalid"):
        audit.AuditCompanyHttp(Path("absent"), expected_publication_hash="a" * 64, codes=(), budget_seconds=1)


def test_loopback_request_uses_bounded_shared_transport_and_preserves_non_success_json(tmp_path):
    import json
    import threading
    import time

    from werkzeug.serving import make_server

    from trader.bootstrap import OpenExternalHttp

    def application(environ, start_response):
        start_response("400 Bad Request", [("Content-Type", "application/json")])
        return [json.dumps({"query": environ["QUERY_STRING"]}).encode()]

    server = make_server("127.0.0.1", 0, application, request_handler=audit._QuietHandler)
    server.timeout = 1
    thread = threading.Thread(target=server.handle_request)
    thread.start()
    try:
        guard = audit._IoGuard((tmp_path.resolve(),), time.monotonic() + 5)
        with OpenExternalHttp(deadline_limit=guard.deadline) as transport:
            status, payload = audit._request(server.server_port, "/?evidence_id=one", guard, transport)
        assert status == 400 and payload == {"query": "evidence_id=one"}
    finally:
        thread.join(timeout=5)
        server.server_close()
    assert not thread.is_alive()
