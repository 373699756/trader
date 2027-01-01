"""Exercise sealed Company projection, replay, minimal changes and rejection of invalid inputs."""

import json
from dataclasses import replace
from datetime import date, timedelta
from pathlib import Path

import pytest

from scripts.core.paths import PROJECT_ROOT
from scripts.download.company.company_projection import StageCompanyProjection
from tests.helpers.download.company.normalized_round import FINANCIAL_CUTOFF, FinancialObservation
from tests.helpers.download.company_resources import SQLiteCompanyFactsIndexFixture
from trader.download.domain.company_events import CompanyDataState
from trader.download.domain.company_evidence import CompanyRatio
from trader.download.domain.company_exclusions import CompanyExclusion, CompanyExclusionReason, CompanyExclusionSource
from trader.download.domain.company_facts import CompanyFacts
from trader.download.infra import company_shared_projection
from trader.download.infra.company_facts_index import CompanyInputReceipt, ReadCompanyPublicationIdentity
from trader.download.infra.company_financial_observations import (
    COMPANY_FINANCIAL_SCORING_POLICY_PREFIX,
    CompanyFinancialScoringSourceKey,
)
from trader.download.infra.company_projection_validation import ValidateCompanyProjectionRow
from trader.infra.serialization.canonical import CanonicalJsonBytes
from trader.infra.sqlite_connection import SQLiteConnectionOptions, SQLiteSession
from trader.infra.sqlite_publication import SqlitePublicationError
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
    shared = root / "shared"
    shared.mkdir()
    return writer, fact, shared


def _inventory(directory):
    return {entry.name: (entry.stat().st_mtime_ns, entry.read_bytes()) for entry in directory.iterdir()}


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
    assert result.changed == ("financial.jsonl",)
    after = _inventory(shared / "company")
    assert all(after[name] == before[name] for name in _NAMES - {"financial.jsonl"})
    changed = after["financial.jsonl"][1].splitlines()
    assert changed[1] == before["financial.jsonl"][1].splitlines()[1]
    assert json.loads(changed[0])["reports"][1]["values"]["book_value_per_share"] == 7.012345678912345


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
