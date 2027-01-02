"""Pinned synthetic Company release and captured Responses payloads. No API or runtime storage."""

import json
import threading
from dataclasses import replace
from datetime import timedelta
from unittest.mock import Mock

from tests.helpers.recommendation.gpt_selection import SCAN, SelectionBatch, SelectionFeatures
from tests.helpers.recommendation.publication.freeze_identity import BuildScoredFreeze
from tests.helpers.recommendation.publication.freeze_queries import BuildFreezeItem
from tests.helpers.shared.configuration import RuntimeSettingsFixture
from trader.download.domain.company_document_links import (
    CompanyDocumentLinkSnapshot,
    CompanyPublishedEvidenceLink,
    CompanyRiskReceipt,
)
from trader.download.domain.company_events import (
    CompanyDataState,
    CompanyEventStatus,
    CompanyEvidenceLink,
    CompanyRiskEvent,
    CompanyRiskType,
    CompanySeverityBasis,
    CompanySubject,
    ReductionPlan,
)
from trader.download.domain.company_evidence import CompanyRatio
from trader.download.domain.company_facts import CompanyFacts
from trader.download.domain.company_review_hints import CompanyReviewHint
from trader.http_api.response.research import SerializeResearchCurrent
from trader.infra.openai.contracts import OpenAIResult
from trader.infra.openai.responses import BuildResponsesPayload
from trader.recommendation.application.pipeline.freeze_publish import profile_ranking
from trader.recommendation.application.runtime.gpt_schedule import GptSlot, GptTask
from trader.recommendation.application.runtime.market_research import MarketResearch, ResearchJobs
from trader.recommendation.application.runtime.market_selection import GptMarketCapture, GptMarketSelection
from trader.recommendation.application.runtime.selection_context import ReadReviewHints, ReadSelectionContext
from trader.recommendation.domain.candidate.filters import HardFilterPolicy
from trader.recommendation.domain.evidence.hotspots import HotspotView
from trader.recommendation.domain.evidence.seat_review import ReviewFinding
from trader.recommendation.domain.publication.models import RecommendationAction, Strategy
from trader.recommendation.domain.selection.current import ResearchCurrent
from trader.recommendation.domain.selection.financials import SelectionFinancials
from trader.recommendation.domain.selection.originals import SelectionView
from trader.recommendation.infra.market_data.gpt_selection import OpenAISelectionSource
from trader.recommendation.infra.market_data.profile_ranking import RankingRequest
from trader.recommendation.infra.market_data.seat_review import BuildSeatReviewRunner
from trader.recommendation.infra.market_data.selection_risk import PublishedSelectionRisk
from trader.recommendation.infra.policy_settings import BuildGptDayPolicy

_ISSUER = "600000"
_AT = SCAN - timedelta(days=1)
_LOCK = SCAN.replace(minute=50)
_FINAL = SCAN.replace(minute=42)
_EMPTY = HotspotView("unavailable", None)
_POLICY = HardFilterPolicy(frozenset(), {"financial_fraud_history": 0.0})
_HINT = CompanyReviewHint(_ISSUER, "forecast", _AT.date(), SCAN, "业绩预告待核", "company:" + "1" * 64)
_REPORT = SelectionFinancials(
    _ISSUER, _AT.date(), _AT, "supplier", (), 0.8, 3.2, 10.0, -8.0, -7.0, 9.0, 4200000.0, 3900000.0,
)


def _reader():
    reader = Mock(published_at=_AT)
    event = CompanyRiskEvent(
        "sale", CompanyRiskType.MAJOR_SHAREHOLDER_REDUCTION, 4, CompanySubject.MAJOR_SHAREHOLDER,
        CompanySeverityBasis.HARD, None, _AT, _AT, _AT, CompanyEventStatus.ONGOING, None, None,
        "不得外发原文", ("doc",), ReductionPlan(planned_ratio_pct=2.3),
    )
    complete = CompanyDataState.COMPLETE
    facts = CompanyFacts(
        _ISSUER, None, CompanyDataState.UNAVAILABLE, CompanyRatio(_ISSUER, _AT.date(), 35), complete,
        (CompanyRatio(_ISSUER, SCAN.date() + timedelta(days=5), 3.4),), _AT,
        SCAN.date() + timedelta(days=180), complete, (event,), (), (), 0,
        _AT.date(), _AT.date(), complete, _AT, _AT, latest_financial=None,
    )
    reader.visit.side_effect = lambda codes, consume: consume(facts) if _ISSUER in codes else None
    reader.read_document_links.return_value = CompanyDocumentLinkSnapshot(
        "5" * 64, (CompanyPublishedEvidenceLink(
            _ISSUER, "cninfo", "4" * 64, CompanyEvidenceLink("doc", "不可外发", "https://example.com", _AT, True),
        ),), (CompanyRiskReceipt(_ISSUER, "sale", _AT),),
    )
    reader.read_review_hints.return_value = (_HINT,)
    reader.financials.return_value = (_REPORT,)
    return reader, PublishedSelectionRisk(reader, 180, 10, 1, lambda: (_AT.date(), SCAN.date()))


def test_reports_require_timely_same_issuer_verified_evidence_and_missing_is_not_safe():
    reader, risk = _reader()
    summary, = risk.summaries((_ISSUER,), SCAN)
    assert summary.flags == ("major_shareholder_reduction", "pledge", "unlock")
    assert summary.pledge_pct == 35 and summary.unlock_pct == 3.4 and summary.gaps == ("financial",)
    assert summary.events[0].reduction_pct == 2.3
    links = reader.read_document_links.return_value
    reader.read_document_links.return_value = replace(links, links=(replace(links.links[0], code="600001"),))
    denied, = risk.summaries((_ISSUER,), SCAN)
    assert not denied.events and "unverified_event" in denied.gaps
    later, = risk.summaries((_ISSUER,), SCAN + timedelta(days=1))
    assert later.unlock_pct is None and {"announcement", "unlock"} <= set(later.gaps)
    assert not risk.summaries((_ISSUER,), _AT - timedelta(seconds=1))
    reader.read_review_hints.return_value = (
        _HINT, replace(_HINT, source="company:" + "2" * 64, observed_at=_FINAL),
        replace(_HINT, category="pledge", source="company:fake"),
    )
    hints = ReadReviewHints(risk, (_ISSUER,), SCAN)
    assert tuple(row.source for row in hints[_ISSUER]) == (_HINT.source,)
    reader.visit.side_effect = OSError("offline")
    reader.read_review_hints.side_effect = ValueError("invalid")
    reduced = ReadSelectionContext(reader, risk, (_ISSUER,), SCAN)[_ISSUER]
    assert reduced.financials == _REPORT and reduced.risk is None and not ReadReviewHints(risk, (_ISSUER,), SCAN)


def test_independent_inputs_preflight_actual_batch_include_only_verified_risks():
    reader, risk = _reader()
    client = Mock()
    client.can_cover.return_value = True
    clock = SCAN
    selection = GptMarketSelection(
        GptMarketCapture(), OpenAISelectionSource(client), lambda: clock, lambda: 0.0,
        market_batch_size=100, top_k=6, financials=reader, risk=risk,
    )

    def respond(request, *, deadline, parse):
        data = json.loads(request.input_text)
        assert request.max_attempts == 1 and request.max_search_calls == 0 and deadline > 0
        assert _HINT.source not in request.input_text and "不可外发" not in request.input_text
        stock = data["stocks"][0]
        pick = {"code": stock["code"], "source": stock["quote_id"], "reason": "动量", "risk": "减持"}
        if "target" not in data:
            assert len(data["stocks"]) == 100 and client.can_cover.call_args.args[0] == (request,)
            assert data["company"] == {_ISSUER: [["major_shareholder_reduction", "pledge", "unlock"], ["financial"]]}
            return OpenAIResult(parse({"tomorrow": [pick], "d25": []}))
        evidence = dict(zip(data["company_fields"], data["company"][_ISSUER], strict=True))
        event = dict(zip(data["event_fields"], evidence["events"][0], strict=True))
        assert event["planned_reduction_pct"] == 2.3 and evidence["pledge_pct"] == 35
        return OpenAIResult(parse({"target": "tomorrow", "selected": [dict(pick, rank=1)]}))

    client.respond.side_effect = respond
    selection.capture.capture(SelectionBatch(SelectionFeatures(100)), clock, _POLICY)
    scan = selection.scan(GptSlot(GptTask.MARKET_SCAN, SCAN, _FINAL), _EMPTY)
    assert scan.complete
    clock = _FINAL
    selection.capture.capture(SelectionBatch(SelectionFeatures(100, clock), clock), clock, _POLICY)
    result = selection.finalize(GptSlot(GptTask.FINAL_TOMORROW, _FINAL, _LOCK), scan, _EMPTY)
    assert not result.reply.error and len(result.stocks) == 1 and client.respond.call_count == 2
    reader.read_review_hints.assert_not_called()


def test_review_only_hint_cannot_enter_ranking_even_when_citing_a_different_source(monkeypatch):
    reader, risk = _reader()
    client = Mock()
    rows = tuple(replace(
        BuildFreezeItem(f"60000{i}", RecommendationAction.EXECUTABLE, rank=i + 1, final_score=90 - i),
        risk_codes=("risk_a",), tomorrow_probability=0.9 - i / 100,
    ) for i in range(10))
    at = SCAN.replace(minute=35)
    board = replace(
        BuildScoredFreeze(), trade_date=at.date(), observed_at=at,
        items=tuple(replace(item, tomorrow_probability=None) for item in rows[:3]),
        input_versions=(("score_model", "fixture"),),
    )
    current = lambda: (("v2", board),)
    settings = RuntimeSettingsFixture().gpt_schedule

    def respond(request, *, deadline, parse):
        data = json.loads(request.input_text)["issuers"]
        assert data[0]["unverified"][0]["source"] == _HINT.source
        assert data[0]["company"]["report"]["eps"] == 0.8 and not data[1]["unverified"]
        assert deadline > 0 and request.max_attempts == 1 and _HINT.source in request.schema_json
        return OpenAIResult(parse({"findings": [
            {"code": _ISSUER, "source": _HINT.source, "summary": "单源待核"},
            {"code": "600001", "source": "risk_a", "summary": "同批混入线索"},
            {"code": "600002", "source": _HINT.source, "summary": "跨股禁止"},
        ]}))

    client.respond.side_effect = respond
    reviews = BuildSeatReviewRunner(client, current, settings, lambda: at, lambda: 0.0, risk=risk, financials=reader)
    news = Mock(schedule=BuildGptDayPolicy(settings), enabled=True)
    news.now.return_value = at
    news.read.return_value = _EMPTY
    notice = Mock()
    jobs = ResearchJobs(news, Mock(), reviews, current, Mock(), threading.Event(), company_notice=notice)
    jobs.review()
    jobs.review()
    results = reviews.read(at.date())
    notice.assert_called_once_with((_ISSUER, "600001"), at)
    assert results[0].single_source and results[1].review_only and results[2].status == "unavailable"
    payload = SerializeResearchCurrent(ResearchCurrent(SelectionView(at.date()), reviews=results))
    assert payload["reviews"][0]["company_source"] == _HINT.source and payload["reviews"][0]["single_source"]
    assert len(payload["reviews"]) == 2 and client.respond.call_count == 1
    published = replace(board, observed_at=_LOCK)
    monkeypatch.setattr(profile_ranking, "ProfileShortlist", lambda *_args: rows)
    order = profile_ranking.ProfileRankings(Mock(), Mock())
    order.project("v2", published, Mock(), Mock())
    market = GptMarketSelection(
        GptMarketCapture(), Mock(), lambda: _LOCK, lambda: 0.0, market_batch_size=100, top_k=6,
        risk=risk, financials=reader,
    )
    market.capture.capture(SelectionBatch(SelectionFeatures(10, _LOCK), _LOCK), _LOCK, _POLICY)
    observed = market.project(_LOCK, _EMPTY)
    groups = order._groups(
        Strategy.TOMORROW, (("v2", published),), {item.code: item for item in observed.eligible}, results, _LOCK, market,
    )
    slot = GptSlot(GptTask.RERANK_TOMORROW, _LOCK, _LOCK + timedelta(minutes=1))
    request = RankingRequest(slot, Strategy.TOMORROW, groups)
    payload = BuildResponsesPayload(request, correction=False, verified_search_input_limit=None)
    data = json.loads(payload.body["input"])
    assert len(data["groups"]["v2"]) == 10 and all(not row["earlier_hint"] for row in data["groups"]["v2"])
    assert data["company"][_ISSUER]["unlock_pct"] == 3.4
    assert data["company"][_ISSUER]["source"] in data["groups"]["v2"][0]["sources"]
    assert _HINT.source not in request.input_text and "同批混入" not in request.input_text
    assert reader.read_review_hints.call_count == 1


def test_reranking_notifies_once_in_background_and_reading_never_posts_another_notice():
    news = Mock(schedule=BuildGptDayPolicy(RuntimeSettingsFixture().gpt_schedule), enabled=True)
    news.now.return_value = _LOCK
    news.read.return_value = _EMPTY
    rankings, notice, originals, reviews = Mock(), Mock(), Mock(), Mock()
    originals.read.return_value = SelectionView(_LOCK.date())
    originals.selection.capture.read.return_value = None
    rankings.hints.return_value = ()
    issue = ReviewFinding(_ISSUER, "risk_a", "需确认")
    findings = (issue, ReviewFinding("600001", "", ""))
    rankings.rank.return_value = (Mock(decision=Mock(findings=findings)), Mock(decision=Mock(findings=findings)))
    notice.side_effect = OSError("queue unavailable")
    jobs = ResearchJobs(
        news, originals, reviews, tuple, Mock(), threading.Event(), rankings=rankings, company_notice=notice,
    )
    jobs.rerank(GptTask.RERANK_TOMORROW)
    rankings.publish.assert_called_once()
    jobs.events.publish_research.assert_called_once()
    jobs.read_current()
    jobs.read_current()
    notice.assert_called_once_with((_ISSUER,), _LOCK)


def test_company_worker_repolls_during_one_trading_minute_without_repeating_review(monkeypatch):
    settings = RuntimeSettingsFixture().gpt_schedule
    sessions = replace(settings.sessions, morning_open=580, morning_close=685, afternoon_open=790, afternoon_close=898)
    news = Mock(context=None, enabled=True, schedule=BuildGptDayPolicy(replace(settings, sessions=sessions)))
    news.now.return_value = SCAN
    news.is_primary.return_value = news.is_trading_day.return_value = True
    reviewed, retried = Mock(), threading.Event()
    monkeypatch.setattr(ResearchJobs, "review", lambda self: reviewed())
    workers = []

    def refresh():
        workers.append(threading.current_thread().name)
        if len(workers) == 1:
            raise OSError("temporary failure")
        retried.set()

    jobs = ResearchJobs(news, Mock(), Mock(), tuple, Mock(), threading.Event(), company_refresh=refresh)
    for minute in (579, 685, 789, 898):
        assert not jobs.refresh_due(SCAN.replace(hour=minute // 60, minute=minute % 60))
    for minute in (580, 684, 790, 897):
        assert jobs.refresh_due(SCAN.replace(hour=minute // 60, minute=minute % 60))
    resource = MarketResearch(jobs)
    assert resource.start()
    try:
        assert retried.wait(4)
    finally:
        assert resource.stop(wait=True).completed
    assert workers[:2] == ["research-company-refresh"] * 2
    reviewed.assert_called_once()
    assert not jobs.refresh_due(SCAN)
