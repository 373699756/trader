"""Session cutoffs, independent workers and the in-memory delivery boundary."""

from dataclasses import replace
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
from threading import Barrier, Event
from unittest.mock import Mock
from zoneinfo import ZoneInfo

import pytest

from tests.helpers.download.company.normalized_round import FinancialObservation
from tests.helpers.recommendation.market_data import BuildMarketQuote
from trader.download.domain.company_source_records import CompanyFinancialScoringObservation
from trader.download.infra.market_history_inputs import MarketHistory, MarketPrice
from trader.download.infra.v8_panel import V8DailyRow, V8PanelReceipt
from trader.http_api.response.research_boards import ProjectResearchBoards
from trader.http_api.route_services import ProfiledWebServices, UnifiedWebServices
from trader.infra.settings import LoadRuntimeSettings
from trader.infra.settings.data_paths import DataPaths
from trader.infra.shutdown import ShutdownDeadline
from trader.recommendation.application.board_history import BoardHistory
from trader.recommendation.application.history_quotes import FrozenSeatPrices, HistoryQuoteMonth
from trader.recommendation.application.pipeline.freeze_publish.event_stream import UnifiedFreezeEventStream
from trader.recommendation.application.pipeline.freeze_publish.read_only_queries import UnifiedFreezeQueries
from trader.recommendation.application.ports.static_reference import StaticReferenceRead
from trader.recommendation.application.research_boards import BoardQueries, BoardView, V8Anchor, V8Close, V8Result
from trader.recommendation.domain.market.frozen_performance import FrozenClosePerformance
from trader.recommendation.domain.market.models import Board
from trader.recommendation.domain.market.price_basis import HistoryPriceAnchor
from trader.recommendation.domain.market.research import ResearchObservation
from trader.recommendation.domain.market.static import StaticIssuer, StaticMarketReference
from trader.recommendation.domain.outcomes.models import D25CloseEvidence, TomorrowCloseEvidence
from trader.recommendation.domain.outcomes.prediction_target import PredictionTarget
from trader.recommendation.domain.publication.models import Strategy
from trader.recommendation.domain.v6_ranking import RankV6Candidates, V6Candidate, V6Ranking, V6Weights
from trader.recommendation.domain.v8 import V8_WINDOW, V8Basket, V8Position
from trader.recommendation.infra.board_records import BoardRecords
from trader.recommendation.infra.derived_boards import BoardEngine, BoardWorker
from trader.recommendation.infra.settings.loading import LoadStrategySettings
from trader.recommendation.infra.v6_sources import V6SourceReader
from trader.recommendation.infra.v8_inference import InstallV8Weights
from trader.recommendation.infra.v8_local import ReadV8Financials, ReadV8LocalHistory
from trader.web import CreateApp

_DAY = datetime(2026, 12, 28, 10, tzinfo=ZoneInfo("Asia/Shanghai"))
_ROOT = Path(__file__).resolve().parents[4]


def _rank() -> V6Ranking:
    candidate = V6Candidate(
        "600012", "main", "C", 10.0, 10000.0, _DAY, 55.0, 0.0, 0.2, 0.1, 10.0, "observe_only", None,
        voter_downside=(0.52, 0.21, 0.50), voter_neutral=(0.48, 0.59, 0.40),
    )
    return RankV6Candidates(
        (candidate,), strategy=Strategy.TOMORROW, trade_date=_DAY.date(), observed_at=_DAY,
        population_count=10, source_counts=(2, 3, 5), source_versions=("one", "two", "three"),
        weights=V6Weights(0.125, 0.125, 0.25, 0.5, 0.0),
    )


def test_cached_market_fields_keep_board_price_and_respect_observation_time() -> None:
    now = _DAY.replace(hour=15)
    day = now.date()
    queries = BoardQueries(lambda: now, 570, 120)
    position = V8Position("600012", "C", 1, -0.2, 1.0, "new_entry", 10.0)
    daily = V8Result(day, now, now, "a" * 64, None, V8Basket((position,), (), 1000))
    queries.update_v6(day, BoardView("closed", day, _rank()), BoardView("starting"))
    queries.update_v8(day, BoardView("closed", day, daily))
    quote = replace(BuildMarketQuote("600012"), source_time=now, received_time=now)
    cached = Mock(return_value=(quote,))
    queries.bind_market(cached, lambda: StaticReferenceRead(None, "empty", False, 1))

    def projected():
        return ProjectResearchBoards(Strategy.TOMORROW, queries.read(Strategy.TOMORROW))

    result = projected()
    assert result["v6"]["veto_count"] == 0
    assert result["v6"]["seats"][0]["downside_votes"] == 1
    assert [voter["downside_probability"] for voter in result["v6"]["seats"][0]["voters"]] == [0.52, 0.21, 0.50]
    assert result["v8"]["factor_source"] == "daily"
    cached.assert_called_once_with(["600012"])
    for item in (result["v6"]["seats"][0], result["v8"]["positions"][0]):
        assert item["price"] == 10.0
        assert item["market"]["price"] == quote.price
        assert item["market"]["market_cap"] == quote.market_cap
    cached.return_value = (replace(quote, source_time=_DAY),)
    assert "price" not in projected()["v8"]["positions"][0]["market"]
    cached.return_value = (replace(quote, source_time=_DAY - timedelta(days=1)),)
    assert projected()["v6"]["seats"][0]["market"] is None
    cached.return_value = (replace(quote, received_time=now + timedelta(seconds=1)),)
    assert projected()["v8"]["positions"][0]["market"] is None
    issuer = StaticIssuer("600012", "示例公司", Board.MAIN, "SH", None, False, False)
    reference = StaticMarketReference((issuer,), "official", _DAY)
    queries.bind_market(cached, lambda: StaticReferenceRead(reference, "official", False, 1))
    for item in (projected()["v6"]["seats"][0], projected()["v8"]["positions"][0]):
        assert item["market"] == {"name": "示例公司", "board": "main"}
        assert item["price"] == 10.0


def test_frozen_boards_restore_their_own_quotes_after_restart_and_accept_newer_market_data() -> None:
    day = _DAY.date()
    close = _DAY.replace(hour=15)
    now = close + timedelta(minutes=10)
    queries = BoardQueries(lambda: now, 570, 180)
    quote = replace(
        BuildMarketQuote("600012"), price=10, source_time=close, received_time=close, market_cap=300000000,
        turnover_rate=6.72, amount=10000, pct_change=11.94,
    )
    rank = replace(_rank(), observed_at=close, seats=(replace(_rank().seats[0], quote_source_time=close),))
    position = V8Position("600012", "C", 1, -0.2, 1.0, "new_entry", 10.0)
    daily = V8Result(day, close, close, "a" * 64, None, V8Basket((position,), (), 1000))
    queries.update_v6(day, BoardView("closed", day, rank, quotes=(quote,)), BoardView("starting"))
    queries.update_v8(day, BoardView("closed", day, daily, quotes=(replace(quote, turnover_rate=6.71),)))
    cached = Mock(return_value=())
    queries.bind_market(cached, lambda: StaticReferenceRead(None, "empty", False, 1))

    def markets():
        boards = ProjectResearchBoards(Strategy.TOMORROW, queries.read(Strategy.TOMORROW))
        return boards["v6"]["seats"][0]["market"], boards["v8"]["positions"][0]["market"]

    saved = markets()
    assert [item["turnover_rate"] for item in saved] == [6.72, 6.71]
    for item in saved:
        assert (item["pct_change"], item["amount"], item["market_cap"]) == (11.94, 10000, 300000000)
    cached.return_value = (replace(quote, price=11, source_time=_DAY),)
    assert markets() == saved
    cached.return_value = (replace(quote, price=12, source_time=now, received_time=now),)
    assert all(item["price"] == 12 for item in markets())
    cached.return_value = (replace(quote, price=13, source_time=now, received_time=now + timedelta(seconds=1)),)
    assert markets() == saved


def test_v8_intraday_reports_require_adoption_freshness_and_positive_per_share_values() -> None:
    cache = Mock()
    code = "600001"
    codes = frozenset({code})
    publication = _DAY - timedelta(days=60)
    sealed = _DAY - timedelta(days=20)

    def read(eps=2.0, adoption=_DAY, age=120):
        source = FinancialObservation(code=code, at=publication, cutoff=sealed, eps=eps)
        cache.cached.return_value = {code: ResearchObservation(
            financial_scoring_observation=CompanyFinancialScoringObservation(source, sealed),
            financial_scoring_adopted_at=adoption,
        )}
        return ReadV8Financials(cache, age, codes, _DAY)

    report, = read()
    assert (report.basic_eps, report.book_value_per_share, report.available_at) == (2, 5, sealed)
    cache.cached.assert_called_once_with([code], include_structured=True, as_of=_DAY)
    assert not read(eps=-0.5) and not read(eps=None)
    assert not read(adoption=None) and not read(adoption=_DAY + timedelta(seconds=1))
    assert not read(age=30)


def test_v8_intraday_history_rejects_mixed_volume_units_and_snapshot_revisions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    dates = tuple((_DAY - timedelta(days=i)).date() for i in reversed(range(1, V8_WINDOW)))
    codes = frozenset({"600001"})
    row = MarketPrice(dates[0], "600001", 10, 11, 9, 10, 210_000, 1.3, 20_000)
    bad = replace(row, trade_date=dates[1], volume_shares=200)
    history = MarketHistory(_DAY - timedelta(days=1), "a" * 64, (row, bad))
    reader = Mock(return_value=history)
    monkeypatch.setattr("trader.recommendation.infra.v8_local.ReadMarketHistory", reader)

    def load(requested, cached=None):
        return ReadV8LocalHistory(
            tmp_path, trade_dates=dates, codes=requested, as_of=_DAY, sqlite_policy=Mock(), cached=cached,
        )

    first = load(codes)
    bar, = first.rows
    assert (bar.vol, bar.amount, bar.vwap) == (200, 210, 10.5)
    assert load(codes, first) is first
    reader.assert_called_once()
    second = replace(row, code="600002")
    reader.return_value = replace(history, rows=(second,))
    expanded = load(codes | {"600002"}, first)
    assert reader.call_args.kwargs["codes"] == {"600002"}
    assert len(expanded.rows) == 2
    reader.return_value = replace(history, source_hash="b" * 64, rows=(second,))
    revised = load(codes | {"600002"}, first)
    assert reader.call_args.kwargs["codes"] == {"600001", "600002"}
    assert revised.source_hash != first.source_hash and len(revised.rows) == 1
    reader.return_value = replace(history, observed_at=_DAY + timedelta(seconds=1))
    with pytest.raises(ValueError, match="v8_panel_not_visible"):
        load(codes)


def test_session_boundaries_and_http_projection() -> None:
    now = _DAY
    queries = BoardQueries(lambda: now, 570, 120)
    day = now.date()
    queries.update_v6(day, BoardView("live", day, _rank()), BoardView("v6_waiting_sources", day))
    queries.update_v8(day, BoardView("v8_waiting_v1", day))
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
    assert "weights" not in live["v6"] and "v5_probability" not in live["v6"]["seats"][0]
    assert "source_versions" not in live["v6"] and live["v8"]["status"] == "v8_waiting_v1"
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


def test_board_history_shares_dates_quotes_and_target_windows_without_accessing_trained_records() -> None:
    close = _DAY.replace(hour=15)
    day = close.date()
    now = close + timedelta(days=6)
    queries = BoardQueries(lambda: now, 570, 180)
    history = BoardHistory(lambda: now, queries)
    tomorrow = PredictionTarget(Strategy.TOMORROW, 500)
    d25 = PredictionTarget(Strategy.D25, 100)
    history.install_v6(replace(_rank(), observed_at=close), tomorrow)
    position = V8Position("600013", "C", 1, -0.2, 1.0, "new_entry", 10.0)
    anchor = V8Anchor("600013", "样本", "main", close, 1.5)
    receipt = V8Close("b" * 64, _DAY, (anchor,), tomorrow.identity, d25.identity)
    snapshot = V8Result(day, close, close + timedelta(seconds=60), "a" * 64, None, V8Basket((position,), (), 1000), receipt)
    history.install_v8(snapshot)
    assert set(history.seats(HistoryQuoteMonth(2026, 12))) == {(day, "600012"), (day, "600013")}
    assert not history.seats(HistoryQuoteMonth(2026, 11))
    dates = tuple(day + timedelta(days=index) for index in range(6))
    prices = tuple(HistoryPriceAnchor(at, price, price) for at, price in zip(dates, (10, 10.5, 10, 10, 10, 10.4), strict=True))
    owner = Mock()
    owner.cached_quotes.return_value = {}
    owner.prediction_dates.side_effect = lambda strategy, day: dates[1:2] if strategy is Strategy.TOMORROW else dates[2:]
    path = FrozenClosePerformance(
        dates, prices, 10, quote=None, observed_at=now, snapshot_hash="a" * 64,
    )
    prior = HistoryPriceAnchor(day - timedelta(days=1), 12, 8)
    next_close = TomorrowCloseEvidence(
        "600013", day, dates[1], "a" * 64, Decimal(10), Decimal(10), Decimal("10.5"), False,
        Decimal(10), Decimal("10.5"),
    )
    later = D25CloseEvidence(
        "600013", day, dates[2:], "a" * 64, Decimal(10), Decimal(10),
        (Decimal(10), Decimal(10), Decimal(10), Decimal("10.4")),
    )
    owner.price_evidence.return_value = (path, FrozenSeatPrices((prior, *prices), next_close, later))
    freezes = Mock(spec=UnifiedFreezeQueries)
    services = ProfiledWebServices(
        {"v2": UnifiedWebServices(freezes, UnifiedFreezeEventStream(), lambda: {})}, "v2",
        boards=queries.read, board_history=history, history_quotes=owner,
    )
    client = CreateApp(services=services).test_client()
    for strategy in ("tomorrow", "d25"):
        url = f"/api/freezes/{strategy}/"
        assert client.get(url + "dates?profile=v8&year=2026&month=12").get_json()["dates"] == [day.isoformat()]
        response = client.get(url + f"history?profile=v8&date={day}")
        raw = response.get_json()
        assert raw["prediction_dates"] == [d.isoformat() for d in (dates[1:2] if strategy == "tomorrow" else dates[2:])]
        assert raw["frozen"] and raw["freeze_kind"] == "close_fallback" and raw["scoring_profile"] == "v8"
        row = raw["items"][0]
        assert row["anchor_quote"]["price"] == 10.0 and row[strategy + "_outcome"] == "hit"
        assert row["actual_return_pct"] == (5 if strategy == "tomorrow" else 1)
        assert client.get(url + "current?profile=v8").status_code == 400
    url = f"/api/freezes/tomorrow/history?profile=v6&date={day}"
    row = client.get(url).get_json()["items"][0]
    assert row["code"] == "600012" and row["anchor_quote"]["pct_change"] == 25.0
    conflict = replace(next_close, code="600012", next_raw_close=Decimal("10.49"))
    owner.price_evidence.return_value = (path, FrozenSeatPrices(prices, conflict))
    row = client.get(url).get_json()["items"][0]
    assert "tomorrow_outcome" not in row and "actual_return_pct" not in row
    suspended = replace(conflict, next_close=None, confirmed_suspended=True, next_raw_reference=None, next_raw_close=None)
    missing = FrozenClosePerformance(dates, prices[:1], 10, quote=None, observed_at=now, snapshot_hash="a" * 64)
    owner.price_evidence.return_value = (missing, FrozenSeatPrices(prices[:1], suspended))
    row = client.get(url).get_json()["items"][0]
    assert row["tomorrow_outcome"] == "miss" and "actual_return_pct" not in row
    owner.prediction_dates.side_effect = None
    owner.prediction_dates.return_value = dates[2:3]
    shifted = FrozenClosePerformance((day, *dates[2:]), prices, 10, quote=None, observed_at=now, snapshot_hash="a" * 64)
    owner.price_evidence.return_value = (shifted, FrozenSeatPrices(prices, replace(next_close, code="600012")))
    row = client.get(url).get_json()["items"][0]
    assert "tomorrow_outcome" not in row and "actual_return_pct" not in row
    owner.price_evidence.side_effect = RuntimeError("no calendar")
    unavailable = client.get(url).get_json()
    assert "history_prices_unavailable" in unavailable["read_reasons"] and unavailable["frozen"]
    assert client.get(f"/api/freezes/d25/history?profile=v6&date={day}").status_code == 404
    assert client.get("/api/freezes/long/dates?profile=v8").status_code == 400
    assert not freezes.mock_calls


def test_calendar_and_missing_sources_do_not_write_or_trigger_training(tmp_path: Path) -> None:
    now = _DAY.replace(hour=9, minute=29)
    settings = LoadRuntimeSettings(_ROOT / "config/runtime.json", offline=True)
    settings = replace(settings, data_paths=DataPaths(tmp_path))
    strategy = LoadStrategySettings(settings.strategy_config_path)
    engine = BoardEngine(settings, strategy, settings.sqlite_policy.for_medium("ssd"), lambda: now)
    assert not engine.observers("v5") and len(engine.observers("v1")) == 1
    calendar = (_DAY.date(), _DAY.date() + timedelta(days=1))

    def status() -> tuple[str, str]:
        engine.refresh_v6(lambda: calendar)
        engine.refresh_v8(lambda: calendar)
        boards = engine.queries.read(Strategy.TOMORROW)
        return boards.v6.status, boards.v8.status

    assert status() == ("preopen", "preopen")
    now = now.replace(minute=30)
    assert status() == ("v6_waiting_sources", "v8_weights_missing")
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


def test_disabled_v8_skips_worker_and_generation_but_reads_existing_history(tmp_path: Path) -> None:
    now = _DAY
    day = now.date()
    settings = LoadRuntimeSettings(_ROOT / "config/runtime.json", offline=True)
    settings = replace(settings, data_paths=DataPaths(tmp_path))
    strategy = LoadStrategySettings(settings.strategy_config_path)
    policy = settings.sqlite_policy.for_medium("ssd")
    engine = BoardEngine(settings, strategy, policy, lambda: now, v8_enabled=False)
    enabled = BoardEngine(settings, strategy, policy, lambda: now)

    def calendar():
        return (day,)

    assert "research-v8" in {worker._name for worker in enabled.workers(calendar)}
    workers = {worker._name for worker in engine.workers(calendar)}
    assert "research-v8" not in workers and "research-v6" in workers
    assert engine.observers("v1")
    engine.refresh_v6(calendar)
    engine.refresh_v8(calendar)
    boards = engine.queries.read(Strategy.TOMORROW)
    assert boards.v6.status == "v6_waiting_sources" and boards.v8.status == "v8_disabled"
    assert not engine.root.exists()

    now = now.replace(hour=16)
    anchor = V8Anchor("600013", "样本", "main", now, 1.5)
    position = V8Position("600013", "C", 1, -0.2, 1.0, "new_entry", 10.0)
    targets = strategy.prediction_targets.v1
    close = V8Close("b" * 64, _DAY, (anchor,), targets.tomorrow.identity, targets.d25.identity)
    saved = V8Result(day, now, now, "a" * 64, None, V8Basket((position,), (), 1000), close)
    records = BoardRecords(engine.root)
    records.publish_v8(saved)
    engine.refresh_v6(calendar)
    engine.refresh_v8(calendar)
    for scope in (Strategy.TOMORROW, Strategy.D25):
        assert engine.queries.read(scope).v8.status == "v8_disabled"
        assert engine.history.dates("v8", scope) == (day,)
    assert records.read_v8(day) == saved


def test_invalid_v6_config_blocks_only_new_fusion(tmp_path: Path) -> None:
    now = _DAY.replace(hour=16)
    settings = LoadRuntimeSettings(_ROOT / "config/runtime.json", offline=True)
    settings = replace(settings, data_paths=DataPaths(tmp_path / "data"), config_path=tmp_path / "runtime.json")
    strategy = LoadStrategySettings(settings.strategy_config_path)
    engine = BoardEngine(settings, strategy, settings.sqlite_policy.for_medium("ssd"), lambda: now)
    assert engine.observers("v1") and not engine.observers("v2")
    engine.refresh_v6(lambda: (now.date(),))
    engine.refresh_v8(lambda: (now.date(),))
    boards = engine.queries.read(Strategy.TOMORROW)
    assert boards.v6.status == "v6_weights_invalid" and boards.v8.status == "v8_weights_missing"
    assert not tuple(tmp_path.iterdir())


@pytest.mark.parametrize("isolated", [False, True])
def test_v8_reads_one_frozen_universe_and_the_same_sqlite_window(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, isolated: bool,
) -> None:
    now = _DAY.replace(hour=17)
    day = now.date()
    calendar = tuple(
        day - timedelta(days=i) for i in reversed(range(105)) if (day - timedelta(days=i)).weekday() < 5
    )
    settings = LoadRuntimeSettings(_ROOT / "config/runtime.json", offline=True)
    settings = replace(settings, data_paths=DataPaths(tmp_path / "data"))
    strategy = LoadStrategySettings(settings.strategy_config_path)
    policy = settings.sqlite_policy.for_medium("ssd")
    root = tmp_path / "isolated" if isolated else None
    engine = BoardEngine(settings, strategy, policy, lambda: now, root=root)
    database = (root or settings.data_paths.history) / "daily_factors.sqlite3"
    assert engine.factors_path == database and engine.sqlite_policy is policy
    assert not tuple(tmp_path.iterdir())
    weights = tmp_path / "weights.pt"
    weights.touch()
    industries = (("600012", "C"), ("600013", "D"))
    eligibility = Mock(return_value=industries)
    monkeypatch.setattr(V6SourceReader, "eligible_industries", eligibility)
    with pytest.raises(ValueError, match="v8_panel_missing"):
        engine.compare_v8_panel(calendar, weights=weights)
    assert not database.exists() and not engine.root.exists()
    database.parent.mkdir(parents=True)
    database.touch()
    with pytest.raises(ValueError, match="v8_window_incomplete"):
        engine.compare_v8_panel(calendar[-(V8_WINDOW - 1):], weights=weights)
    preflight = Mock()
    monkeypatch.setattr("trader.recommendation.infra.derived_boards.RequireV8Batches", preflight)
    eligibility.assert_not_called()

    observed = now - timedelta(minutes=5)
    row = V8DailyRow(
        day, "600012", 10.0, 10.1, 9.9, 10.0, 10.0, 0.0, 200.0, 200.0, 10.0, 1.0, 2.0, 1.5,
        12.0, 2.0, 3.0, -1.0, 2.0, 5.0, 1.0, "C", 1000.0, observed,
    )
    receipt = V8PanelReceipt(day, observed, "a" * 64, 1)
    read = Mock(return_value=(receipt, (row,)))
    inference = Mock(return_value=V8Basket((), (), 1000))
    monkeypatch.setattr("trader.recommendation.infra.v8_panel.ReadV8DailyPanel", read)
    monkeypatch.setattr("trader.recommendation.infra.derived_boards.RunV8Inference", inference)
    result = engine.compare_v8_panel(calendar, weights=weights)
    assert preflight.call_args.args[1:] == (calendar[-V8_WINDOW:], now)
    eligibility.assert_called_once_with(strategy.prediction_targets.v1.tomorrow, day, as_of=now)
    read.assert_called_once_with(
        settings.data_paths.history, factors_path=database, sqlite_policy=policy,
        trade_dates=calendar[-V8_WINDOW:], as_of=now, industries=industries,
    )
    assert (result.source_hash, result.observed_at, result.generated_at) == (receipt.source_hash, observed, now)
    model_path, bars, signal, eligible, previous = inference.call_args.args
    assert (model_path, signal, eligible, previous) == (weights, day, frozenset(("600012", "600013")), ())
    assert (bars[0].net_mf_amount, bars[0].float_market_cap, bars[0].industry) == (-1.0, 1000.0, "C")
    assert not (engine.root / "v8").exists()
    read.return_value = (replace(receipt, observed_at=now + timedelta(seconds=1)), (row,))
    with pytest.raises(ValueError, match="v8_panel_not_visible"):
        engine.compare_v8_panel(calendar, weights=weights)
    inference.assert_called_once()
    assert not (engine.root / "v8").exists()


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
