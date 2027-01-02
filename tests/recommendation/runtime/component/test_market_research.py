"""Full intraday wiring under a test grant, synthetic quotes and a controlled HTTP transport."""

from __future__ import annotations

import json
import threading
import time
from dataclasses import replace
from datetime import timedelta
from unittest.mock import MagicMock

import pytest

from tests.helpers.recommendation.gpt_selection import SCAN, SelectionBatch, SelectionFeatures
from tests.helpers.shared.cold_start import BuildColdStartConfig
from tests.helpers.shared.web_contract import BuildWebFreeze
from trader import bootstrap
from trader.infra.http_contracts import HttpResponse
from trader.infra.openai.access import ApproveLocalAccess, LocalAccess
from trader.infra.openai.budget import OpenAIBudget
from trader.infra.openai.contracts import OpenAIGrant, OpenAIModel
from trader.infra.settings import LoadRuntimeSettings
from trader.infra.settings.models import GptSettings
from trader.infra.shutdown import ShutdownDeadline
from trader.recommendation.application.runtime.gpt_schedule import GptTask
from trader.recommendation.application.runtime.market_research import MarketResearch, SelectionTiming
from trader.recommendation.domain.candidate.filters import HardFilterPolicy
from trader.recommendation.domain.evidence.hotspots import HOTSPOT_SOURCE_DOMAINS, NewsContext, NewsEvidence
from trader.recommendation.domain.market.eligibility import HistoricalStEligibilitySnapshot
from trader.recommendation.domain.publication.models import Strategy

_POLICY = HardFilterPolicy(frozenset(), {"financial_fraud_history": 0.0})
_CURRENT = "/api/research/current"
_NEWS = "/api/research/hotspots"


def _system(tmp_path):
    config = BuildColdStartConfig(tmp_path)
    settings = LoadRuntimeSettings(config, offline=True)
    assert settings.data_paths.root.is_relative_to(tmp_path)
    return bootstrap.BuildProfiledSystem(
        config, runtime=replace(settings, gpt=GptSettings(True, 20, "", "fixture-only")), profiles=("v2", "v5"),
    )


def test_approved_host_arms_only_validated_tasks_and_expires_without_rollover(tmp_path, monkeypatch):
    clock = [SCAN]
    monkeypatch.setattr(bootstrap, "_utc_now", lambda: clock[0])
    config = BuildColdStartConfig(tmp_path)
    settings = LoadRuntimeSettings(config, offline=True)
    assert settings.data_paths.root.is_relative_to(tmp_path)
    settings = replace(settings, gpt=GptSettings(True, 20, "", "verified-test"))
    settings.data_paths.root.mkdir(parents=True, exist_ok=True)
    ledger = OpenAIBudget(settings.data_paths.root / "openai_budget.sqlite3", lambda: clock[0])
    grant = OpenAIGrant(
        organization="organization", project="project", starts_at=SCAN - timedelta(hours=1),
        expires_at=SCAN + timedelta(days=2), allowance_nusd=100_000_000_000, protected_nusd=1_000_000_000, trading_days=(SCAN.date(),),
        request_limit=5208, requests_per_minute=60, models=tuple(OpenAIModel),
        price_verified=True, credit_only_verified=True,
    )
    ledger.initialize(grant)
    ApproveLocalAccess(LocalAccess(grant, 7897, 10, 11, 12, 9, 20), ledger, "verified-test")
    system = bootstrap.BuildProfiledSystem(config, runtime=settings, profiles=("v2", "v5"))
    jobs = system.systems[0].market_research.jobs
    assert jobs.active() and jobs.news.context is not None
    assert jobs.timing.scan_seconds(4367, 100) == 900
    assert jobs.timing.final_seconds() == 40
    assert system.app.test_client().get("/api/status?profile=v5").get_json()["research"]["role"] == "primary"
    client = bootstrap.BuildOpenAIClient(settings, lambda: False)
    assert client.authorize() == grant
    clock[0] = grant.expires_at
    assert not jobs.active() and client.authorize() is None
    assert not bootstrap.BuildOpenAIClient(settings, lambda: False).active()


def test_production_without_role_or_evidence_never_creates_a_ledger(tmp_path, monkeypatch):
    monkeypatch.setattr(bootstrap, "_utc_now", lambda: SCAN)
    monkeypatch.setattr(bootstrap, "OpenExternalHttp", lambda: pytest.fail("unexpected HTTP"))
    system = _system(tmp_path)
    primary, secondary = system.systems
    resource = primary.market_research
    assert secondary.market_research is None and not resource.start()
    jobs = resource.jobs
    jobs.restore()
    jobs.select(GptTask.MARKET_SCAN)
    jobs.update_news()
    assert replace(jobs.news, is_primary=lambda: True, is_trading_day=lambda _: True).tick().snapshot is None
    client = system.app.test_client()
    assert client.get(_NEWS).get_json()["reason"] == "news_context_unavailable"
    status = client.get("/api/status?profile=v5").get_json()["research"]
    assert status["role"] == "preview" and not status["throughput_verified"]
    assert status["times"]["publish"] == "14:50" and status["hotspots"]["reason"] == "news_context_unavailable"
    assert client.get(_CURRENT).get_json()["boards"]["tomorrow"]["reason"] == "no_original"
    assert client.get(_CURRENT + "?profile=v2").status_code == 400
    assert client.post(_CURRENT).status_code == 405
    assert not system.settings.data_paths.root.exists()


class _Session:
    def __init__(self, tmp_path, monkeypatch, *, request_limit=25, rpm=20):
        self.now = SCAN
        self.sent = []
        self.block_tomorrow = False
        self.tomorrow_sent = threading.Event()
        self.release = threading.Event()
        self.transport = MagicMock()
        self.transport.__enter__.return_value = self.transport
        self.transport.post.side_effect = self._send
        monkeypatch.setattr(bootstrap, "_utc_now", lambda: self.now)
        monkeypatch.setattr(bootstrap, "OpenExternalHttp", lambda: self.transport)
        make_client = bootstrap.BuildOpenAIClient
        make_news = bootstrap.BuildNewsRunner
        grant = OpenAIGrant(
            organization="fixture", project="fixture", starts_at=SCAN - timedelta(hours=5),
            expires_at=SCAN + timedelta(days=2), allowance_nusd=77_000_000_000, protected_nusd=1_000_000_000,
            request_limit=request_limit, requests_per_minute=rpm,
            models=tuple(OpenAIModel), search_domains=HOTSPOT_SOURCE_DOMAINS,
            verified_search_input_limit=80_000, verified_search_call_limit=1, price_verified=True, credit_only_verified=True,
        )

        def client(*args):
            instance = make_client(*args)
            instance.budget.path.parent.mkdir(parents=True, exist_ok=True)
            instance.budget.initialize(grant)
            return replace(instance, authorize=lambda: grant, sleep=lambda _: None)

        def news(*args, **kwargs):
            return replace(make_news(*args, **kwargs), context=self.context, is_trading_day=lambda _: True,
                           is_primary=lambda: True)

        monkeypatch.setattr(bootstrap, "BuildOpenAIClient", client)
        monkeypatch.setattr(bootstrap, "BuildNewsRunner", news)
        self.system = _system(tmp_path)
        self.client = self.system.app.test_client()
        primary, secondary = self.system.systems
        self.jobs = replace(primary.market_research.jobs, timing=SelectionTiming(8.0, 14.0, 15.0, 20.0))
        self.capture = self.jobs.originals.selection.capture
        assert primary.scheduler._dependencies.market_refresh._gpt_market is self.capture
        assert secondary.scheduler._dependencies.market_refresh._gpt_market is None

    def context(self):
        code = "600000"
        evidence = NewsEvidence(
            "notice", "原件主题", f"https://www.sse.com.cn/fixture/{self.now.hour}",
            self.now, self.now, (code,), True,
        )
        return NewsContext(
            (evidence,), (SelectionFeatures(1, self.now)[0].quote,),
            HistoricalStEligibilitySnapshot.ready("a" * 64, (code,)), frozenset(), 30,
        )

    def advance(self, minute, second=0, price=12.0):
        self.now = SCAN.replace(minute=minute, second=second)
        features = SelectionFeatures(4, self.now)
        features[0] = replace(features[0], quote=replace(features[0].quote, price=price))
        self.capture.capture(SelectionBatch(features, self.now), self.now, _POLICY)

    def _send(self, _url, **kwargs):
        payload = kwargs["json"]
        data = json.loads(payload["input"])
        output = []
        if "disclosures" in data:
            self.sent.append("news")
            url = self.context().evidence[0].source_url
            stock = {"name": self.context().eligible_quotes[0].name, "code": "600000", "source_url": url}
            result = {"themes": [{"name": "提议", "source_url": url, "stocks": [stock]}],
                      "judgment": "行业分化。", "risk": "波动。"}
        elif "issuers" in data:
            self.sent.append("review")
            result = {"findings": [{
                "code": item["code"], "summary": "披露待核",
                "source": item["news"][0]["source_url"] if item["news"] else item["risk_codes"][0],
            } for item in data["issuers"]]}
        else:
            task = data.get("target", "scan")
            self.sent.append(task)
            if task == "tomorrow" and self.block_tomorrow:
                self.tomorrow_sent.set()
                assert self.release.wait(15)
            stock = data["stocks"][0]
            pick = {"code": stock["code"], "source": stock["quote_id"], "reason": "证据", "risk": "回落"}
            result = ({"tomorrow": [pick], "d25": [pick]} if task == "scan"
                      else {"target": task, "selected": [{**pick, "rank": 1}]})
        output.append({"type": "message", "role": "assistant", "status": "completed",
                       "content": [{"type": "output_text", "text": json.dumps(result)}]})
        return HttpResponse(200, json.dumps({
            "model": payload["model"], "status": "completed", "output": output,
            "usage": {"input_tokens": 3000, "output_tokens": 500,
                      "input_tokens_details": {"cached_tokens": 0, "cache_write_tokens": 0}},
        }).encode())


def test_timing_is_required_and_review_only_does_not_claim_or_publish(tmp_path, monkeypatch):
    session = _Session(tmp_path, monkeypatch)
    jobs = replace(session.jobs, timing=None, news=replace(session.jobs.news, context=None))
    assert not jobs.read_status().throughput_verified
    session.advance(25)
    jobs.select(GptTask.MARKET_SCAN)
    session.advance(36)
    board = replace(BuildWebFreeze(), observed_at=session.now, trade_date=session.now.date())
    board = replace(board, items=(replace(board.items[0], risk_codes=("high_volatility",)),))
    assert session.system.systems[0].freeze_index.publish(board, expected_version=None).accepted
    jobs.review()
    session.advance(42)
    jobs.select(GptTask.FINAL_TOMORROW)
    jobs.select(GptTask.FINAL_D25)
    session.advance(45)
    jobs.publish()
    assert session.sent == ["review"]
    assert not jobs.originals.journal.read(SCAN.date()).attempted
    assert not jobs.originals.read().originals
    assert jobs.read_current().reviews[0].source == "high_volatility"


def test_timing_guards_4367_stocks_and_initial_schedule_uses_one_cut(tmp_path, monkeypatch):
    session = _Session(tmp_path, monkeypatch, request_limit=46, rpm=44)
    jobs = session.jobs
    batch = SelectionBatch(SelectionFeatures(4367))
    session.capture.capture(batch, SCAN, _POLICY)
    assert jobs.timing.scan_seconds(4367, 100) == 900
    assert jobs.timing.scan_seconds(4500, 100) == 920
    assert jobs.timing.scan_seconds(4501, 100) is None
    assert jobs.timing.final_seconds() == 42.5
    replace(jobs, timing=replace(jobs.timing, scan_batch_seconds=16)).select(GptTask.MARKET_SCAN)
    replace(jobs, timing=replace(jobs.timing, batch_size=99)).select(GptTask.MARKET_SCAN)
    replace(jobs, timing=replace(jobs.timing, final_size=87)).select(GptTask.MARKET_SCAN)
    assert not jobs.originals.journal.read(SCAN.date()).attempted and not session.sent
    real_project = jobs.originals.selection.project
    project = MagicMock(side_effect=real_project)
    monkeypatch.setattr(type(jobs.originals.selection), "project", project)
    jobs.select(GptTask.MARKET_SCAN)
    jobs.select(GptTask.MARKET_SCAN)
    assert project.call_count == 1
    assert session.sent == ["scan"] * 44
    scan = jobs.originals.journal.read(SCAN.date()).scan
    assert scan.complete and len(scan.covered_codes) == 4367
    assert [len(item.codes) for item in scan.batches] == [100] * 43 + [67]


@pytest.mark.parametrize("value", (0, -1, True, float("nan"), float("inf")))
def test_invalid_or_unmeasured_timing_is_not_a_dispatch_grant(value):
    with pytest.raises(ValueError, match="invalid_selection_timing"):
        SelectionTiming(value, 2, 3, 20)


def test_end_to_end_timing_ledger_and_read_only_views_are_independent(tmp_path, monkeypatch):
    session = _Session(tmp_path, monkeypatch)
    jobs = session.jobs
    session.now = SCAN.replace(hour=10, minute=0)
    jobs.update_news()
    assert session.client.get(_NEWS).get_json()["themes"][0]["name"] == "原件主题"
    session.advance(0)
    jobs.update_news()
    afternoon = session.client.get(_NEWS).get_json()
    assert afternoon["themes"][0]["source_url"].endswith("/14")
    session.advance(25)
    replace(jobs, timing=None).select(GptTask.MARKET_SCAN)
    assert session.sent == ["news", "news"]
    jobs.select(GptTask.MARKET_SCAN)
    scan = json.loads(session.transport.post.call_args.kwargs["json"]["input"])
    assert scan["news"]["updated_at"] == afternoon["updated_at"]
    session.advance(36)
    board = replace(BuildWebFreeze(), observed_at=session.now, trade_date=session.now.date())
    assert session.system.systems[0].freeze_index.publish(board, expected_version=None).accepted
    jobs.review()
    session.advance(40)
    jobs.update_news()
    assert session.client.get(_NEWS).get_json() == afternoon
    session.advance(42)
    for task in (GptTask.FINAL_TOMORROW, GptTask.FINAL_D25):
        jobs.select(task)
        jobs.select(task)
        final = json.loads(session.transport.post.call_args.kwargs["json"]["input"])
        assert final["news"]["updated_at"] == afternoon["updated_at"]
    session.advance(49, 59)
    jobs.publish()
    assert not jobs.originals.read().originals
    session.now = SCAN.replace(minute=50)
    assert not jobs.read_status().throughput_verified
    replace(jobs, timing=None).publish()
    assert not jobs.originals.read().originals
    jobs.publish()
    assert jobs.read_status().throughput_verified
    original = session.client.get(_CURRENT)
    data = original.get_json()["boards"]["tomorrow"]
    assert data["status"] == "published" and data["coverage"]["covered"] == 4
    assert data["items"][0]["quote"]["unverified_st"] is True
    assert session.client.get(_CURRENT, headers={"If-None-Match": original.headers["ETag"]}).status_code == 304
    session.advance(51, price=12.8)
    after = session.client.get(_CURRENT).get_json()["boards"]["tomorrow"]
    assert after["publication_id"] == data["publication_id"]
    assert after["items"][0]["quote"]["price"] == 12.8 and after["items"][0]["original_price"] == 12
    session.advance(52)
    updated = replace(
        board, observed_at=session.now, sequence=board.sequence + 1,
        items=(replace(board.items[0], risk_codes=("high_volatility",)),),
    )
    assert session.system.systems[0].freeze_index.publish(updated, expected_version=board.version).accepted
    jobs.review()
    assert session.sent == ["news", "news", "scan", "review", "tomorrow", "d25"]
    assert session.client.get(_CURRENT).get_json()["reviews"] == []
    changed = replace(updated, sequence=updated.sequence + 1)
    assert session.system.systems[0].freeze_index.publish(changed, expected_version=updated.version).accepted
    assert session.client.get(_CURRENT).get_json()["reviews"] == []
    session.now = SCAN.replace(minute=57)
    jobs.review()
    jobs.update_news()
    jobs.restore()
    assert len(jobs.originals.read().originals) == 2
    assert session.client.get(_CURRENT).get_json()["boards"]["d25"]["items"][0]["quote"]["status"] == "stale"
    restarted = bootstrap.BuildProfiledSystem(
        tmp_path / "config/runtime.json", runtime=session.system.settings, profiles=("v2", "v5"),
    )
    restarted.systems[0].market_research.jobs.restore()
    client = restarted.app.test_client()
    restored = client.get(_CURRENT).get_json()
    assert restored["boards"]["tomorrow"]["publication_id"] == data["publication_id"]
    assert restored["boards"]["tomorrow"]["items"][0]["unverified_st"] is True
    assert restored["boards"]["tomorrow"]["items"][0]["quote"] == {"status": "missing"}
    assert restored["reviews"] == []
    assert client.get(_NEWS).get_json()["themes"][0]["name"] == "原件主题"
    session.now += timedelta(days=1)
    assert session.client.get(_CURRENT).get_json()["boards"]["d25"]["status"] == "missing"
    assert session.client.get(_NEWS).get_json()["status"] == "unavailable" and len(session.sent) == 6


def test_after_close_start_is_read_only_and_only_displays_completed_boards(tmp_path, monkeypatch):
    session = _Session(tmp_path, monkeypatch)
    jobs = session.jobs
    session.advance(25)
    jobs.select(GptTask.MARKET_SCAN)
    session.advance(42)
    jobs.select(GptTask.FINAL_TOMORROW)
    jobs.select(GptTask.FINAL_D25)
    session.advance(49, 59)
    session.now = SCAN.replace(minute=50)
    jobs.publish()
    live = session.client.get(_CURRENT).get_json()
    assert not live["after_close"] and all(board["items"] for board in live["boards"].values())
    sent = tuple(session.sent)
    session.now = SCAN.replace(hour=15, minute=0)
    assert all(not row["items"] for row in session.client.get(_CURRENT).get_json()["boards"].values())

    def restart():
        system = bootstrap.BuildProfiledSystem(
            tmp_path / "config/runtime.json", runtime=session.system.settings, profiles=("v2", "v5"),
        )
        primary = system.systems[0]
        current = primary.market_research.jobs
        monkeypatch.setattr(current.rankings, "restore", lambda _: pytest.fail("late startup used intraday locks"))
        primary.initialize()
        return current, system.app.test_client()

    cold, client = restart()
    pending = client.get(_CURRENT).get_json()
    assert pending["after_close"] and not pending["reviews"]
    assert all(row == {"status": "missing", "reason": "no_close", "items": []} for row in pending["boards"].values())
    session.now += timedelta(seconds=5)
    features = SelectionFeatures(4, session.now)
    features[0] = replace(features[0], quote=replace(features[0].quote, price=12.21))
    batch = SelectionBatch(features, session.now)
    cold.originals.selection.capture.capture(batch, session.now, _POLICY)
    cold.publish()
    cold.rerank(GptTask.RERANK_TOMORROW)
    cold.rerank(GptTask.RERANK_D25)
    cold.review()
    cold.update_news()
    assert not cold.originals.journal.read(session.now.date()).closes
    assert client.get(_CURRENT).get_json() == pending
    assert client.get("/api/status?profile=v5").get_json()["research"]["boards"] == {}

    # The process watching the intraday lock may still record that exact list at the close.
    session.capture.capture(batch, session.now, _POLICY)
    jobs.originals.close(Strategy.TOMORROW)
    restored, client = restart()
    restored.originals.selection.capture.capture(batch, session.now, _POLICY)
    restored.publish()
    restored_view = client.get(_CURRENT).get_json()
    first = restored_view["boards"]["tomorrow"]
    assert first["close_status"] == "frozen" and first["items"][0]["close_price"] == 12.21
    assert first["publication_id"] == live["boards"]["tomorrow"]["publication_id"]
    assert restored_view["boards"]["d25"] == pending["boards"]["d25"]
    assert len(restored.originals.journal.read(session.now.date()).closes) == 1
    assert tuple(session.sent) == sent
    session.now += timedelta(days=1)
    assert all(not row["items"] for row in client.get(_CURRENT).get_json()["boards"].values())


def test_preclose_restart_restores_orders_before_scheduling_and_isolates_read_failure(tmp_path, monkeypatch):
    session = _Session(tmp_path, monkeypatch)
    session.advance(59, 59)
    primary = session.system.systems[0]
    calls = []

    def restore(day):
        calls.append(day)
        raise OSError("fixture")

    monkeypatch.setattr(session.jobs.rankings, "restore", restore)
    monkeypatch.setattr(primary.supervisor, "initialize", lambda: calls.append("supervisor"))
    primary.initialize()
    assert calls == [session.now.date(), "supervisor"] and not session.sent


def test_slow_tomorrow_cannot_delay_d25_or_publication_and_stop_is_bounded(tmp_path, monkeypatch):
    session = _Session(tmp_path, monkeypatch)
    session.advance(25)
    session.jobs.select(GptTask.MARKET_SCAN)
    session.advance(40)
    session.jobs.update_news()
    session.advance(42)
    session.block_tomorrow = True
    resource = MarketResearch(session.jobs)
    assert resource.start() and not resource.start()
    try:
        assert session.tomorrow_sent.wait(4)
        until = time.monotonic() + 4
        journal = session.jobs.originals.journal
        while not journal.read(SCAN.date()).final(Strategy.D25) and time.monotonic() < until:
            time.sleep(.02)
        assert journal.read(SCAN.date()).final(Strategy.D25)
        session.advance(49, 59)
        session.now = SCAN.replace(minute=50)
        until = time.monotonic() + 4
        while not session.jobs.originals.read().originals and time.monotonic() < until:
            time.sleep(.02)
        assert [item.strategy for item in session.jobs.originals.read().originals] == [Strategy.D25]
        assert resource.stop(wait=True, deadline=ShutdownDeadline.start(.01)).timed_out
    finally:
        session.release.set()
        assert resource.stop(wait=True, deadline=ShutdownDeadline.start(5)).completed
    assert not journal.read(SCAN.date()).final(Strategy.TOMORROW).stocks
    assert session.sent.count("tomorrow") == session.sent.count("d25") == 1
