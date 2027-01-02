"""Training reads one fresh immutable publication and its verified original receipts."""

import json
from dataclasses import replace
from datetime import date, datetime, timedelta
from urllib.parse import parse_qs, urlsplit
from zoneinfo import ZoneInfo

import pytest

from scripts.download.market.reference_projection import StageReferenceProjection
from tests.helpers.download.company.company_score_ledger import BuildCompanyFacts
from tests.helpers.download.company_resources import SQLiteCompanyFactsIndexFixture
from tests.helpers.download.configuration import CompanyEventPolicyFixture
from tests.helpers.shared.configuration import SQLitePolicyFixture
from tests.helpers.shared.reference_fixtures import PreparedFixture
from trader.download.domain.company_exclusions import CompanyExclusion, CompanyExclusionReason, CompanyExclusionSource
from trader.download.infra.cninfo_industry import CninfoIndustryClient
from trader.download.infra.company_facts_index import ReadCompanyPublicationIdentity
from trader.download.infra.company_shared_projection import ReadCompanyProjection
from trader.download.infra.current_industry_publication import CurrentIndustryCache, CurrentIndustryPublication
from trader.download.infra.industry_query_index import SQLiteIndustryQueryIndex
from trader.download.infra.reference_index import SQLiteReferenceIndex
from trader.download.infra.reference_shared_projection import ReadReferenceProjection, ValidateReferenceProjection
from trader.download.infra.share_industry import ShareIndustry
from trader.download.infra.share_inputs import PublishedShareInputs, ShareExclusions
from trader.download.infra.shared_projection_stage import DownloadProjectionFiles
from trader.infra.http_contracts import HttpResponse
from trader.infra.http_transport import RequestsHttpTransport
from trader.infra.serialization.canonical import CanonicalJsonBytes
from trader.infra.share_files import UpdateShare
from trader.infra.sqlite_connection import SQLiteSession, SQLiteTransaction
from trader.recommendation.infra.market_data.published_references import PublishedReferences

_AT = datetime(2026, 11, 6, 12, tzinfo=ZoneInfo("Asia/Shanghai"))
_DECEMBER = datetime(2026, 12, 1, tzinfo=_AT.tzinfo)
_STANDARD = "中国上市公司协会上市公司行业分类标准"


@pytest.fixture
def publication(tmp_path):
    calls = []
    now = [_AT]

    def execute(request):
        parsed = urlsplit(request.url)
        calls.append(request.url)
        if parsed.path.endswith("p_public0002"):
            records = [
                {"SORTCODE": code, "PARENTCODE": parent, "SORTNAME": name, "F001V": None, "F002D": None,
                 "F003V": "008001", "F004V": _STANDARD}
                for code, parent, name in (("0", "008", "中上协行业分类"), ("J", "0", "金融业"),
                                          ("J66", "J", "货币金融服务"), ("J661", "J66", "中央银行服务"))
            ]
        else:
            code = parse_qs(parsed.query)["scode"][0]
            records = [] if code == "600002" else [{
                "SECCODE": code, "SECNAME": "测试股份", "ORGNAME": "测试股份有限公司", "VARYDATE": "2024-09-30",
                "F001V": "008001", "F002V": _STANDARD, "F003V": "J661", "F004V": "金融业",
                "F005V": None, "F006V": "货币金融服务", "F007V": "中央银行服务", "F008C": "1",
            }]
        return HttpResponse(200, json.dumps({"resultcode": 200, "count": len(records), "records": records}, ensure_ascii=False).encode())

    with RequestsHttpTransport(execute_request=execute) as transport:
        source = CurrentIndustryPublication(
            tmp_path / "industry.sqlite3",
            CninfoIndustryClient(transport, request_headers=lambda: (("Accept-Enckey", "fixture"),)),
            sqlite_policy=SQLitePolicyFixture(),
            clock=lambda: now[0],
        )
        security = PreparedFixture(_AT).official_universe[0]
        universe = tuple(replace(security, code=code) for code in ("600001", "600002"))
        source.fetch(_AT, universe, (date(2024, 1, 1), _AT.date()))
        yield source, universe, now, calls


def _cache(source):
    return CurrentIndustryCache(source.path, sqlite_policy=source.sqlite_policy)


def _index(source):
    return SQLiteIndustryQueryIndex(source.path, "cninfo_industry_queries", sqlite_policy=source.sqlite_policy)


def test_service_pins_one_download_and_observes_only_new_identities(publication, tmp_path):
    source, universe, _now, _calls = publication
    policy = CompanyEventPolicyFixture()
    stamp = _AT + timedelta(minutes=1)
    root = tmp_path / "share"
    service = PublishedShareInputs(root, policy, True, lambda: stamp)
    assert not root.exists()
    reference_index = SQLiteReferenceIndex(tmp_path / "company_st.sqlite3", sqlite_policy=source.sqlite_policy)
    company_index = SQLiteCompanyFactsIndexFixture(tmp_path / "company.sqlite3")
    company_index.initialize()
    fact = BuildCompanyFacts(at=_AT)
    company_index.publish((fact,), {}, None, _AT)
    original = CompanyExclusion(
        "600001", CompanyExclusionReason.MANUAL_BLACKLIST, _AT, CompanyExclusionSource.STRATEGY_CONFIG,
        "config:blacklist:600001:" + "b" * 64, bytes(32),
    )
    company_index.record_exclusions((original,))
    current = _cache(source).read_fresh_snapshot(_AT)
    security = replace(universe[0], source_version="exchange_security_master")

    def publish(at):
        issue = security if at == _AT else replace(security, name="更新股份")
        reference = PreparedFixture(at, (issue,), industry_version="industry-query:" + current.publication_hash)
        reference_index.publish(reference, reference.st_evidence, completion_clock=lambda: at)
        meta = ReadReferenceProjection(
            reference_index.path, cutoff=at, sqlite_policy=source.sqlite_policy, cancel_requested=lambda: False,
        )
        company = ReadCompanyProjection(
            company_index.path, event_policy=policy, sqlite_policy=source.sqlite_policy, include_positives=True,
            cancel_requested=lambda: False,
        )
        UpdateShare(root, DownloadProjectionFiles(company.files, meta.files), at)
        return reference, company.publication

    first, version = publish(_AT)
    training = ShareIndustry(root)
    grouping = training.read(_AT)
    assert grouping == current.project(("600001",))
    assert training.read(stamp) is grouping
    with pytest.raises(ValueError, match="publication_expired"):
        training.read(_DECEMBER)
    with pytest.raises(InterruptedError):
        service.identity(cancel_requested=lambda: True)
    ticks = iter((0.0, 180.0))
    with pytest.raises(TimeoutError, match="share_observation_timeout"):
        PublishedShareInputs(root, policy, True, lambda: stamp, timer=lambda: next(ticks)).read()
    references = PublishedReferences(service.read, service.identity, service.read_industries, max_age_seconds=3600)
    references.require_for_preload()
    assert references.model_industry_health().last_source_time == _cache(source).read_reference_rows(_AT)[0].source_time
    assert service.read() == first and service.publication_version() == version
    assert service.read_industries(_AT) == _cache(source).read_reference_rows(_AT)
    assert service.exclusions == (original,)
    local = SQLiteCompanyFactsIndexFixture(tmp_path / "local.sqlite3")
    exclusions = ShareExclusions(service, local)
    later = replace(original, code="600002", source_key="config:blacklist:600002:" + "b" * 64)
    assert exclusions.record_exclusions((original, later)) == 1
    assert local.read_exclusions() == (later,) and exclusions.read_exclusions() == (original, later)
    with pytest.raises(ValueError, match="conflict"):
        exclusions.record_exclusions((replace(original, evidence_hash=b"x" * 32),))

    with SQLiteSession(company_index.path) as connection:
        parent = ReadCompanyPublicationIdentity(connection)
    company_index.publish((replace(fact, pending_document_count=2),), {}, parent, stamp)
    second, new_version = publish(stamp)
    with pytest.raises(ValueError, match="in_future"):
        training.read(_AT)
    assert training.read(stamp) == grouping
    assert service.identity() == second.identity != first.identity
    assert service.publication_identity() == new_version != version
    assert service.read() == first and service.publication_version() == version
    captured = []
    service.visit(("600001",), captured.append)
    assert captured[0].pending_document_count == 0
    assert service.read_document_links(("600001",)).publication_hash == version
    assert not service.read_financial_scoring_observations(("600001",), as_of=stamp)
    with pytest.raises(ValueError, match="time_mismatch"):
        service.read_industries(stamp)
    with pytest.raises(ValueError, match="after_clock"):
        PublishedShareInputs(root, policy, True, lambda: _AT).read()
    damaged = root / "company" / "financial.jsonl"
    damaged.write_bytes(b"{}\n")
    with pytest.raises(ValueError, match="size_mismatch"):
        training.read(stamp)
    with pytest.raises(ValueError):
        service.publication_identity()
    assert service.read() == first and service.publication_version() == version


def test_meta_projects_verified_industry_and_gaps_only_for_the_bound_publication(publication, tmp_path):
    source, universe, _now, calls = publication
    calls.clear()
    current = _cache(source).read_fresh_snapshot(_AT)
    securities = tuple(replace(item, source_version="exchange_security_master") for item in universe)
    reference = PreparedFixture(
        _AT, (*securities, replace(securities[0], code="600003")), industry_version="industry-query:" + current.publication_hash,
    )
    index = SQLiteReferenceIndex(tmp_path / "company_st.sqlite3", sqlite_policy=source.sqlite_policy)
    index.publish(reference, reference.st_evidence, completion_clock=lambda: _AT)
    shared = tmp_path / "shared"
    shared.mkdir()
    before = source.path.read_bytes()
    staged = StageReferenceProjection(index.path, shared, cutoff=_AT)
    files = {item.name: item.read_bytes() for item in (shared / "meta").iterdir()}
    restored = ValidateReferenceProjection(files, cutoff=_AT)
    assert restored == staged.projection.snapshot
    assert restored.industry == current.project(("600001", "600002", "600003"))
    assert restored.industry_rows == _cache(source).read_reference_rows(_AT)
    rows = [json.loads(row) for row in files["industry.jsonl"].splitlines()]
    observation = rows[0]["observation"]
    assert observation["response_sha256"] == restored.industry_rows[0].payload_hash
    assert observation["received_at"] == restored.industry_rows[0].source_time.isoformat()
    assert rows[0] == {
        "code": "600001", "industry_id": "capco:J66货币金融服务", "name": "货币金融服务",
        "effective_date": "2024-09-30", "reason": None, "observation": observation,
    }
    assert [row["reason"] for row in rows[1:]] == ["industry_records_empty", "current_industry_not_published"]
    for change in (
        {"observation": None},
        {"observation": observation | {"response_sha256": "0" * 64}},
        {"observation": observation | {"received_at": (_AT - timedelta(minutes=1)).isoformat()}},
        {"industry_id": "capco:J67资本市场服务", "name": "资本市场服务"},
        {"effective_date": "2024-09-29"}, {"effective_date": "2026-11-07"}, {"reason": "reference_industry_unbound"},
    ):
        changed = [rows[0] | change, *rows[1:]]
        data = b"".join(CanonicalJsonBytes(row, ascii_only=False) + b"\n" for row in changed)
        with pytest.raises(ValueError):
            ValidateReferenceProjection(files | {"industry.jsonl": data}, cutoff=_AT)
    later = _AT + timedelta(minutes=1)
    calendar = json.loads(files["calendar.json"])
    calendar["meta"]["completed_at"] = later.isoformat()
    calendar["meta"]["industry"]["observed_at"] = later.isoformat()
    with pytest.raises(ValueError, match="after_cutoff"):
        ValidateReferenceProjection(
            files | {"calendar.json": CanonicalJsonBytes(calendar, ascii_only=False) + b"\n"}, cutoff=later,
        )
    wrong = replace(reference, industry_version="industry-query:" + "0" * 64)
    index.publish(wrong, wrong.st_evidence, completion_clock=lambda: later)
    with pytest.raises(ValueError, match="reference_industry_mismatch"):
        StageReferenceProjection(index.path, shared, cutoff=later)
    assert before == source.path.read_bytes() and calls == []
    original = source.path.rename(tmp_path / "isolated.sqlite3")
    with pytest.raises(ValueError, match="reference_industry_database_invalid"):
        StageReferenceProjection(index.path, shared, cutoff=_AT)
    assert not source.path.exists()
    source.path.symlink_to(original)
    with pytest.raises(ValueError, match="reference_industry_database_invalid"):
        StageReferenceProjection(index.path, shared, cutoff=_AT)
    assert files == {item.name: item.read_bytes() for item in (shared / "meta").iterdir()}


def test_snapshot_uses_publication_time_native_name_and_verified_gap_without_network(publication):
    source, _universe, _now, calls = publication
    before = source.path.read_bytes()
    calls.clear()
    snapshot = _cache(source).read_fresh_snapshot(_DECEMBER - timedelta(microseconds=1))
    assert snapshot.observed_at == _AT
    assert snapshot.refresh_after == _DECEMBER
    assert snapshot.publication_hash == _index(source).latest(_AT.date()).digest
    assert snapshot.members[0].reference.industry_id == "capco:J66货币金融服务"
    assert snapshot.members[0].name == "货币金融服务"
    assert snapshot.gaps[0].code == "600002"
    assert snapshot.gaps[0].reason == "industry_records_empty"
    assert snapshot.project(("600001", "600003")).gaps[0].reason == "current_industry_not_published"
    assert calls == []
    assert source.path.read_bytes() == before


def test_snapshot_refuses_absent_or_expired_publication_without_network(publication, tmp_path):
    source, _universe, _now, calls = publication
    missing = CurrentIndustryCache(tmp_path / "missing.sqlite3", sqlite_policy=source.sqlite_policy)
    with pytest.raises(ValueError, match="current_industry_not_published"):
        missing.read_fresh_snapshot(_AT)
    assert not missing.path.exists()
    calls.clear()
    with pytest.raises(ValueError, match="current_industry_publication_expired"):
        _cache(source).read_fresh_snapshot(_DECEMBER)
    assert calls == []


def test_refresh_changes_evidence_but_not_semantic_grouping_identity(publication):
    source, universe, now, _calls = publication
    before = _cache(source).read_fresh_snapshot(_AT).project(("600001",))
    now[0] = _DECEMBER
    source.fetch(now[0], universe, (date(2024, 1, 1), now[0].date()))
    after = _cache(source).read_fresh_snapshot(now[0]).project(("600001",))
    assert after.content_hash == before.content_hash
    assert after.publication_hash != before.publication_hash
    assert after.observed_at != before.observed_at


@pytest.mark.parametrize("table,assignment", (
    ("industry_source_document", "payload=x'00'"),
    ("industry_source_document", "receipt_hash=zeroblob(32)"),
))
def test_snapshot_rejects_missing_or_damaged_original_receipts(publication, table, assignment):
    source, _universe, _now, _calls = publication
    with SQLiteSession(source.path) as connection, SQLiteTransaction(connection):
        connection.run(f"UPDATE {table} SET {assignment} WHERE request_key='cninfo:p_stock2110:600001'")
    with pytest.raises(ValueError, match="current_industry_source_evidence_invalid"):
        _cache(source).read_fresh_snapshot(_AT)


@pytest.mark.parametrize("damage", ("digest", "structure", "checked_date"))
def test_strict_latest_rejects_bad_newest_publication_instead_of_using_older_good_record(publication, damage):
    source, universe, now, _calls = publication
    index = _index(source)
    old = index.latest(_AT.date())
    now[0] += timedelta(days=1)
    source.fetch(now[0], (*universe, replace(universe[0], code="600003")), (date(2024, 1, 1), now[0].date()))
    if damage in ("digest", "checked_date"):
        with SQLiteSession(source.path) as connection, SQLiteTransaction(connection):
            assignment = "content_hash=zeroblob(32)" if damage == "digest" else "checked_date='invalid'"
            connection.run(f"UPDATE current_industry_query SET {assignment} WHERE as_of_date=?", (now[0].date().isoformat(),))
        assert index.latest(now[0].date()) == old
        reason = "industry_query_publication_invalid"
    else:
        index.save(
            "cninfo_industry", now[0].date(), now[0].date(), json.dumps({"rows": []}), check_before_commit=lambda: None,
        )
        reason = "current_industry_payload_incompatible"
    with pytest.raises(ValueError, match=reason):
        _cache(source).read_fresh_snapshot(now[0])
