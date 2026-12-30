import json
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from threading import Event

import pytest

from tests.helpers.recommendation.market.candidate_history_tail import HistoryInput
from tests.helpers.recommendation.publication.freeze_queries import NOW, BuildHistoryFreeze, FreezeQueryRecords
from trader.download.application.read_published_history import ReadPublishedHistoryUseCase
from trader.http_api.route_services import ProfiledWebServices, UnifiedWebServices
from trader.infra.settings.models import HistoryPreloadSettings
from trader.recommendation.application.history_quotes import (
    FrozenPriceSource,
    FrozenSeatPrices,
    HistoryQuoteMonth,
    HistoryQuotes,
)
from trader.recommendation.application.pipeline.freeze_publish.draft_index import UnifiedFreezeDraftIndex
from trader.recommendation.application.pipeline.freeze_publish.event_stream import UnifiedFreezeEventStream
from trader.recommendation.application.pipeline.freeze_publish.read_only_queries import UnifiedFreezeQueries
from trader.recommendation.application.pipeline.freeze_publish.snapshot_publisher import UnifiedFreezeIndex
from trader.recommendation.application.ports.freeze_records import FreezeRecordUnavailableError
from trader.recommendation.application.ports.market_data import MarketDataPendingError
from trader.recommendation.domain.market.models import MarketQuote
from trader.recommendation.domain.market.price_basis import HistoryPriceAnchor
from trader.recommendation.domain.market.quote_freshness import DEFAULT_QUOTE_SESSION_TIMES
from trader.recommendation.domain.publication.freeze_identity import CommittedFreezeRecord
from trader.recommendation.domain.publication.models import Strategy
from trader.recommendation.infra.market_data.published_history_cache import PublishedHistoryCache
from trader.recommendation.infra.market_data.shared_history_projection import SharedHistoryProjection
from trader.recommendation.infra.settings.history_quotes import LoadHistoryQuoteSettings
from trader.web import CreateApp


def _quote(now=NOW):
    return MarketQuote("600000", "浦发银行", 11, 10, 10, 11, 10, 10, None, None, None,
                       1, 100000000, None, 1000000000, "银行", "fixture", now, now, "test")


def _owner(source, clock=None, monotonic=None):
    record = CommittedFreezeRecord(BuildHistoryFreeze(), NOW.replace(hour=15), "scheduled")
    return HistoryQuotes((FreezeQueryRecords(record), FreezeQueryRecords(record)), source,
                         clock or (lambda: NOW), lambda: (NOW.date() - timedelta(days=1), NOW.date()),
                         DEFAULT_QUOTE_SESSION_TIMES, **({"monotonic": monotonic} if monotonic else {}))


@pytest.mark.parametrize("watch_first", (False, True))
def test_verified_selected_seats_precede_month_scan_only_while_watched(watch_first):
    calls = []
    record = CommittedFreezeRecord(BuildHistoryFreeze(), NOW.replace(hour=15), "scheduled")

    class Reader(FreezeQueryRecords):
        def list_dates(self, strategy, **kwargs):
            calls.append("scan")
            return super().list_dates(strategy, **kwargs)

    def source(codes, *_):
        calls.append(codes)
        return (_quote(),)

    reader = Reader(record)
    selected = reader.load_history(record.strategy, NOW.date())
    assert selected is not None
    owner = HistoryQuotes((reader,), source, lambda: NOW, lambda: (NOW.date(),), DEFAULT_QUOTE_SESSION_TIMES)
    months = (HistoryQuoteMonth(NOW.year, NOW.month),)
    if watch_first:
        owner.watch("viewer", months)
    owner.prioritize(selected)
    owner.prioritize(selected)
    if not watch_first:
        owner.refresh()
        owner.watch("viewer", months)
    assert not calls
    owner.refresh()
    assert calls == [("600000",), "scan", "scan"]
    assert owner.cached_quotes(("600000",))["600000"].price == 11
    owner.prioritize(selected)
    owner.release("viewer")
    owner.refresh()
    assert not owner.cached_quotes(("600000",))


def test_watched_closes_preserve_missing_trade_days_and_never_read_on_get():
    day = NOW.date()
    dates = tuple(day + timedelta(days=i) for i in range(5))
    now = [NOW + timedelta(days=4)]
    calls = []

    def prices(codes, signal, through, check):
        check()
        calls.append((codes, signal, through))
        return {"600000": FrozenSeatPrices((
            HistoryPriceAnchor(day, 10, 5), HistoryPriceAnchor(dates[1], 6, 6),
            HistoryPriceAnchor(dates[3], 5.4, 5.4),
        ))}

    def source(*args):
        assert owner.price_path(day, "600000", 10, now[0]).status == "incomplete"
        return ()

    records = FreezeQueryRecords(CommittedFreezeRecord(BuildHistoryFreeze(), NOW.replace(hour=15), "scheduled"))
    owner = HistoryQuotes((records, records), source, lambda: now[0], lambda: dates,
                          DEFAULT_QUOTE_SESSION_TIMES, price_source=lambda: FrozenPriceSource("history", dates[-1], prices))
    owner.watch("a", (HistoryQuoteMonth(day.year, day.month),))
    assert owner.price_path(day, "600000", 10, now[0]).status == "loading"
    owner.refresh()
    owner.refresh()
    path = owner.price_path(day, "600000", 10, now[0])
    assert path.status == "incomplete" and len(path.closes) == 4
    assert path.closes[2].gain_pct is None and path.closes[3].gain_pct == pytest.approx(8)
    assert path.high_pct == pytest.approx(20) and path.drawdown_pct == pytest.approx(-10)
    mismatch = owner.price_path(day, "600000", 11, now[0])
    assert mismatch.status == "anchor_mismatch" and mismatch.closes[0].price == 10
    assert all(point.gain_pct is None for point in mismatch.closes)
    assert calls == [(("600000",), day, dates[3])]
    now[0] = now[0].replace(hour=15)
    owner.refresh()
    assert calls[-1] == (("600000",), day, dates[4])
    owner.release("a")
    owner.refresh()
    assert owner.price_path(day, "600000", 10, now[0]).status == "loading"


def test_prioritized_price_read_already_covers_the_previous_close_for_shared_research_seats():
    source = HistoryInput(61, 0, ("600000",))
    publication = ReadPublishedHistoryUseCase(source)
    cache = PublishedHistoryCache(
        publication, outcome_history=publication, lookback_sessions=61, monotonic=lambda: 0.0,
        projection_owner=SharedHistoryProjection(publication, monotonic=lambda: 0.0, settings=HistoryPreloadSettings(300)),
    )
    cache.bind_outcome_manifest(source.current)
    days = source.current.calendar_dates[-7:]
    day = days[1]
    record = CommittedFreezeRecord(BuildHistoryFreeze(trade_date=day), datetime.combine(day, NOW.timetz()).replace(hour=15),
                                   "scheduled")
    records = FreezeQueryRecords(record)
    owner = HistoryQuotes(
        (records,), lambda *_: (), lambda: NOW, lambda: days, DEFAULT_QUOTE_SESSION_TIMES,
        price_source=cache.frozen_price_source, board_seats=lambda _: ((day, "600000"),),
    )
    owner.watch("a", (HistoryQuoteMonth(day.year, day.month),))
    owner.prioritize(records.load_history(Strategy.TOMORROW, day))
    owner.refresh()
    owner.refresh()
    assert source.reads == [("600000",)]
    _, evidence = owner.price_evidence(day, "600000", None, NOW, None)
    assert tuple(point.trade_date for point in evidence.points) == days
    assert evidence.tomorrow.next_date == days[2] and evidence.d25.dates == days[3:]
    chart = owner.price_path(day, "600000", evidence.points[1].raw_close, NOW)
    assert chart.status == "complete" and tuple(point.trade_date for point in chart.closes) == days[1:]


@pytest.mark.parametrize("expire_batch", (True, False))
def test_local_prices_retry_after_startup_and_isolate_one_bad_code(expire_batch):
    day = NOW.date()
    now = NOW.replace(hour=15)
    tick = 0.0
    readers = []
    for code in ("600000", "600001"):
        freeze = BuildHistoryFreeze()
        item = freeze.items[0]
        seat = replace(item, code=code, quote=replace(item.quote, code=code))
        readers.append(FreezeQueryRecords(CommittedFreezeRecord(replace(freeze, items=(seat,)), now, "scheduled")))
    batches = []

    def prices(codes, signal, through, check):
        nonlocal tick
        batches.append(codes)
        if len(batches) == 1:
            raise MarketDataPendingError("startup")
        if expire_batch and len(codes) > 1:
            tick += 11
            check()
        if "600001" in codes:
            raise ValueError("invalid observation")
        return {"600000": FrozenSeatPrices((HistoryPriceAnchor(signal, 10, 10),))}

    states = []

    def source(*args):
        states.append(owner.price_path(day, "600000", 10, now).status)
        return ()

    owner = HistoryQuotes(tuple(readers), source, lambda: now, lambda: (day,), DEFAULT_QUOTE_SESSION_TIMES,
                          monotonic=lambda: tick, price_source=lambda: FrozenPriceSource("history", day, prices))
    owner.watch("a", (HistoryQuoteMonth(day.year, day.month),))
    owner.refresh()
    assert states == ["loading"]
    owner.refresh()
    if expire_batch:
        assert len(batches) == 2
        owner.refresh()
    assert batches == [("600001", "600000")] * 2 + [("600001",), ("600000",)]
    assert owner.price_path(day, "600000", 10, now).status == "complete"
    assert owner.price_path(day, "600001", 10, now).status == "unavailable"


def test_price_timeout_drops_late_results_and_retries_at_refresh_interval():
    tick = [0.0]
    calls = []

    def prices(codes, signal, through, check):
        calls.extend(codes)
        if len(calls) == 1:
            tick[0] += 11
        return {codes[0]: FrozenSeatPrices((HistoryPriceAnchor(signal, 10, 10),))}

    day = NOW.date()
    now = NOW.replace(hour=15)
    records = FreezeQueryRecords(CommittedFreezeRecord(BuildHistoryFreeze(), now, "scheduled"))
    owner = HistoryQuotes((records,), lambda *_: (), lambda: now, lambda: (day,),
                          DEFAULT_QUOTE_SESSION_TIMES, monotonic=lambda: tick[0],
                          price_source=lambda: FrozenPriceSource("history", day, prices))
    owner.watch("a", (HistoryQuoteMonth(day.year, day.month),))
    owner.refresh()
    owner.refresh()
    assert calls == ["600000"]
    assert owner.price_path(day, "600000", 10, now).status == "unavailable"
    tick[0] += 60
    owner.refresh()
    assert owner.price_path(day, "600000", 10, now).status == "complete"


def test_closing_quote_requires_verified_previous_trading_day_and_keeps_daily_gaps():
    thursday, friday, monday, tuesday = dates = tuple(date(2026, 12, d) for d in (17, 18, 21, 22))
    close = datetime.combine(monday, NOW.timetz()).replace(hour=15, minute=0)
    now = close + timedelta(minutes=1)
    records = FreezeQueryRecords(CommittedFreezeRecord(
        BuildHistoryFreeze(trade_date=thursday), datetime.combine(thursday, close.timetz()), "scheduled",
    ))
    points = (HistoryPriceAnchor(thursday, 10, 5), HistoryPriceAnchor(friday, 6, 6))
    source = FrozenPriceSource("first", friday, lambda *_: {"600000": FrozenSeatPrices(points)})
    owner = HistoryQuotes((records,), lambda *_: (), lambda: now, lambda: dates,
                          DEFAULT_QUOTE_SESSION_TIMES, price_source=lambda: source)
    owner.watch("a", (HistoryQuoteMonth(2026, 12),))
    owner.refresh()
    quote = replace(_quote(close), price=6.3, previous_close=6, pct_change=5)
    path = owner.price_path(thursday, quote.code, 10, now, quote)
    assert path.quote_close.trade_date == monday
    assert path.quote_close.gain_pct == pytest.approx(26)
    assert path.status == "incomplete" and len(path.closes) == 3
    assert path.closes[-1].price is None and path.closes[-1].gain_pct is None
    assert path.high_pct == pytest.approx(20) and path.drawdown_pct == 0
    assert owner.price_path(thursday, quote.code, 10.01, now, quote).quote_close is None
    for change in (
        {"source_time": close - timedelta(seconds=1)}, {"source_time": now + timedelta(seconds=1)},
        {"source_time": datetime.combine(friday, close.timetz())}, {"source_time": close.replace(tzinfo=None)},
        {"code": "600001"}, {"is_suspended": True}, {"price": 0}, {"price": float("nan")},
        {"previous_close": None}, {"previous_close": 6.01},
    ):
        assert owner.price_path(thursday, quote.code, 10, now, replace(quote, **change)).quote_close is None
    assert owner.price_path(thursday, quote.code, 10, close - timedelta(seconds=1), quote).quote_close is None
    # No price substitution inside an already published window, or across a gap in the preceding session.
    source = replace(source, snapshot_hash="second", data_cutoff=monday)
    owner.refresh()
    assert owner.price_path(thursday, quote.code, 10, now, quote).quote_close is None
    next_quote = replace(quote, source_time=datetime.combine(tuesday, close.timetz()))
    assert owner.price_path(thursday, quote.code, 10, next_quote.source_time, next_quote).quote_close is None


def test_history_api_preserves_quote_reference_until_new_publication_replaces_it():
    friday, monday = date(2026, 12, 18), date(2026, 12, 21)
    close = datetime.combine(monday, NOW.timetz()).replace(hour=15, minute=0)
    tick = 0.0
    calls = []
    records = FreezeQueryRecords(CommittedFreezeRecord(
        BuildHistoryFreeze(trade_date=friday), datetime.combine(friday, close.timetz()), "scheduled",
    ))
    quote = replace(_quote(close), price=10.25, previous_close=10.25)

    def prices(codes, signal, through, check):
        calls.append(source.snapshot_hash)
        if len(calls) == 1:
            return {"600000": FrozenSeatPrices((HistoryPriceAnchor(friday, 10.25, 5),))}
        if len(calls) == 2:
            raise OSError("reading the new publication failed")
        pair = (HistoryPriceAnchor(friday, 10.25, 10), HistoryPriceAnchor(monday, 10.76, 10.5))
        return {"600000": FrozenSeatPrices(pair)}

    class Clock:
        def now(self):
            return close

    source = FrozenPriceSource("first", friday, prices)
    owner = HistoryQuotes((records,), lambda *_: (quote,), Clock().now, lambda: (friday, monday),
                          DEFAULT_QUOTE_SESSION_TIMES, monotonic=lambda: tick, price_source=lambda: source)
    query = UnifiedFreezeQueries(UnifiedFreezeIndex(), UnifiedFreezeDraftIndex(), records, Clock())
    query.bind_history_quotes(owner, owner.price_path)
    client = CreateApp(services=UnifiedWebServices(query, UnifiedFreezeEventStream(), lambda: {})).test_client()
    url = f"/api/freezes/tomorrow/history?date={friday}&include_summary=0"
    owner.watch("a", (HistoryQuoteMonth(2026, 12),))
    owner.refresh()
    initial = client.get(url)
    item = initial.json["items"][0]
    assert "tomorrow_outcome" not in item and "actual_return_pct" not in item
    assert item["performance"]["quote_close"] == {"date": str(monday), "price": 10.25, "gain_pct": 0}
    assert item["performance"]["closes"][1]["gain_pct"] is None
    assert client.get(url, headers={"If-None-Match": initial.headers["ETag"]}).status_code == 304
    source = replace(source, snapshot_hash="new", data_cutoff=monday)
    owner.refresh()
    retained = client.get(url, headers={"If-None-Match": initial.headers["ETag"]})
    assert retained.status_code == 200
    prior = retained.json["items"][0]["performance"]
    assert prior["retained_through"] == str(friday) and prior["quote_close"] == item["performance"]["quote_close"]
    owner.refresh()
    assert calls == ["first", "new"]
    tick = 60
    owner.refresh()
    updated = client.get(url, headers={"If-None-Match": retained.headers["ETag"]})
    assert updated.status_code == 200 and updated.json["content_hash"] == initial.json["content_hash"]
    path = updated.json["items"][0]["performance"]
    assert path["status"] == "complete" and path["quote_close"] is None and path["retained_through"] is None
    assert path["closes"][1]["gain_pct"] == pytest.approx(5)
    assert calls == ["first", "new", "new"]


def test_months_deduplicate_profiles_and_enforce_cadence_and_expiration():
    tick = [0.0]
    calls = []

    def source(codes, now, deadline, cancelled):
        calls.append(tuple(codes))
        return (_quote(),)

    owner = _owner(source, monotonic=lambda: tick[0])
    month = HistoryQuoteMonth(NOW.year, NOW.month)
    owner.watch("a", (month,))
    owner.watch("b", (month,))
    owner.refresh()
    assert calls == [("600000",)]
    owner.refresh()
    assert len(calls) == 1
    tick[0] = 60
    owner.refresh()
    assert len(calls) == 2
    tick[0] = 121
    owner.refresh()
    assert not owner.cached_quotes(("600000",))


def test_history_lease_matches_desktop_renewal_and_expires_each_viewer_independently(tmp_path):
    path = tmp_path / "history_quotes.json"
    config = {"interval_seconds": 60, "max_age_seconds": 120, "timeout_seconds": 10, "lease_seconds": 15,
              "maximum_viewers": 32}
    path.write_text(json.dumps(config), encoding="utf-8")
    with pytest.raises(ValueError, match="lease_seconds must be 120"):
        LoadHistoryQuoteSettings(path)
    path.write_text(json.dumps({**config, "lease_seconds": 120}), encoding="utf-8")
    settings = LoadHistoryQuoteSettings(path)
    tick = 0
    owner = _owner(lambda *_: (_quote(),), monotonic=lambda: tick)
    assert settings == owner.settings
    month = (HistoryQuoteMonth(NOW.year, NOW.month),)
    owner.watch("background", month)
    for tick in range(0, 151, 30):
        owner.watch("foreground", month)
        owner.refresh()
        assert owner.diagnostic() == ("", 2 if tick < 120 else 1, 1)
    owner.release("foreground")
    owner.refresh()
    assert owner.diagnostic() == ("", 0, 0)


def test_failed_month_retries_in_place_without_blocking_other_viewers_or_losing_completed_seats():
    tick = [0.0]
    july_day = NOW.date().replace(month=7, day=31)
    july, august = HistoryQuoteMonth(2026, 7), HistoryQuoteMonth(2026, 8)
    directories, reads, requests = [], [], []
    prior = BuildHistoryFreeze(trade_date=july_day)
    item = prior.items[0]
    prior = replace(prior, items=(replace(item, code="600001", quote=replace(item.quote, code="600001")),))
    july_records = FreezeQueryRecords(CommittedFreezeRecord(prior, NOW.replace(month=7, day=31, hour=15), "scheduled"))

    class Reader(FreezeQueryRecords):
        def list_dates(self, strategy, *, limit=31, year=None, month=None):
            if month == 7:
                directories.append(strategy)
                if tick[0] == 180:
                    raise FreezeRecordUnavailableError("directory unavailable")
                return july_records.list_dates(strategy, year=year, month=month)
            return super().list_dates(strategy, year=year, month=month)

        def load_history(self, strategy, trade_date):
            reads.append((trade_date, tick[0]))
            if trade_date == july_day:
                if tick[0] < 120:
                    raise FreezeRecordUnavailableError("freeze payload hash mismatch")
                return july_records.load_history(strategy, trade_date)
            return super().load_history(strategy, trade_date)

    def source(codes, now, deadline, cancelled):
        requests.append(tuple(codes))
        return tuple(replace(_quote(), code=code) for code in codes)

    records = Reader(CommittedFreezeRecord(BuildHistoryFreeze(), NOW.replace(hour=15), "scheduled"))
    owner = HistoryQuotes((records,), source, lambda: NOW, lambda: (NOW.date(),),
                          DEFAULT_QUOTE_SESSION_TIMES, monotonic=lambda: tick[0])
    owner.watch("july", (july,))
    owner.watch("august", (august,))
    for tick[0] in (0, 1, 2, 60, 61):
        owner.refresh()
        assert owner.diagnostic() == ("FreezeRecordUnavailableError", 2, 1)
    assert reads == [(july_day, 0), (NOW.date(), 0), (july_day, 60), (NOW.date(), 60)]
    assert requests == [("600000",)] * 2
    owner.watch("july", (july,))
    owner.watch("august", (august,))
    tick[0] = 120
    owner.refresh()
    assert directories == [Strategy.TOMORROW, Strategy.D25]
    assert requests[-1] == ("600000", "600001")
    assert owner.diagnostic() == ("", 2, 2)
    tick[0] = 180
    owner.refresh()
    assert owner.diagnostic() == ("FreezeRecordUnavailableError", 2, 2)
    assert requests[-1] == ("600000", "600001")
    assert owner.cached_quotes(("600001",))["600001"].price == 11
    owner.release("july")
    owner.refresh()
    assert owner.diagnostic() == ("", 1, 1)
    tick[0] = 181
    owner.watch("july", (july,))
    owner.refresh()
    assert owner.diagnostic() == ("", 1, 1)
    assert requests[-1] == ("600001",)
    tick[0] = 302
    owner.refresh()
    assert owner.diagnostic() == ("", 0, 0)


def test_replaced_month_and_released_demand_cannot_publish_old_response():
    owner = None

    def source(codes, now, deadline, cancelled):
        assert owner is not None
        owner.release("a")
        return (_quote(),)

    owner = _owner(source)
    owner.watch("a", (HistoryQuoteMonth(NOW.year, NOW.month),))
    owner.refresh()
    assert owner.cached_quotes(("600000",)) == {}
    assert owner.diagnostic() == ("", 0, 0)


def test_close_reuses_valid_quote_without_redundant_requests():
    now = [NOW.replace(hour=15, minute=1)]
    tick = [0.0]
    calls = []

    def source(codes, requested_at, deadline, cancelled):
        calls.append(tuple(codes))
        return (_quote(NOW.replace(hour=15, minute=0)),)

    owner = _owner(source, clock=lambda: now[0], monotonic=lambda: tick[0])
    owner.watch("a", (HistoryQuoteMonth(NOW.year, NOW.month),))
    owner.refresh()
    tick[0] = 61
    owner.refresh()
    assert len(calls) == 1
    assert owner.quote_status(owner.cached_quotes(("600000",))["600000"], now[0]) == "live"


@pytest.mark.parametrize(("hour", "minute"), [(11, 30), (15, 0)])
def test_fixed_session_retries_until_the_actual_snapshot_arrives(hour, minute):
    anchor = NOW.replace(hour=hour, minute=minute)
    tick = [0.0]
    before = _quote(anchor - timedelta(seconds=30))
    responses = iter((before, before, _quote(anchor)))

    def source(codes, now, deadline, cancelled):
        return (next(responses),)

    owner = _owner(source, clock=lambda: before.source_time + timedelta(seconds=tick[0]), monotonic=lambda: tick[0])
    month = HistoryQuoteMonth(NOW.year, NOW.month)
    owner.watch("a", (month,))
    owner.refresh()
    assert owner.quote_status(before, before.source_time) == "live"
    assert owner.quote_status(before, anchor) == "retained"
    tick[0] = 60
    owner.refresh()
    stale = owner.cached_quotes(("600000",))["600000"]
    assert stale == before and owner.quote_status(stale, anchor + timedelta(seconds=30)) == "retained"
    assert owner.diagnostic() == ("partial", 1, 1)
    owner.watch("a", (month,))
    tick[0] = 120
    owner.refresh()
    snapshot = owner.cached_quotes(("600000",))["600000"]
    assert snapshot.source_time == anchor
    assert owner.diagnostic() == ("", 1, 1)
    assert owner.quote_status(snapshot, anchor + timedelta(minutes=45)) == "live"
    assert owner.quote_status(before, anchor + timedelta(minutes=45)) == "retained"


def test_history_preopen_retains_yesterday_without_contacting_supplier():
    before = NOW.replace(hour=9, minute=29)
    previous_close = _quote(NOW.replace(hour=15, minute=0) - timedelta(days=1))
    owner = _owner(lambda *_: pytest.fail("supplier called before open"), clock=lambda: before)
    owner.watch("a", (HistoryQuoteMonth(NOW.year, NOW.month),))
    owner.refresh()
    assert owner.quote_status(previous_close, before.astimezone(timezone.utc)) == "retained"


def test_configured_early_stop_is_not_a_formal_close():
    sessions = replace(DEFAULT_QUOTE_SESSION_TIMES, afternoon_close=14 * 60 + 50)
    owner = HistoryQuotes((), lambda *_: (), lambda: NOW, lambda: (NOW.date(),), sessions)
    early = _quote(NOW.replace(hour=14, minute=50))
    closing = NOW.replace(hour=15, minute=0)
    assert owner.quote_status(early, closing - timedelta(seconds=1)) == "live"
    assert owner.quote_status(early, closing) == "retained"
    assert owner.quote_status(_quote(closing), closing) == "live"
    assert owner.quote_status(_quote(closing + timedelta(seconds=1)), closing) == "retained"


def test_failed_refresh_retains_quote_and_older_response_does_not_replace_it():
    tick = [0.0]
    response = [_quote()]

    def source(codes, now, deadline, cancelled):
        if not response:
            raise RuntimeError("fixture supplier failure")
        return tuple(response)

    owner = _owner(source, monotonic=lambda: tick[0])
    owner.watch("a", (HistoryQuoteMonth(NOW.year, NOW.month),))
    owner.refresh()
    response[0] = _quote(NOW - timedelta(seconds=10))
    tick[0] = 60
    owner.refresh()
    assert owner.cached_quotes(("600000",))["600000"].source_time == NOW
    assert owner.diagnostic() == ("partial", 1, 1)
    response.clear()
    tick[0] = 90
    owner.watch("a", (HistoryQuoteMonth(NOW.year, NOW.month),))
    tick[0] = 121
    with pytest.raises(RuntimeError, match="fixture supplier failure"):
        owner.refresh()
    assert owner.cached_quotes(("600000",))["600000"].price == 11
    response.append(_quote())
    tick[0] = 181
    owner.refresh()
    assert owner.diagnostic() == ("", 1, 1)


def test_nontrading_day_accepts_previous_session_close_and_worker_stops():
    closing = NOW.replace(hour=15, minute=0)
    owner = _owner(lambda codes, now, deadline, cancelled: (_quote(closing),),
                   clock=lambda: NOW + timedelta(days=1))
    owner.watch("a", (HistoryQuoteMonth(NOW.year, NOW.month),))
    owner.refresh()
    quote = owner.cached_quotes(("600000",))["600000"]
    assert quote.source_time == closing
    assert owner.quote_status(quote, NOW + timedelta(days=1)) == "live"
    owner.start()
    assert owner.stop().completed


def _history_client(owner):
    class Clock:
        def now(self):
            return NOW + timedelta(minutes=1)

    record = CommittedFreezeRecord(BuildHistoryFreeze(), NOW.replace(hour=15), "scheduled")
    query = UnifiedFreezeQueries(UnifiedFreezeIndex(), UnifiedFreezeDraftIndex(), FreezeQueryRecords(record), Clock())
    query.bind_history_quotes(owner)
    lane = UnifiedWebServices(query, UnifiedFreezeEventStream(), lambda: {})
    return CreateApp(services=ProfiledWebServices({"v2": lane}, "v2", history_quotes=owner)).test_client()


def test_history_watch_and_get_report_only_accepted_quote_coverage_until_recovery():
    tick = 0
    live = _quote(NOW + timedelta(seconds=30))
    rows = ()
    owner = _owner(lambda *_: rows, clock=lambda: NOW + timedelta(minutes=1), monotonic=lambda: tick)
    client = _history_client(owner)
    watch = "/api/freezes/history/watches/tab1"
    months = {"months": [{"year": NOW.year, "month": NOW.month}]}
    url = f"/api/freezes/tomorrow/history?profile=v2&date={NOW.date()}"
    assert client.put(watch, json=months).status_code == 202
    initial = client.get(url)
    etag = initial.headers["ETag"]
    for rows, error, status, changed in (
        ((), "partial", "missing", True),
        ((_quote(NOW - timedelta(days=1)),), "partial", "missing", False),
        ((_quote(NOW + timedelta(seconds=61)),), "partial", "missing", False),
        ((replace(live, price=float("nan")),), "partial", "missing", False),
        ((replace(live, price=True),), "partial", "missing", False),
        ((replace(live, code="600001"),), "partial", "missing", False),
        ((live,), "", "live", True),
        ((), "partial", "live", True),
        ((live,), "", "live", True),
    ):
        owner.refresh()
        diagnostic = client.put(watch, json=months)
        assert diagnostic.status_code == 202
        assert diagnostic.json["error"] == error
        assert diagnostic.json["quotes"] == int(status == "live")
        current = client.get(url, headers={"If-None-Match": etag})
        if not changed:
            assert current.status_code == 304
            current = client.get(url)
            assert current.headers["ETag"] == etag
        else:
            assert current.headers["ETag"] != etag
        assert current.status_code == 200
        etag = current.headers["ETag"]
        payload = current.json
        assert payload["read_reasons"] == (["history_quotes:partial"] if error else [])
        assert payload["content_hash"] == initial.json["content_hash"]
        assert payload["items"][0]["quote"]["status"] == status
        tick += 60


@pytest.mark.parametrize("first_batch", ("duplicate", "failed", "scope_changed"))
def test_unrelated_quotes_cannot_cover_another_months_gap(first_batch):
    tick = 0
    today = NOW.date()
    july = today.replace(month=7, day=31)
    readers = []
    for day, code in ((today, "600000"), (today, "600001"), (july, "600002")):
        freeze = BuildHistoryFreeze(trade_date=day)
        item = freeze.items[0]
        seat = replace(item, code=code, quote=replace(item.quote, code=code))
        closed = datetime.combine(day, NOW.timetz()).replace(hour=15)
        readers.append(FreezeQueryRecords(CommittedFreezeRecord(replace(freeze, items=(seat,)), closed, "scheduled")))
    requests = []

    def source(codes, *_):
        requests.append(codes)
        if len(requests) == 1:
            if first_batch == "failed":
                raise OSError("supplier unavailable")
            if first_batch == "scope_changed":
                owner.watch("july", (HistoryQuoteMonth(july.year, july.month),))
                return ()
            return (_quote(), _quote())
        if len(requests) == 2:
            return (replace(_quote(), code="600002"), replace(_quote(), code="600001"))
        return tuple(replace(_quote(), code=code) for code in codes)

    owner = HistoryQuotes(tuple(readers), source, lambda: NOW, lambda: (today,),
                          DEFAULT_QUOTE_SESSION_TIMES, monotonic=lambda: tick)
    owner.watch("current", (HistoryQuoteMonth(today.year, today.month),))
    if first_batch == "failed":
        with pytest.raises(OSError, match="supplier unavailable"):
            owner.refresh()
    else:
        owner.refresh()
    accepted = 1 if first_batch == "duplicate" else 0
    assert owner.diagnostic() == ("partial", 2 if first_batch == "scope_changed" else 1, accepted)
    tick = 10
    owner.watch("july", (HistoryQuoteMonth(july.year, july.month),))
    owner.refresh()
    assert owner.diagnostic() == ("partial", 2, accepted + 1)
    assert not owner.cached_quotes(("600001",))
    tick = 60
    owner.refresh()
    assert requests == [("600000", "600001"), ("600002",), ("600000", "600001")]
    assert owner.diagnostic() == ("", 2, 3)


def test_http_watch_returns_before_background_source_and_get_never_fetches():
    called = Event()

    def source(codes, now, deadline, cancelled):
        called.set()
        return (_quote(NOW + timedelta(seconds=30)),)

    owner = _owner(source, clock=lambda: NOW + timedelta(minutes=1))
    client = _history_client(owner)
    for year, month in ((2**31, 1), (2026, 2**31), (0, 1), (10000, 1), (2026, 0), (2026, 13)):
        invalid = client.put("/api/freezes/history/watches/tab1", json={"months": [{"year": year, "month": month}]})
        assert invalid.status_code == 400 and invalid.get_json()["error"]["code"] == "invalid_months"
        assert owner.diagnostic() == ("", 0, 0)
    response = client.put("/api/freezes/history/watches/tab1", json={"months": [{"year": NOW.year, "month": NOW.month}]})
    assert response.status_code == 202
    assert not called.is_set()
    url = f"/api/freezes/tomorrow/history?profile=v2&date={NOW.date()}"
    assert client.get(url).json["items"][0]["quote"]["status"] == "missing"
    assert not called.is_set()
    owner.refresh()
    payload = client.get(url).json
    assert payload["items"][0]["quote"]["price"] == 11
    assert payload["items"][0]["anchor_to_now_pct"] is not None
    assert client.delete("/api/freezes/history/watches/tab1").status_code == 200
    assert client.put("/api/freezes/history/watches/tab1", json={"months": [{"year": True, "month": 1}]}).status_code == 400
    for viewer in range(owner.settings.maximum_viewers):
        owner.watch(str(viewer), (HistoryQuoteMonth(NOW.year, NOW.month),))
    full = client.put("/api/freezes/history/watches/tab1", json={"months": [{"year": NOW.year, "month": NOW.month}]})
    assert full.status_code == 429 and full.get_json()["error"]["code"] == "history_watch_limit"


@pytest.mark.parametrize("month_count", (1, 2))
def test_bounded_month_scan_resumes_all_profiles_without_repeating_the_first_records(month_count):
    tick = [0.0]
    reads, calls = [], []
    record = CommittedFreezeRecord(BuildHistoryFreeze(), NOW.replace(hour=15), "scheduled")

    class Reader(FreezeQueryRecords):
        def __init__(self, profile):
            super().__init__(record)
            self.profile = profile

        def list_dates(self, strategy, *, limit=31, year=None, month=None):
            return tuple(NOW.date().replace(year=year, month=month, day=index + 1) for index in range(8))

        def load_history(self, strategy, trade_date):
            reads.append((self.profile, strategy, trade_date))
            tick[0] += 3
            return super().load_history(strategy, NOW.date())

    def source(codes, now, deadline, cancelled):
        calls.append(tuple(codes))
        assert len(reads) == 64 * month_count
        return (_quote(),)

    owner = HistoryQuotes(tuple(Reader(profile) for profile in range(4)), source,
                          lambda: NOW, lambda: (NOW.date(),), DEFAULT_QUOTE_SESSION_TIMES,
                          monotonic=lambda: tick[0])
    months = tuple(HistoryQuoteMonth(NOW.year, NOW.month - index) for index in range(month_count))
    for _ in range(40):
        owner.watch("a", months)
        owner.refresh()
        if calls:
            break
    assert len(reads) == len(set(reads)) == 64 * month_count
    assert calls == [("600000",)]
    assert owner.cached_quotes(("600000",))["600000"].price == 11


@pytest.mark.parametrize("cancel", (False, True))
def test_directory_scan_checks_deadline_and_stop_between_profiles_and_resumes(cancel):
    tick = [0.0]
    directories = []

    class Reader:
        def __init__(self, profile):
            self.profile = profile

        def list_dates(self, strategy, *, limit=31, year=None, month=None):
            directories.append((self.profile, strategy, month))
            tick[0] += 4
            if cancel:
                owner.stop(wait=False)
            return ()

    owner = HistoryQuotes(tuple(Reader(profile) for profile in range(4)), lambda *_: pytest.fail("empty month"),
                          lambda: NOW, lambda: (NOW.date(),), DEFAULT_QUOTE_SESSION_TIMES, monotonic=lambda: tick[0])
    owner.watch("tab", (HistoryQuoteMonth(NOW.year, 1), HistoryQuoteMonth(NOW.year, 2)))
    owner.refresh()
    assert len(directories) == (1 if cancel else 3)
    for _ in range(6):
        owner.refresh()
    assert len(directories) == len(set(directories)) == (1 if cancel else 16)
    if not cancel:
        assert owner.diagnostic()[0] == ""


def test_partial_month_scan_discards_released_demand_and_cancelled_scan_never_fetches():
    tick = [0.0]
    reads = []

    class Reader(FreezeQueryRecords):
        def list_dates(self, strategy, *, limit=31, year=None, month=None):
            return (NOW.date(),) * 8

        def load_history(self, strategy, trade_date):
            reads.append(trade_date)
            tick[0] += 3
            return None

    owner = HistoryQuotes((Reader(),), lambda *args: pytest.fail("no partial demand fetch"),
                          lambda: NOW, lambda: (NOW.date(),), DEFAULT_QUOTE_SESSION_TIMES,
                          monotonic=lambda: tick[0])
    owner.watch("a", (HistoryQuoteMonth(NOW.year, NOW.month),))
    owner.refresh()
    assert len(reads) == 4
    owner.release("a")
    owner.refresh()
    assert not owner._month_scans and not owner._month_seats
    assert owner.diagnostic()[0] == ""
    owner.watch("a", (HistoryQuoteMonth(NOW.year, NOW.month),))
    owner.stop(wait=False)
    owner.refresh()
    assert len(reads) == 4
