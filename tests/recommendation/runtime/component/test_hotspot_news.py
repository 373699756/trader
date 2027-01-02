"""Offline end-to-end checks of slot recovery, public originals and evidence binding."""

from __future__ import annotations

import json
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timedelta
from unittest.mock import MagicMock

import pytest

from tests.helpers.recommendation.config_documents import RuntimeDocument, WriteRuntimeConfig
from tests.helpers.recommendation.gpt_selection import SelectionBatch, SelectionFeatures
from tests.helpers.recommendation.market_data import BuildMarketQuote
from trader.bootstrap import BuildNewsRunner
from trader.infra.http_contracts import HttpResponse, HttpTimeout
from trader.infra.openai.budget import OpenAIBudget
from trader.infra.openai.contracts import OpenAIGrant, OpenAIModel
from trader.infra.settings import LoadRuntimeSettings
from trader.infra.settings.models import GptSettings
from trader.recommendation.application.runtime.gpt_schedule import GptSlot, GptTask
from trader.recommendation.application.runtime.market_selection import GptMarketCapture
from trader.recommendation.application.runtime.schedule import SHANGHAI
from trader.recommendation.domain.candidate.filters import HardFilterPolicy
from trader.recommendation.domain.evidence.hotspots import NewsContext, NewsEvidence, VerifyHotspots
from trader.recommendation.domain.market.eligibility import HistoricalStEligibilitySnapshot
from trader.recommendation.infra.market_data.hotspot_news import LiveNewsContext, ParseHotspotBriefing
from trader.recommendation.infra.persistence.hotspot_journal import SQLiteHotspotJournal

NOW = datetime(2027, 1, 4, 10, 0, tzinfo=SHANGHAI)
URLS = tuple(f"https://www.sse.com.cn/fixture/{i}" for i in range(4))
CODES = ("600001", "600002", "600003")


def _context(now):
    evidence = tuple(
        NewsEvidence(f"event-{i}", f"主题{i}", url, NOW - timedelta(minutes=5), NOW, (code,), True)
        for i, (code, url) in enumerate(zip(CODES, URLS[:3], strict=True))
    )
    quotes = tuple(replace(
        BuildMarketQuote(code), source_time=now, received_time=now, name=f"简称{i}",
    ) for i, code in enumerate(CODES))
    st = HistoricalStEligibilitySnapshot.ready("a" * 64, CODES, unknown_codes=(CODES[0],))
    return NewsContext(evidence, quotes, st, frozenset(), 30)


def _document():
    return {
        "themes": [
            {"name": f"供应商摘要{i}", "source_url": URLS[i],
             "stocks": [{"code": code, "name": f"简称{i}", "source_url": URLS[i]}]}
            for i, code in enumerate(CODES)
        ],
        "judgment": "行业分化。", "risk": "注意尾盘波动。",
    }


def _response():
    data = {
        "model": "gpt-6.1-sol", "status": "completed",
        "usage": {"input_tokens": 3000, "output_tokens": 500,
                  "input_tokens_details": {"cached_tokens": 0, "cache_write_tokens": 0}},
        "output": [
            {"type": "message", "role": "assistant", "status": "completed",
             "content": [{"type": "output_text", "text": json.dumps(_document())}]},
        ],
    }
    return HttpResponse(200, json.dumps(data).encode())


class _Scenario:
    def __init__(self, tmp_path, *responses):
        raw = RuntimeDocument()
        raw["gpt"]["enabled"] = True
        raw["data_dir"] = str(tmp_path)
        self.settings = LoadRuntimeSettings(WriteRuntimeConfig(tmp_path, raw), offline=True)
        self.time = NOW
        self.transport = MagicMock()
        self.transport.__enter__.return_value = self.transport
        self.transport.post.side_effect = responses
        self.grant = OpenAIGrant(
            organization="fixture", project="fixture", starts_at=NOW - timedelta(hours=1),
            expires_at=NOW + timedelta(days=7), allowance_nusd=5_000_000_000, protected_nusd=100_000_000,
            request_limit=20, requests_per_minute=10, models=(OpenAIModel.SOL,),
            price_verified=True, credit_only_verified=True,
        )
        self.budget = OpenAIBudget(tmp_path / "metadata/openai.json", lambda: self.time)
        self.budget.initialize(self.grant)

    def runner(self, *, primary=True):
        runner = BuildNewsRunner(
            self.settings, lambda: _context(self.time), lambda day: day.weekday() < 5, lambda: False,
            now=lambda: self.time,
        )
        client = replace(
            runner.source.client, settings=GptSettings(True, 20, "", "fixture-only"), budget=self.budget,
            authorize=lambda: self.grant, open_http=lambda: self.transport, sleep=lambda _: None,
        )
        source = replace(runner.source, client=client, allowed_domains=("sse.com.cn",))
        return replace(runner, source=source, is_primary=lambda: primary)


def _stocks(snapshot):
    return tuple(stock.code for theme in snapshot.themes for stock in theme.stocks)


def test_cninfo_directory_only_accepts_same_day_matching_attachments_and_filtered_market(tmp_path):
    row = {
        "announcementTime": int(NOW.timestamp() * 1000), "announcementId": "1225756220",
        "secCode": "600000", "announcementTitle": "正式公告", "adjunctUrl": "finalpage/2027-01-04/1225756220.PDF",
    }
    sample = [
        row, {**row, "announcementTime": row["announcementTime"] + 1000},
        {**row, "adjunctUrl": "https://other.invalid/file.pdf"},
        {**row, "announcementId": "1225756221"}, {**row, "announcementTime": 1},
    ]
    scenario = _Scenario(
        tmp_path, HttpResponse(200, json.dumps({"announcements": sample}).encode()), HttpTimeout("fixture"),
    )
    runner = scenario.runner()
    capture = GptMarketCapture()
    capture.capture(
        SelectionBatch(SelectionFeatures(4, NOW), NOW), NOW,
        HardFilterPolicy(frozenset({"600001"}), {"financial_fraud_history": 0.0}),
    )
    authorization = MagicMock()
    authorization.active.return_value = True
    source = LiveNewsContext(capture, replace(runner.source.client, local_access=authorization))
    context = source()
    assert len(context.evidence) == 1 and context.evidence[0].subject_codes == ("600000",)
    assert context.historical_st.unknown_codes == ("600000",)
    assert {q.code for q in context.eligible_quotes} == {"600000", "600002", "600003"}
    assert scenario.transport.post.call_count == 2
    for call in scenario.transport.post.call_args_list:
        assert call.args == ("https://www.cninfo.com.cn/new/hisAnnouncement/query",)
        assert "Authorization" not in call.kwargs["headers"]
        assert call.kwargs["data"]["seDate"] == "2027-01-04~2027-01-04"


def test_untrusted_or_empty_evidence_does_not_spend_a_model_request(tmp_path):
    scenario = _Scenario(tmp_path)
    runner = scenario.runner()
    context = _context(NOW)
    untrusted = replace(context.evidence[0], source_url="https://sse.com.cn.evil.invalid/notice")
    view = replace(runner, context=lambda: replace(context, evidence=(untrusted,))).tick()
    assert view.reason == "unverified_evidence"
    scenario.transport.post.assert_not_called()


def test_one_news_request_across_profiles_preserves_day_and_detects_stale_data(tmp_path):
    scenario = _Scenario(tmp_path, _response(), HttpTimeout("fixture"))
    runner = scenario.runner()
    assert runner.read().status == "unavailable" and not runner.journal.path.exists()
    view = runner.tick()
    assert view.status == "current" and view.snapshot.updated_at == NOW
    assert [item.name for item in view.snapshot.themes] == ["主题0", "主题1", "主题2"]
    assert _stocks(view.snapshot) == CODES[:2]
    assert view.snapshot.judgment == "行业分化。" and view.snapshot.risk == "注意尾盘波动。"
    assert view.snapshot.themes[1].stocks[0].source_url == URLS[1]
    for _ in range(4):
        assert scenario.runner().tick() == view
    assert scenario.transport.post.call_count == 1
    body = scenario.transport.post.call_args.kwargs["json"]
    assert body["model"] == "gpt-6.1-sol" and "tools" not in body
    payload = json.loads(body["input"])
    assert payload["as_of"] == NOW.isoformat()
    assert [item["source_url"] for item in payload["disclosures"]] == list(URLS[:3])
    scenario.time = NOW.replace(hour=14)
    stale = scenario.runner().tick()
    assert stale.status == "stale" and stale.snapshot == view.snapshot and stale.reason == "timeout"
    assert scenario.runner().tick() == stale
    assert scenario.transport.post.call_count == 2
    scenario.time += timedelta(days=1)
    tomorrow = runner.read()
    assert tomorrow.status == "unavailable" and tomorrow.snapshot is None
    assert scenario.runner().restore() == tomorrow


def test_read_does_not_open_journal_and_failed_restore_keeps_today_only(tmp_path):
    scenario = _Scenario(tmp_path, _response())
    runner = scenario.runner()
    view = runner.tick()
    restarted = scenario.runner()
    assert restarted.read().snapshot is None and restarted.restore() == view
    runner.journal.path.write_bytes(b"malformed journal")
    assert runner.read() == view
    failed = runner.restore()
    assert failed.status == "stale" and failed.snapshot == view.snapshot and failed.reason == "journal_unavailable"
    scenario.time += timedelta(days=1)
    assert runner.read().snapshot is None and runner.restore().snapshot is None
    assert scenario.transport.post.call_count == 1


def test_restore_cannot_publish_an_older_commit_after_a_newer_one(tmp_path):
    scenario = _Scenario(tmp_path, _response(), _response())
    runner = scenario.runner()
    first = runner.tick()
    old_loaded, release_old, second_started, fresh_loaded = (threading.Event() for _ in range(4))
    journal = runner.journal

    def paused_read(day):
        current = journal.read(day)
        if current.view == first:
            old_loaded.set()
            assert release_old.wait(10)
        else:
            fresh_loaded.set()
        return current

    gate = MagicMock()
    gate.read.side_effect = paused_read
    reader = replace(runner, journal=gate)

    def restore_new():
        second_started.set()
        return reader.restore()

    with ThreadPoolExecutor(max_workers=3) as workers:
        old = workers.submit(reader.restore)
        try:
            assert old_loaded.wait(3)
            scenario.time = NOW.replace(hour=14)
            second = scenario.runner().tick()
            assert second.snapshot.updated_at > first.snapshot.updated_at
            fresh = workers.submit(restore_new)
            assert second_started.wait(3)
            assert workers.submit(reader.read).result(timeout=1) == first
            assert not fresh_loaded.wait(0.1)
        finally:
            release_old.set()
        old.result(timeout=3)
        assert fresh.result(timeout=3) == second
        assert reader.read() == second


def test_bogus_names_codes_reposts_and_source_mismatch_never_create_a_representative():
    context = _context(NOW)
    raw = _document()
    raw["themes"][0]["stocks"][0]["name"] = "简称1"
    raw["themes"][1]["stocks"][0]["code"] = "六位代码"
    raw["themes"][2]["stocks"][0]["source_url"] = URLS[1]
    draft = ParseHotspotBriefing(raw)
    verified = VerifyHotspots(draft, context, retrieved_urls=URLS, now=NOW, stock_limit=2)
    assert not _stocks(verified) and len(verified.themes) == 3
    assert VerifyHotspots(draft, context, retrieved_urls=(), now=NOW, stock_limit=2) is None
    repost = replace(context.evidence[0], is_original=False)
    alternate = replace(context.evidence[1], event_id="event-2")
    context = replace(context, evidence=(repost, alternate, context.evidence[2]))
    snapshot = VerifyHotspots(ParseHotspotBriefing(_document()), context, retrieved_urls=URLS, now=NOW, stock_limit=2)
    assert len(snapshot.themes) == 1 and _stocks(snapshot) == (CODES[1],)


@pytest.mark.parametrize("change", [
    {"is_st": True}, {"is_suspended": True}, {"has_major_regulatory_risk": True}, {"price": 0},
    {"source_time": NOW + timedelta(seconds=1)}, {"source_time": NOW - timedelta(seconds=31)},
    {"received_time": NOW + timedelta(seconds=1)},
])
def test_one_representative_after_independent_quote_or_risk_checks(change):
    context = _context(NOW)
    context = replace(context, eligible_quotes=(context.eligible_quotes[0], replace(context.eligible_quotes[1], **change)))
    snapshot = VerifyHotspots(ParseHotspotBriefing(_document()), context, retrieved_urls=URLS, now=NOW, stock_limit=2)
    assert _stocks(snapshot) == (CODES[0],)


def test_ambiguous_quotes_historical_st_and_hard_exclusions_do_not_enter_hotspots():
    context = _context(NOW)
    context = replace(
        context, eligible_quotes=(*context.eligible_quotes, context.eligible_quotes[0]),
        historical_st=HistoricalStEligibilitySnapshot.ready("a" * 64, (CODES[0], CODES[2])),
        hard_exclusions=frozenset((CODES[2],)),
    )
    snapshot = VerifyHotspots(ParseHotspotBriefing(_document()), context, retrieved_urls=URLS, now=NOW, stock_limit=2)
    assert not _stocks(snapshot)


def test_no_retry_or_late_dispatch_after_failure_and_restart(tmp_path):
    scenario = _Scenario(tmp_path, HttpResponse(503, b"unavailable"))
    runner = scenario.runner()
    assert runner.tick().reason == "server_error"
    assert scenario.runner().tick().reason == "server_error"
    for hour, minute in ((10, 1), (11, 0), (13, 15), (14, 1), (14, 20), (14, 40)):
        scenario.time = NOW.replace(hour=hour, minute=minute)
        restarted = scenario.runner()
        assert restarted.restore().reason == "server_error"
        assert restarted.tick().reason == "server_error"
    assert scenario.transport.post.call_count == 1


def test_pending_news_admission_is_atomic_across_connections(tmp_path):
    path = tmp_path / "news.sqlite3"
    slot = GptSlot(GptTask.NEWS, NOW, NOW + timedelta(minutes=2))

    def claim(_index):
        return SQLiteHotspotJournal(path).claim(slot)

    with ThreadPoolExecutor(max_workers=5) as workers:
        assert sum(workers.map(claim, range(5))) == 1
    assert SQLiteHotspotJournal(path).read(NOW.date()).attempted == {slot.task_id}


def test_slow_journal_cannot_start_a_request_after_the_scheduled_minute(tmp_path):
    scenario = _Scenario(tmp_path)
    runner = scenario.runner()
    journal = MagicMock(wraps=runner.journal)

    def delayed_claim(slot):
        scenario.time = NOW + timedelta(minutes=1)
        return runner.journal.claim(slot)

    journal.claim.side_effect = delayed_claim
    assert replace(runner, journal=journal).tick().reason == "window_closed"
    scenario.transport.post.assert_not_called()


def test_budget_wait_cannot_extend_the_dispatch_minute(tmp_path, monkeypatch):
    scenario = _Scenario(tmp_path)
    scenario.time = NOW.replace(second=59)
    reserve = OpenAIBudget.reserve

    def delayed_reserve(*args, **kwargs):
        reservation = reserve(*args, **kwargs)
        scenario.time = NOW + timedelta(minutes=1)
        return reservation

    monkeypatch.setattr(OpenAIBudget, "reserve", delayed_reserve)
    assert scenario.runner().tick().reason == "outside_window"
    scenario.transport.post.assert_not_called()


def test_disabled_preview_cutoff_and_broken_news_file_do_not_contact_provider(tmp_path):
    scenario = _Scenario(tmp_path)
    runner = scenario.runner()
    assert scenario.runner(primary=False).tick().snapshot is None
    assert replace(runner, enabled=False).tick().snapshot is None
    scenario.time = NOW.replace(hour=14, minute=57)
    assert runner.tick().status == "unavailable" and not runner.journal.path.exists()
    scenario.time = NOW
    runner.journal.path.write_bytes(b"fixture invalid")
    assert runner.tick().reason == "journal_unavailable"
    scenario.transport.post.assert_not_called()


@pytest.mark.parametrize(("delay", "accepted"), [(1, True), (2, False)])
def test_in_flight_response_deadline_and_recovery(tmp_path, delay, accepted):
    scenario = _Scenario(tmp_path)
    scenario.time = NOW.replace(second=59)

    def late(*_args, **_kwargs):
        scenario.time = NOW + timedelta(minutes=delay)
        return _response()

    scenario.transport.post.side_effect = late
    view = scenario.runner().tick()
    assert (view.snapshot is not None) == accepted
    assert view.reason == ("" if accepted else "late_response")
    restarted = scenario.runner()
    assert restarted.restore() == restarted.tick() == view
    assert scenario.transport.post.call_count == 1
