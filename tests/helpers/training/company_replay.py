"""Isolated company, issuer and industry publications for one development signal."""

from __future__ import annotations

import hashlib
import json
import time
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
from zoneinfo import ZoneInfo

from tests.helpers.download.company.company_startup import _AT, _snapshot
from tests.helpers.shared.configuration import RuntimeSettingsFixture, SQLitePolicyFixture
from tests.helpers.shared.reference_fixtures import PreparedFixture
from trader.download.domain.company_facts import CompileCompanyFacts
from trader.download.domain.security_master import ListedSecurity
from trader.download.infra.cninfo_industry import CninfoIndustryClient
from trader.download.infra.company_facts_index import SQLiteCompanyFactsIndex
from trader.download.infra.company_facts_reader import SQLiteCompanyEvidenceReader
from trader.download.infra.current_industry_publication import CurrentIndustryPublication
from trader.download.infra.reference_index import SQLiteReferenceIndex
from trader.infra.http_contracts import HttpRequest, HttpResponse
from trader.infra.http_transport import RequestsHttpTransport
from trader.recommendation.domain.market.epochs import CompanyAdoption
from trader.recommendation.domain.market.models import ModelIndustryReference
from trader.recommendation.infra.market_data.published_company_research import PublishedCompanyResearch
from trader.recommendation.infra.settings.models import StrategySettings


@dataclass(frozen=True)
class ReplayCalendar:
    previous_at: datetime
    close: datetime
    future: tuple[date, ...]

    @property
    def dates(self) -> tuple[date, ...]:
        history = tuple(self.previous_at.date() - timedelta(days=i) for i in reversed(range(61)))
        return (*history, self.close.date(), *self.future)


REPLAY_CALENDAR = ReplayCalendar(
    _AT, datetime(2026, 10, 8, 15, tzinfo=ZoneInfo("Asia/Shanghai")),
    (date(2026, 10, 9), date(2026, 10, 12), date(2026, 10, 13), date(2026, 10, 14), date(2026, 10, 15)),
)
REPLAY_CLOSE = REPLAY_CALENDAR.close
REPLAY_DATES = REPLAY_CALENDAR.dates
REPLAY_CODES = ("300001", "300002", "600001", "600002", "600003", "600004", "600005")
_STANDARD = "中国上市公司协会上市公司行业分类标准"
REPLAY_LISTED = date(2020, 1, 1)


def WriteReplayJson(path: Path, payload: object) -> str:
    content = (json.dumps(payload) + "\n").encode()
    path.write_bytes(content)
    return hashlib.sha256(content).hexdigest()


def _industry_response(request: HttpRequest) -> HttpResponse:
    url = urlsplit(request.url)
    if url.path.endswith("p_public0002"):
        rows = [
            {
                "SORTCODE": code, "PARENTCODE": parent, "SORTNAME": name, "F001V": None, "F002D": None,
                "F003V": "008001", "F004V": _STANDARD,
            }
            for code, parent, name in (
                ("0", "008", "中上协行业分类"), ("J", "0", "金融业"), ("J66", "J", "货币金融服务"), ("J661", "J66", "中央银行服务"),
            )
        ]
    else:
        rows = [{
            "SECCODE": parse_qs(url.query)["scode"][0], "SECNAME": "测试股份", "ORGNAME": "测试股份有限公司",
            "VARYDATE": "2024-09-30", "F001V": "008001", "F002V": _STANDARD, "F003V": "J661", "F004V": "金融业",
            "F005V": None, "F006V": "货币金融服务", "F007V": "中央银行服务", "F008C": "1",
        }]
    return HttpResponse(200, json.dumps({"resultcode": 200, "count": len(rows), "records": rows}).encode())


def CompanyReplayReferences(
    directory: Path, calendar: ReplayCalendar = REPLAY_CALENDAR,
) -> tuple[str, ModelIndustryReference]:
    at = calendar.close - timedelta(hours=6)
    universe = tuple(
        ListedSecurity(code, "测试股份", "main" if code.startswith("6") else "chinext", REPLAY_LISTED, None, "issuer")
        for code in REPLAY_CODES
    )
    with RequestsHttpTransport(execute_request=_industry_response) as transport:
        industry = CurrentIndustryPublication(
            directory / "industry.sqlite3",
            CninfoIndustryClient(transport, request_headers=lambda: (("Accept-Enckey", "fixture"),)),
            sqlite_policy=SQLitePolicyFixture(),
            clock=lambda: at,
            source_batch_rows=16,
        ).fetch(at, universe, (date(2024, 1, 1), calendar.close.date()))[0]
    reference = PreparedFixture(at, universe, open_dates=calendar.dates, industry_version=industry.data_version)
    index = SQLiteReferenceIndex(directory / "reference.sqlite3", sqlite_policy=SQLitePolicyFixture())
    index.publish(reference, reference.st_evidence, completion_clock=lambda: at)
    return reference.identity, ModelIndustryReference(
        "capco:J66货币金融服务", _STANDARD, date(2024, 9, 30), industry.source, industry.data_version,
    )


def CompanyReplayPublications(
    directory: Path, settings: StrategySettings, *, current_published_at: datetime | None = None,
    calendar: ReplayCalendar = REPLAY_CALENDAR,
) -> tuple[PublishedCompanyResearch, CompanyAdoption, str]:
    events = settings.company_scoring.events
    at = calendar.previous_at
    shift = at.date() - _AT.date()
    snapshot = replace(
        _snapshot(), published_at=at, source_checked_at=at, unlock_checked_at=at,
        window_start=at.date() - timedelta(days=365), window_end=at.date(),
        unlock_coverage_end=at.date() + timedelta(days=180),
    )

    def publish(path: Path, pledge: float, published_at: datetime) -> str:
        index = SQLiteCompanyFactsIndex(path, event_policy=events, sqlite_policy=SQLitePolicyFixture())
        index.initialize()
        assert snapshot.pledge is not None
        facts = tuple(
            CompileCompanyFacts(replace(
                snapshot,
                code=code,
                announcements=(),
                financials=tuple(replace(item, code=code) for item in snapshot.financials),
                pledge=replace(snapshot.pledge, day=at.date(), code=code, ratio_pct=pledge if code == "600001" else 0.0),
                unlocks=tuple(replace(item, day=item.day + shift, code=code) for item in snapshot.unlocks),
            ), events)
            for code in REPLAY_CODES
        )
        identity = index.publish(facts, {}, None, published_at).identity
        assert isinstance(identity.content_hash, bytes) and len(identity.content_hash) == 32
        return identity.content_hash.hex()

    current = directory / "current" / "company_published.sqlite3"
    original = publish(current, 0.0, current_published_at or at)
    candidate = publish(directory / "candidate" / current.name, 90.0, at)
    reader = SQLiteCompanyEvidenceReader(current, event_policy=events, sqlite_policy=SQLitePolicyFixture())
    research = PublishedCompanyResearch(
        reader,
        wall_clock=lambda: calendar.close - timedelta(hours=2),
        open_dates=lambda: calendar.dates,
        monotonic=time.monotonic,
        company_policy=settings.company_scoring,
        preload_settings=RuntimeSettingsFixture().pipeline.company_preload,
        financial_max_age_days=settings.long_research.financial_max_age_days,
        financial_scoring_reader=reader,
    )
    research.initialize(REPLAY_CODES, cancelled=lambda: False)
    adoption = research.replay_adoption()
    assert adoption is not None and adoption.publication == original
    return research, adoption, candidate
