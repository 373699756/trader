"""Offline end-to-end checks of slot recovery, authorized searches and evidence binding."""

from __future__ import annotations

import json
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timedelta
from unittest.mock import MagicMock

import pytest

from tests.helpers.recommendation.config_documents import RuntimeDocument, WriteRuntimeConfig
from tests.helpers.recommendation.market_data import BuildMarketQuote
from trader.bootstrap import BuildNewsRunner
from trader.infra.http_contracts import HttpResponse, HttpTimeout
from trader.infra.openai.budget import OpenAIBudget
from trader.infra.openai.contracts import OpenAIGrant, OpenAIModel
from trader.infra.settings import LoadRuntimeSettings
from trader.infra.settings.models import GptSettings
from trader.recommendation.application.runtime.gpt_schedule import GptSlot, GptTask
from trader.recommendation.application.runtime.schedule import SHANGHAI
from trader.recommendation.domain.evidence.hotspots import NewsContext, NewsEvidence, VerifyHotspots
from trader.recommendation.domain.market.eligibility import HistoricalStEligibilitySnapshot
from trader.recommendation.infra.market_data.hotspot_news import ParseHotspotBriefing
from trader.recommendation.infra.persistence.hotspot_journal import SQLiteHotspotJournal

NOW = datetime(2027, 1, 4, 9, 35, tzinfo=SHANGHAI)
URLS = tuple(f"https://www.sse.com.cn/fixture/{i}" for i in range(4))
CODES = ("600001", "600002", "600003")


def _context(now):
    evidence = tuple(
        NewsEvidence(f"event-{i}", f"主题{i}", url, NOW - timedelta(minutes=5), NOW, (code,), True, major=True)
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
        "model": "gpt-6.1-terra", "status": "completed",
        "usage": {"input_tokens": 3000, "output_tokens": 500,
                  "input_tokens_details": {"cached_tokens": 0, "cache_write_tokens": 0}},
        "output": [
            {"type": "web_search_call", "status": "completed", "action": {
                "sources": [{"url": url} for url in URLS],
            }},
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
            request_limit=20, requests_per_minute=10, models=(OpenAIModel.TERRA,),
            search_domains=("sse.com.cn",), verified_search_input_limit=80_000, verified_search_call_limit=1,
            price_verified=True, credit_only_verified=True,
        )
        self.budget = OpenAIBudget(tmp_path / "budget.sqlite3", lambda: self.time)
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
    assert body["model"] == "gpt-6.1-terra" and body["max_tool_calls"] == 1
    assert json.loads(body["input"]) == {"as_of": NOW.isoformat(), "event_topic": ""}
    scenario.time = NOW.replace(hour=14, minute=36)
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
            scenario.time = NOW.replace(hour=13, minute=15)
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


def test_failed_major_event_counts_against_cap_and_never_retries(tmp_path):
    scenario = _Scenario(tmp_path, HttpResponse(503, b"unavailable"))
    runner = scenario.runner()
    runner = replace(runner, schedule=replace(runner.schedule, event_search_limit=1))
    assert runner.tick(event_id="unverified").status == "unavailable"
    scenario.transport.post.assert_not_called()
    assert runner.tick(event_id="event-0").reason == "server_error"
    assert runner.tick(event_id="event-0").status == "unavailable"
    assert runner.tick(event_id="event-1").status == "unavailable"
    assert scenario.transport.post.call_count == 1


def test_pending_major_event_admission_is_atomic_across_connections(tmp_path):
    path = tmp_path / "news.sqlite3"

    def claim(index):
        slot = GptSlot(GptTask.EVENT, NOW, NOW + timedelta(minutes=1), str(index) * 64)
        return SQLiteHotspotJournal(path).claim(slot, event_limit=2)

    with ThreadPoolExecutor(max_workers=5) as workers:
        assert sum(workers.map(claim, range(5))) == 2
    assert len(SQLiteHotspotJournal(path).read(NOW.date()).attempted) == 2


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


def test_late_response_is_not_published_or_repeated_on_restart(tmp_path):
    scenario = _Scenario(tmp_path)

    def late(*_args, **_kwargs):
        scenario.time = NOW.replace(hour=11, minute=30)
        return _response()

    scenario.transport.post.side_effect = late
    assert scenario.runner().tick().reason == "late_response"
    assert scenario.runner().tick().snapshot is None
    assert scenario.transport.post.call_count == 1
