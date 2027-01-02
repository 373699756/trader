"""Exercise sealed Company projection, replay, minimal changes and rejection of invalid inputs."""

import json
from dataclasses import replace
from datetime import date, timedelta
from pathlib import Path

import pytest

from scripts.core.paths import PROJECT_ROOT
from scripts.download.company.company_projection import StageCompanyProjection
from scripts.infra.shared_preview import ReadSharedSnapshot
from tests.helpers.download.company.normalized_round import FINANCIAL_CUTOFF, FinancialObservation
from tests.helpers.download.company_resources import SQLiteCompanyFactsIndexFixture
from tests.helpers.download.company_round import CompanySyncRoundFixture
from tests.helpers.shared.configuration import SQLitePolicyFixture
from tests.helpers.shared.reference_fixtures import PreparedFixture
from trader import bootstrap
from trader.download.domain.company_events import CompanyDataState
from trader.download.domain.company_evidence import CompanyRatio
from trader.download.domain.company_exclusions import CompanyExclusion, CompanyExclusionReason, CompanyExclusionSource
from trader.download.domain.company_facts import CompanyFacts
from trader.download.domain.history_maintenance import HistoryMaintenanceStatus
from trader.download.domain.security_master import ListedSecurity
from trader.download.infra import company_shared_projection
from trader.download.infra.company_facts_index import CompanyInputReceipt, ReadCompanyPublicationIdentity
from trader.download.infra.company_facts_reader import SQLiteCompanyEvidenceReader
from trader.download.infra.company_financial_observations import (
    COMPANY_FINANCIAL_SCORING_POLICY_PREFIX,
    CompanyFinancialScoringSourceKey,
)
from trader.download.infra.company_projection_validation import ValidateCompanyProjectionRow
from trader.download.infra.company_share_reader import ReadCompanyShare
from trader.download.infra.reference_index import SQLiteReferenceIndex
from trader.infra.serialization.canonical import CanonicalJsonBytes
from trader.infra.settings import LoadRuntimeSettings
from trader.infra.settings.data_paths import DataPaths
from trader.infra.sqlite_connection import SQLiteConnectionOptions, SQLiteSession
from trader.infra.sqlite_publication import SqlitePublicationError
from trader.recommendation.infra.market_data.selection_financials import PublishedSelectionFinancials
from trader.recommendation.infra.settings.loading import LoadStrategySettings

_NAMES = {"financial.jsonl", "risks.jsonl", "pledge.jsonl", "unlock.jsonl", "coverage.jsonl"}
_SECRET = "fixture-private-document"


def _publication(root: Path):
    database = root / "company_published.sqlite3"
    policy = LoadStrategySettings(PROJECT_ROOT / "config/strategy.json").company_scoring.events
    writer = SQLiteCompanyFactsIndexFixture(database, event_policy=policy)
    writer.initialize()
    observation = FinancialObservation(eps=0.0)
    report = observation.financial
    old = replace(report, report_date=date(2026, 6, 30))
    latest = replace(report, revenue_growth_pct=None)
    fact = CompanyFacts(
        code=report.code, financial=old, latest_financial=latest, financial_state=CompanyDataState.PARTIAL,
        pledge=CompanyRatio(report.code, report.report_date, 0.0), pledge_state=CompanyDataState.COMPLETE,
        unlock_schedule=(CompanyRatio(report.code, date(2026, 12, 10), 0.12345678912345),),
        unlock_checked_at=FINANCIAL_CUTOFF, unlock_coverage_end=date(2027, 2, 1),
        unlock_state=CompanyDataState.PARTIAL, risk_events=(), positive_events=(),
        review_reasons=(), pending_document_count=0, announcement_coverage_start=None,
        announcement_coverage_end=None, announcement_state=CompanyDataState.UNAVAILABLE,
        checked_at=FINANCIAL_CUTOFF, published_at=FINANCIAL_CUTOFF,
    )
    other = FinancialObservation(code="600002").financial
    second = replace(fact, code=other.code, financial=other, latest_financial=other, pledge=None,
                     pledge_state=CompanyDataState.UNAVAILABLE, unlock_schedule=())
    scope = "e" * 64
    scoring = CompanyInputReceipt(
        "eastmoney_financial", CompanyFinancialScoringSourceKey(scope, observation), fact.code, observation.record_hash,
        writer.extraction_hash, None, FINANCIAL_CUTOFF, "valid", COMPANY_FINANCIAL_SCORING_POLICY_PREFIX + scope,
    )
    writer.publish((second, fact), {}, None, FINANCIAL_CUTOFF, receipts=(scoring,), financial_observations=(observation,))
    writer.record_exclusions((CompanyExclusion(
        fact.code, CompanyExclusionReason.DELISTING, FINANCIAL_CUTOFF,
        CompanyExclusionSource.SECURITY_MASTER, _SECRET, bytes(32),
    ),))
    shared = root / "share"
    shared.mkdir()
    return writer, fact, shared


def _inventory(directory):
    return {entry.name: (entry.stat().st_mtime_ns, entry.read_bytes()) for entry in directory.iterdir()}


@pytest.mark.parametrize(("target", "fill"), (("all", False), ("company", True)))
def test_sync_exports_only_committed_groups_and_preserves_pending_status(tmp_path, monkeypatch, target, fill):
    paths = DataPaths(tmp_path)
    paths.company.parent.mkdir()
    writer, _, _ = _publication(paths.company.parent)
    runtime = replace(LoadRuntimeSettings(PROJECT_ROOT / "config/runtime.json", offline=True), data_paths=paths)
    with SQLiteSession(writer.path, SQLiteConnectionOptions(read_only=True)) as connection:
        head = ReadCompanyPublicationIdentity(connection)
    assert head is not None
    completed = head.published_at + timedelta(days=1, minutes=2)
    security = ListedSecurity("600001", "测试股份", "main", date(1999, 1, 1), None, "exchange_security_master")
    prepared = PreparedFixture(completed - timedelta(minutes=1), (security,))
    index = SQLiteReferenceIndex(paths.reference_database, sqlite_policy=bootstrap.BuildSQLitePolicy(runtime))
    index.publish(prepared, prepared.st_evidence, completion_clock=lambda: completed)
    company = replace(CompanySyncRoundFixture(FINANCIAL_CUTOFF), publication_hash=head.content_hash.hex())
    history = HistoryMaintenanceStatus(
        "completed", None, paths.history, "tencent", None, "a" * 64, completed.date(), completed.date(), 0,
    )
    monkeypatch.setattr(bootstrap, "_utc_now", lambda: completed + timedelta(seconds=1))
    monkeypatch.setattr(bootstrap, "LoadRuntimeSettings", lambda _: runtime)
    monkeypatch.setattr(bootstrap, "_prepare_reference", lambda *args, **kwargs: prepared)
    monkeypatch.setattr(bootstrap, "ExecuteHistoryDownload", lambda *args, **kwargs: history)
    monkeypatch.setattr(bootstrap, "ExecuteCompanySync", lambda *args, **kwargs: company)

    def sync():
        return bootstrap.ExecuteSync(runtime.config_path, target, backfill_announcements=fill)

    shared = tmp_path / "share"
    if fill:
        shared.mkdir()
    result = sync()
    assert result.exit_code == 0 and result.export is not None
    assert result.export.company_published_at == head.published_at
    assert result.export.reference_completed_at == result.export.cutoff == completed
    assert result.export.files == result.export.changed and len(result.export.files) == 10
    assert len(ReadSharedSnapshot(shared).files) == 9
    before = {name: (shared / name).stat().st_mtime_ns for name in result.export.files}
    company = replace(company, inputs_settled=False)
    pending = sync()
    assert pending.exit_code == 1 and pending.tasks[-1].status == "pending"
    assert pending.export is not None and pending.export.changed == ()
    company = replace(company, publication_hash="0" * 64)
    assert sync().failure == "shared_export_failed"
    company = replace(company, publication_hash="")
    assert sync().export is None
    assert {name: (shared / name).stat().st_mtime_ns for name in before} == before
    if fill:
        return

    # A new completion changes calendar.json and the manifest. Fail after the
    # calendar replacement and require the previous batch to remain readable.
    company = replace(company, publication_hash=head.content_hash.hex())
    index.publish(prepared, prepared.st_evidence, completion_clock=lambda: completed + timedelta(seconds=1))
    previous = ReadSharedSnapshot(shared)
    original = Path.replace
    attempted = []

    def fail_manifest(path, destination):
        attempted.append(destination.name)
        if destination.name == "manifest.json":
            raise OSError("write failed")
        return original(path, destination)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "replace", fail_manifest)
        failed = sync()
    assert failed.failure == "shared_export_failed" and failed.export is None
    assert attempted == ["calendar.json", "manifest.json"] and ReadSharedSnapshot(shared) == previous
    assert sync().export.changed == ("meta/calendar.json", "manifest.json")
    damaged = shared / "company/financial.jsonl"
    damaged.write_bytes(b"{}\n")
    assert sync().failure == "shared_export_failed" and damaged.read_bytes() == b"{}\n"


def test_projection_replays_unchanged_and_localizes_one_field_update(tmp_path):
    writer, fact, shared = _publication(tmp_path)
    database = writer.path
    original = database.read_bytes()
    staged = StageCompanyProjection(database, shared)
    assert set(staged.changed) == _NAMES
    assert [path.name for path in shared.iterdir()] == ["company"]
    before = _inventory(shared / "company")
    assert len(before) == 5
    for name, (_, contents) in before.items():
        assert _SECRET.encode() not in contents and b"policy_id" not in contents and b"generated_at" not in contents
        rows = [json.loads(line) for line in contents.splitlines()]
        assert contents == b"".join(CanonicalJsonBytes(row, ascii_only=False) + b"\n" for row in rows)
        keys = [ValidateCompanyProjectionRow(name, row) for row in rows]
        assert keys == sorted(set(keys))
    finance, same = (json.loads(line) for line in before["financial.jsonl"][1].splitlines())
    assert [item["uses"] for item in finance["reports"]] == [["financial"], ["latest_financial"], ["d25"]]
    assert finance["reports"][1]["values"]["revenue_growth_pct"] is None
    assert finance["reports"][2]["values"]["basic_eps"] == 0
    assert same["reports"][0]["uses"] == ["financial", "latest_financial"]
    assert json.loads(before["unlock.jsonl"][1])["ratio_pct"] == 0.12345678912345
    assert len(before["coverage.jsonl"][1].splitlines()) == 2
    with pytest.raises(ValueError, match="after_cutoff"):
        ValidateCompanyProjectionRow("financial.jsonl", finance, cutoff=FINANCIAL_CUTOFF - timedelta(seconds=1))
    assert not StageCompanyProjection(database, shared).changed
    assert _inventory(shared / "company") == before
    assert database.read_bytes() == original
    altered = replace(fact, latest_financial=replace(fact.latest_financial, book_value_per_share=7.012345678912345))
    with SQLiteSession(database, SQLiteConnectionOptions(read_only=True)) as connection:
        parent = ReadCompanyPublicationIdentity(connection)
        writer.publish((altered,), {}, parent, FINANCIAL_CUTOFF)
        wal = Path(f"{database}-wal")
        committed = wal.read_bytes()
        assert committed
        result = StageCompanyProjection(database, shared)
        assert wal.read_bytes() == committed
    assert result.changed == ("financial.jsonl", "coverage.jsonl")
    after = _inventory(shared / "company")
    assert all(after[name] == before[name] for name in _NAMES - {"financial.jsonl", "coverage.jsonl"})
    assert after["coverage.jsonl"][1].splitlines()[1:] == before["coverage.jsonl"][1].splitlines()[1:]
    changed = after["financial.jsonl"][1].splitlines()
    assert changed[1] == before["financial.jsonl"][1].splitlines()[1]
    assert json.loads(changed[0])["reports"][1]["values"]["book_value_per_share"] == 7.012345678912345


def test_share_preserves_formal_latest_d25_and_exclusion_evidence(tmp_path):
    writer, fact, shared = _publication(tmp_path)
    strategy = LoadStrategySettings(PROJECT_ROOT / "config/strategy.json").company_scoring
    formal = SQLiteCompanyEvidenceReader(writer.path, event_policy=strategy.events, sqlite_policy=SQLitePolicyFixture())
    StageCompanyProjection(writer.path, shared)
    files = {path.name: path.read_bytes() for path in (shared / "company").iterdir()}
    codes = ("600002", fact.code, "600003", fact.code)
    reader = ReadCompanyShare(files, cutoff=FINANCIAL_CUTOFF, event_policy=strategy.events,
                              include_positives=strategy.enabled)
    captured = []
    reader.visit(codes, captured.append)
    assert reader.publication_version() == formal.publication_version() == reader.publication_identity()
    assert tuple(captured) == formal.read(codes)
    assert reader.read_document_links(codes) == formal.read_document_links(codes)
    assert reader.read_financial_scoring_observations(codes, as_of=FINANCIAL_CUTOFF) == (
        formal.read_financial_scoring_observations(codes, as_of=FINANCIAL_CUTOFF)
    )
    assert not reader.read_financial_scoring_observations(codes, as_of=FINANCIAL_CUTOFF - timedelta(seconds=1))
    exclusion, = reader.exclusions
    assert exclusion.reason == CompanyExclusionReason.DELISTING and exclusion.source_key != _SECRET
    with pytest.raises(ValueError, match="policy_mismatch"):
        ReadCompanyShare(files, cutoff=FINANCIAL_CUTOFF, event_policy=strategy.events,
                         include_positives=not strategy.enabled)
    with pytest.raises(InterruptedError):
        ReadCompanyShare(files, cutoff=FINANCIAL_CUTOFF, event_policy=strategy.events,
                         include_positives=strategy.enabled, cancel_requested=lambda: True)


def test_research_supplements_only_the_matching_issuer_receipt_and_preserves_d25(tmp_path):
    writer, fact, shared = _publication(tmp_path)
    strategy = LoadStrategySettings(PROJECT_ROOT / "config/strategy.json").company_scoring
    StageCompanyProjection(writer.path, shared)
    files = {path.name: path.read_bytes() for path in (shared / "company").iterdir()}
    finance, other = (json.loads(line) for line in files["financial.jsonl"].splitlines())
    old, latest, source = finance["reports"]
    missing = FinancialObservation(eps=None)
    source["values"]["basic_eps"] = None
    source["scoring_observation"]["record_sha256"] = missing.record_hash
    proof = {
        "fields": ["basic_eps"], "adopted_at": FINANCIAL_CUTOFF, "supplier_sha256": missing.record_hash,
        "revision_sha256": "a" * 64, "original_sha256": "b" * 64,
    }
    codes = (fact.code,)

    def read(*proofs):
        latest["formal_references"] = list(proofs)
        content = b"".join(CanonicalJsonBytes(row, ascii_only=False) + b"\n" for row in (finance, other))
        return ReadCompanyShare(
            files | {"financial.jsonl": content}, cutoff=FINANCIAL_CUTOFF, event_policy=strategy.events,
            include_positives=strategy.enabled,
        )

    reader = read(proof)
    view = PublishedSelectionFinancials(reader, 550)
    assert not view.financials(codes, FINANCIAL_CUTOFF - timedelta(microseconds=1))
    assert not view.financials(codes, FINANCIAL_CUTOFF + timedelta(days=551))
    row, = view.financials(codes, FINANCIAL_CUTOFF)
    assert row.basic_eps == 0 and row.supplemented == ("basic_eps",) and row.source == "supplemented"
    detail, = reader.read_research_financials(codes, as_of=FINANCIAL_CUTOFF)
    assert detail.supplier_digest == missing.record_hash and detail.adopted_at == FINANCIAL_CUTOFF
    assert detail.original_digest == "b" * 64 and detail.revision_digest == "a" * 64
    untouched, = reader.read_financial_scoring_observations(codes, as_of=FINANCIAL_CUTOFF)
    assert untouched.observation == missing
    for proofs in ((), (proof | {"supplier_sha256": "0" * 64},), (proof, proof), (proof | {"fields": ["roe_pct"]},)):
        plain, = read(*proofs).read_research_financials(codes, as_of=FINANCIAL_CUTOFF)
        assert plain.financial.basic_eps is None and not plain.supplemented
    latest["values"]["roe_pct"] = 21
    conflict, = read(proof).read_research_financials(codes, as_of=FINANCIAL_CUTOFF)
    assert not conflict.supplemented
    latest["values"]["roe_pct"] = source["values"]["roe_pct"]
    latest["report_date"] = old["report_date"]
    earlier, = read(proof).read_research_financials(codes, as_of=FINANCIAL_CUTOFF)
    assert not earlier.supplemented


def test_projection_rejects_changed_seal_and_external_path_escape(tmp_path, monkeypatch):
    writer, _, shared = _publication(tmp_path)
    verify = company_shared_projection.VerifySQLiteFile
    database = writer.path

    def replace_seal(*args, **kwargs):
        checked = verify(*args, **kwargs)
        if "previous" not in kwargs:
            receipt = Path(f"{database}.sha256")
            replacement = tmp_path / "replacement"
            replacement.write_bytes(receipt.read_bytes())
            replacement.replace(receipt)
        return checked

    monkeypatch.setattr(company_shared_projection, "VerifySQLiteFile", replace_seal)
    with pytest.raises(ValueError, match="publication_changed"):
        StageCompanyProjection(database, shared)
    assert not (shared / "company").exists()
    with pytest.raises(ValueError, match="overlaps"):
        StageCompanyProjection(database, tmp_path)
    with pytest.raises(ValueError, match="outside"):
        StageCompanyProjection(database, PROJECT_ROOT)
    Path(f"{database}.sha256").write_bytes(b"broken")
    with pytest.raises(SqlitePublicationError):
        StageCompanyProjection(database, shared)
    assert not (shared / "company").exists()


@pytest.mark.parametrize("field, value", (("ratio_pct", True), ("body", "secret"), ("day", "invalid"),
                                         ("code", 600001), ("proof_sha256", ["receipt"])))
def test_projection_rejects_unknown_fields_and_invalid_values(field, value):
    row = {"code": "600001", "day": "2026-12-10", "ratio_pct": 0.0, "proof_sha256": []}
    row[field] = value
    with pytest.raises(ValueError):
        ValidateCompanyProjectionRow("unlock.jsonl", row)
