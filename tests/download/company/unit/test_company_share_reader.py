"""The service must recover the evidence and first availability that SQLite published."""

import json
from dataclasses import replace
from datetime import timedelta

import pytest

from tests.helpers.download.company.company_score_ledger import (
    AT,
    AssessCompanyFacts,
    BuildCompanyDocument,
    BuildCompanyFacts,
)
from tests.helpers.download.company_resources import SQLiteCompanyEvidenceReaderFixture, SQLiteCompanyFactsIndexFixture
from tests.helpers.download.configuration import CompanyEventPolicyFixture
from tests.helpers.recommendation.company_research import PublishedCompanyResearchFixture
from tests.helpers.shared.configuration import SQLitePolicyFixture
from tests.helpers.shared.reference_fixtures import PreparedFixture
from trader.download.domain.company_document_links import CompanyPublishedEvidenceLink
from trader.download.domain.company_events import CompanyEvidenceLink, CompanyReviewReason
from trader.download.domain.company_exclusions import CompanyExclusion, CompanyExclusionReason, CompanyExclusionSource
from trader.download.infra.company_facts_index import CompanyInputReceipt
from trader.download.infra.company_share_reader import ReadCompanyShare
from trader.download.infra.company_shared_projection import ReadCompanyProjection
from trader.infra.serialization.canonical import CanonicalJsonBytes

_PUBLISHED = AT + timedelta(minutes=2)
_CODES = ("600001",)


def _project(root, *, confirmed=True):
    writer = SQLiteCompanyFactsIndexFixture(root / "published.sqlite3")
    writer.initialize()
    case = BuildCompanyDocument("case", "关于收到立案告知书的公告", "本公司收到证监会立案告知书〔2026〕调查1号。")
    buyback = BuildCompanyDocument("buyback", "关于回购股份的公告", "本公司已实际回购股份，占公司总股本的比例为0.3%，用于注销。")
    fact = replace(
        BuildCompanyFacts((case, buyback)), pending_document_count=2,
        review_reasons=(CompanyReviewReason("risk", "document_pending", None, AT, "待核"),),
    )
    record = "a" * 64
    link = CompanyPublishedEvidenceLink(
        fact.code, "cninfo", record, CompanyEvidenceLink("case", case.disclosure.title, case.disclosure.url, AT, True),
    )
    receipt = CompanyInputReceipt("cninfo", "case", fact.code, record, writer.extraction_hash, bytes(32), _PUBLISHED)
    writer.publish(
        (fact,), {"case": "cninfo", "buyback": "cninfo"}, None, _PUBLISHED,
        receipts=(receipt,) if confirmed else (), document_links=(link,) if confirmed else (),
    )
    key = "config:blacklist:600001:" + "b" * 64
    exclusion = CompanyExclusion(
        fact.code, CompanyExclusionReason.MANUAL_BLACKLIST, AT, CompanyExclusionSource.STRATEGY_CONFIG, key, bytes(32),
    )
    writer.record_exclusions((exclusion,))
    projection = ReadCompanyProjection(
        writer.path, event_policy=CompanyEventPolicyFixture(), sqlite_policy=SQLitePolicyFixture(),
        include_positives=True, cancel_requested=lambda: False,
    )
    return SQLiteCompanyEvidenceReaderFixture(writer.path), {item.name: item.contents for item in projection.files}, exclusion


def _read(files):
    return ReadCompanyShare(files, cutoff=_PUBLISHED, event_policy=CompanyEventPolicyFixture(), include_positives=True)


def _research(reader):
    research = PublishedCompanyResearchFixture(
        reader, wall_clock=lambda: _PUBLISHED, open_dates=lambda: PreparedFixture(_PUBLISHED).open_dates,
        monotonic=lambda: 0.0, financial_scoring_reader=reader,
    )
    research.initialize(_CODES, cancelled=lambda: False)
    rows = research.load(_CODES, _PUBLISHED, include_structured=True)
    assert rows
    return rows, research.document_links("600001", ("case",))


@pytest.mark.parametrize("confirmed", (True, False))
def test_share_matches_research_and_preserves_missing_receipts(tmp_path, confirmed):
    formal, files, exclusion = _project(tmp_path, confirmed=confirmed)
    reader = _read(files)
    assert reader.exclusions == (exclusion,)
    rows = []
    reader.visit(_CODES, rows.append)
    assert tuple(rows) == formal.read(_CODES)
    assert rows[0].positive_events and rows[0].risk_events and rows[0].pending_document_count == 2
    assert AssessCompanyFacts(rows[0]) == AssessCompanyFacts(formal.read(_CODES)[0])
    links = reader.read_document_links(_CODES)
    assert links == formal.read_document_links(_CODES)
    assert [row.confirmed_at for row in links.risk_receipts] == ([_PUBLISHED] if confirmed else [])
    assert _research(reader) == _research(formal)


def test_rejects_detached_receipt_missing_fields_and_noncanonical_rows(tmp_path):
    _, files, _ = _project(tmp_path)
    row = json.loads(files["coverage.jsonl"])
    for change in (
        {"links": []}, {"publication": None}, {"reviews": []}, {"published_at": _PUBLISHED + timedelta(minutes=1)},
        {"links": [row["links"][0] | {"url": "https://user:secret@example.test/path"}]},
    ):
        damaged = CanonicalJsonBytes(row | change, ascii_only=False) + b"\n"
        with pytest.raises(ValueError):
            _read(files | {"coverage.jsonl": damaged})
    for key in files:
        with pytest.raises(ValueError):
            _read({name: raw for name, raw in files.items() if name != key})
    with pytest.raises(ValueError):
        _read(files | {"financial.jsonl": files["financial.jsonl"].rstrip(b"\n")})
