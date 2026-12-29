"""Session cutoffs, independent workers and the in-memory delivery boundary."""

from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from threading import Barrier, Event
from unittest.mock import Mock
from zoneinfo import ZoneInfo

import pytest

from trader.http_api.route_services import ProfiledWebServices, UnifiedWebServices
from trader.infra.settings import LoadRuntimeSettings
from trader.infra.settings.data_paths import DataPaths
from trader.infra.shutdown import ShutdownDeadline
from trader.recommendation.application.pipeline.freeze_publish.event_stream import UnifiedFreezeEventStream
from trader.recommendation.application.pipeline.freeze_publish.read_only_queries import UnifiedFreezeQueries
from trader.recommendation.application.research_boards import BoardQueries, BoardView, V8Result
from trader.recommendation.domain.publication.models import Strategy
from trader.recommendation.domain.v6_ranking import RankV6Candidates, V6Candidate, V6Ranking
from trader.recommendation.domain.v8 import V8Basket, V8Position
from trader.recommendation.infra.derived_boards import BoardEngine, BoardWorker
from trader.recommendation.infra.settings.loading import LoadStrategySettings
from trader.recommendation.infra.v8_inference import InstallV8Weights
from trader.web import CreateApp

_DAY = datetime(2026, 12, 28, 10, tzinfo=ZoneInfo("Asia/Shanghai"))
_ROOT = Path(__file__).resolve().parents[4]


def _rank() -> V6Ranking:
    candidate = V6Candidate(
        "600012", "main", "C", 10.0, 10000.0, _DAY, 55.0, 0.0, 0.2, 0.1, 10.0, "observe_only", None,
    )
    return RankV6Candidates(
        (candidate,), strategy=Strategy.TOMORROW, trade_date=_DAY.date(), observed_at=_DAY,
        population_count=10, source_counts=(2, 3, 5), source_versions=("one", "two", "three"),
    )


def test_session_boundaries_and_http_projection() -> None:
    now = _DAY
    queries = BoardQueries(lambda: now, 570, 120)
    day = now.date()
    queries.update_v6(day, BoardView("live", day, _rank()), BoardView("v6_waiting_sources", day))
    queries.update_v8(day, BoardView("waiting_close", day))
    freezes = Mock(spec=UnifiedFreezeQueries)
    services = ProfiledWebServices(
        {"v2": UnifiedWebServices(freezes, UnifiedFreezeEventStream(), lambda: {})}, "v2", boards=queries.read,
    )
    client = CreateApp(services=services).test_client()
    url = "/api/research/boards/"
    response = client.get(url + "tomorrow")
    assert response.headers["Cache-Control"] == "no-store"
    live = response.get_json()
    assert live["v6"]["seats"][0]["v1_probability"] == 0
    assert "source_versions" not in live["v6"] and live["v8"]["status"] == "waiting_close"
    assert client.get(url + "long").status_code == 400
    assert client.get(url + "d25?profile=v2").status_code == 400
    assert client.get(url + "d25").get_json()["v6"]["status"] == "v6_waiting_sources"
    now += timedelta(seconds=121)
    assert client.get(url + "tomorrow").get_json()["v6"]["status"] == "stale"
    now = _DAY.replace(hour=15)
    assert "seats" not in client.get(url + "tomorrow").get_json()["v6"]
    position = V8Position("600012", "C", 1, -0.2, 1.0, "new_entry", 10.0)
    daily = V8Result(day, now, now, "a" * 64, None, V8Basket((position,), (), 1000))
    queries.update_v8(day, BoardView("closed", day, daily))
    v8 = client.get(url + "tomorrow").get_json()["v8"]
    assert v8 == client.get(url + "d25").get_json()["v8"]
    assert v8["positions"][0]["weight"] == 1.0 and "source_hash" not in v8
    now += timedelta(hours=9)
    assert "positions" not in client.get(url + "tomorrow").get_json()["v8"]
    assert not freezes.mock_calls


def test_calendar_and_missing_sources_do_not_write_or_trigger_training(tmp_path: Path) -> None:
    now = _DAY.replace(hour=9, minute=29)
    settings = LoadRuntimeSettings(_ROOT / "config/runtime.json", offline=True)
    settings = replace(settings, data_paths=DataPaths(tmp_path))
    targets = LoadStrategySettings(settings.strategy_config_path).prediction_targets
    engine = BoardEngine(settings, targets, settings.sqlite_policy.for_medium("ssd"), lambda: now)
    assert not engine.observers("v5") and len(engine.observers("v1")) == 1
    calendar = (_DAY.date(), _DAY.date() + timedelta(days=1))

    def status() -> tuple[str, str]:
        engine.refresh_v6(lambda: calendar)
        engine.refresh_v8(lambda: calendar)
        boards = engine.queries.read(Strategy.TOMORROW)
        return boards.v6.status, boards.v8.status

    assert status() == ("preopen", "preopen")
    now = now.replace(minute=30)
    assert status() == ("v6_waiting_sources", "waiting_close")
    with pytest.raises(ValueError, match="board_session_not_closed"):
        engine.closed_v8((now.date(),), save=True)
    now = now.replace(hour=15, minute=0)
    assert status() == ("v6_freeze_missing", "v8_weights_missing")
    now += timedelta(days=4)
    assert status() == ("calendar_unavailable", "calendar_unavailable")
    assert not tuple(tmp_path.iterdir())
    source = tmp_path / "unverified.pt"
    source.write_bytes(b"invalid")
    with pytest.raises(ValueError, match="v8_weight_digest_mismatch"):
        InstallV8Weights(source, engine.root)
    assert not engine.root.exists()


def test_parallel_workers_join_under_one_budget() -> None:
    barrier = Barrier(3, timeout=5)

    def meet() -> None:
        barrier.wait()

    workers = tuple(BoardWorker(name, meet, Event()) for name in ("v6", "v8"))
    try:
        assert all(worker.start() for worker in workers)
        barrier.wait()
    finally:
        budget = ShutdownDeadline.start(5)
        for worker in workers:
            worker.stop(wait=False, deadline=budget)
        for worker in workers:
            assert worker.stop(wait=True, deadline=budget).completed
