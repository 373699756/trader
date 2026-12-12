"""Fresh SQLite, production use case and reader contracts without supplier writes."""

import hashlib
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from tests.helpers.download.company_resources import CompanyDocumentFilesFixture, CompanyResearchFixture
from trader.download.domain.company_evidence import CompanyDocumentExtraction, CompanyListing, Disclosure

NOW = datetime(2026, 10, 18, 9, 15, tzinfo=ZoneInfo("Asia/Shanghai"))


def DocumentExtraction(text: str) -> CompanyDocumentExtraction:
    complete = text if len(text.strip()) >= 80 else (text + "\n") * (80 // max(1, len(text)) + 2)
    return CompanyDocumentExtraction(complete, "text", hashlib.sha256(complete.encode()).digest(), "test-text")


def BuildCompanyEvidence(tmp_path: Path, *, text_root: Path | None = None) -> CompanyResearchFixture:
    index = CompanyResearchFixture(
        tmp_path / "company_evidence.sqlite3",
        facts_path=tmp_path / "company_facts.sqlite3",
        documents=CompanyDocumentFilesFixture(tmp_path / "text" if text_root is None else text_root),
        listings=(CompanyListing("600001", NOW.date() - timedelta(days=365)),),
    )
    index.initialize()
    return index


def DisclosureFixture(
    identity: str = "first", title: str = "普通公告", digest: str = "a", when: datetime = NOW
) -> Disclosure:
    return Disclosure("cninfo", identity, ("600001",), title, when, "", digest)
