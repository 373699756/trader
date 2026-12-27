from __future__ import annotations

import threading
from collections import OrderedDict
from concurrent.futures import Future
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal
from typing import NoReturn

import pytest

from tests.helpers.shared.market_data_cache import (
    NOW,
    BuildCachePolicy,
    BuildMarketCacheIdentity,
    CanonicalRecord,
    CanonicalState,
    CaptureRuntimeError,
    MutableClocks,
)
from trader.infra.cache import BoundedLruCache
from trader.infra.cache_contracts import BuildCacheIdentity, CacheIdentity, CacheIdentitySpec, CanonicalJsonBytes


def test_resident_projections_share_the_group_budget_with_evictable_entries():
    cache = BoundedLruCache(BuildCachePolicy(group_bytes=1200), wall_clock=lambda: NOW)
    assert cache.reserve_resident("daily_history", "company", 800)
    assert not cache.put(BuildMarketCacheIdentity("600001"), "x" * 600, data_version="input", source_time=NOW)
    assert cache.reserve_resident("daily_history", "qfq_v2", 300)
    assert not cache.reserve_resident("daily_history", "qfq_v3", 300)
    assert not cache.reserve_resident("daily_history", "company", 950)
    assert cache.status().datasets["daily_history"]["company"].estimated_bytes == 800
    assert sum(row.estimated_bytes for row in cache.status().datasets["daily_history"].values()) == 1100
    assert cache.reserve_resident("daily_history", "company", 0)
    assert cache.put(BuildMarketCacheIdentity("600001"), "content", data_version="input", source_time=NOW)


def test_canonical_json_bytes_preserves_the_frozen_wire_representation() -> None:
    payload = {
        "record": CanonicalRecord(
            measured_at=NOW,
            value=Decimal("1.20"),
            state=CanonicalState.READY,
            tags=frozenset({"secondary", "primary"}),
        ),
        "enabled": True,
    }

    assert CanonicalJsonBytes(payload) == (
        b'{"enabled":true,"record":{"measured_at":"2026-07-16T10:00:00+08:00",'
        b'"state":"ready","tags":["primary","secondary"],"value":"1.20"}}'
    )


def test_cache_identity_is_stable_and_slow_data_reuses_all_day_phase() -> None:
    first = BuildMarketCacheIdentity("600001", phase="morning_main")
    second = BuildCacheIdentity(
        CacheIdentitySpec(
            dataset="daily_history",
            source="eastmoney",
            subject_key="600001",
            request={"adjust": "qfq", "fields": ["close"], "codes": ["600001", "600002"]},
            trade_date="2026-07-16",
            phase="morning_main",
            source_contract_version="eastmoney-contract",
            config_version="runtime-current",
        )
    )

    assert first == second
    assert first.phase == "morning_main"
    assert isinstance(first.request_key, tuple)


def test_cache_identity_keeps_real_supplier_contract_and_allows_local_records() -> None:
    identity = BuildMarketCacheIdentity("600001")
    local = replace(identity, source="local", source_contract_version=None)
    assert local == replace(local)
    assert identity != replace(identity, source_contract_version="supplier-new-protocol")
    assert hash(local) == hash(replace(local))


def test_cache_identity_rejects_an_empty_supplier_contract() -> None:
    import pytest

    with pytest.raises(ValueError, match="source contract"):
        replace(BuildMarketCacheIdentity("600001"), source_contract_version="")


def test_cache_uses_monotonic_ttl_without_changing_business_source_time() -> None:
    clocks = MutableClocks()
    cache = BoundedLruCache(
        BuildCachePolicy(),
        cadence_seconds={"full_market": {"morning_main": 10.0}},
        monotonic=clocks.monotonic,
        wall_clock=clocks.wall,
    )
    identity = BuildMarketCacheIdentity("market", dataset="full_market_quotes")
    source_time = NOW - timedelta(seconds=1)
    cache.put(identity, {"rows": 1}, data_version="quotes-fixture", source_time=source_time)

    assert cache.get(identity).state == "fresh"
    clocks.advance(10.0)
    assert cache.get(identity).state == "fresh"
    clocks.advance(0.001)
    assert cache.get(identity).state == "refresh_due"
    clocks.advance(10.0)
    stale = cache.get(identity)
    assert stale.state == "stale"
    assert stale.source_time == source_time
    clocks.advance(10.0)
    assert cache.get(identity).state == "degraded"


def test_cache_never_marks_newly_inserted_but_old_source_data_as_fresh() -> None:
    clocks = MutableClocks()
    cache = BoundedLruCache(
        BuildCachePolicy(),
        cadence_seconds={"full_market": {"morning_main": 10.0}},
        monotonic=clocks.monotonic,
        wall_clock=clocks.wall,
    )
    realtime = BuildMarketCacheIdentity("market", dataset="full_market_quotes")
    history = BuildMarketCacheIdentity("600001")

    cache.put(realtime, {"rows": 1}, data_version="quotes-old", source_time=NOW - timedelta(seconds=31))
    cache.put(history, {"close": 1.0}, data_version="history-old", source_time=NOW - timedelta(seconds=121))

    assert cache.get(realtime).state == "degraded"
    assert cache.get(history).state == "degraded"


def test_cache_actionability_uses_business_source_age_without_rewriting_it() -> None:
    clocks = MutableClocks()
    cache = BoundedLruCache(BuildCachePolicy(), monotonic=clocks.monotonic, wall_clock=clocks.wall)
    identity = BuildMarketCacheIdentity("600001")
    boundary = NOW - timedelta(seconds=120)

    assert cache.is_actionable(identity, boundary) is True
    assert cache.is_actionable(identity, boundary - timedelta(microseconds=1)) is False
    assert boundary == NOW - timedelta(seconds=120)


def test_negative_cache_expires_and_does_not_create_a_zero_value() -> None:
    clocks = MutableClocks()
    cache = BoundedLruCache(BuildCachePolicy(), monotonic=clocks.monotonic, wall_clock=clocks.wall)
    identity = BuildMarketCacheIdentity("600001")

    cache.put_negative(identity, error_code="timeout")
    negative = cache.get(identity)
    assert negative.state == "negative"
    assert negative.value is None
    assert negative.error_code == "timeout"

    clocks.advance(10.0)
    assert cache.get(identity).state == "negative"
    clocks.advance(0.001)
    assert cache.get(identity) is None


def test_pure_negative_cache_byte_estimate_contains_only_the_error_category() -> None:
    cache = BoundedLruCache(BuildCachePolicy())
    identity = BuildMarketCacheIdentity("600001")

    cache.put_negative(identity, error_code="timeout")

    status = cache.status().datasets["daily_history"]["eastmoney"]
    expected = len(CanonicalJsonBytes(identity)) + len(CanonicalJsonBytes({"error_code": "timeout"}))
    assert status.estimated_bytes == expected


def test_negative_refresh_cache_preserves_value_without_reestimating_on_recovery(monkeypatch) -> None:
    clocks = MutableClocks()
    cache = BoundedLruCache(BuildCachePolicy(), monotonic=clocks.monotonic, wall_clock=clocks.wall)
    identity = BuildMarketCacheIdentity("600001")
    source_time = NOW - timedelta(seconds=30)
    cache.put(identity, {"close": 1.0}, data_version="history-current", source_time=source_time)

    cache.put_negative(identity, error_code="timeout")
    suppressed = cache.get(identity)

    assert suppressed.value == {"close": 1.0}
    assert suppressed.data_version == "history-current"
    assert suppressed.source_time == source_time
    assert suppressed.error_code == "timeout"
    assert suppressed.retry_suppressed is True

    clocks.advance(10.001)
    monkeypatch.setattr(
        cache,
        "_estimate_entry",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(AssertionError("cache hit must not reserialize")),
    )
    recovered = cache.get(identity)
    assert recovered.value == {"close": 1.0}
    assert recovered.state == "refresh_due"
    assert recovered.error_code is None
    assert recovered.retry_suppressed is False


def test_cache_lru_capacity_is_deterministic_and_observable() -> None:
    clocks = MutableClocks()
    cache = BoundedLruCache(BuildCachePolicy(capacity=2), monotonic=clocks.monotonic, wall_clock=clocks.wall)
    first, second, third = (BuildMarketCacheIdentity(code) for code in ("600001", "600002", "600003"))
    cache.put(first, {"close": 1.0}, data_version="initial", source_time=NOW)
    cache.put(second, {"close": 2.0}, data_version="revision", source_time=NOW)
    assert cache.get(first).value == {"close": 1.0}
    cache.put(third, {"close": 3.0}, data_version="incoming", source_time=NOW)

    assert cache.get(second) is None
    status = cache.status().datasets["daily_history"]["eastmoney"]
    assert status.entries == 2
    assert status.capacity == 2
    assert status.eviction == 1
    assert 0 < status.estimated_bytes <= 100_000


def test_cache_evicts_business_degraded_value_before_healthy_lru_value() -> None:
    clocks = MutableClocks()
    cache = BoundedLruCache(BuildCachePolicy(capacity=2), monotonic=clocks.monotonic, wall_clock=clocks.wall)
    degraded, healthy, incoming = (BuildMarketCacheIdentity(code) for code in ("600001", "600002", "600003"))
    cache.put(
        degraded,
        {"close": 1.0},
        data_version="degraded",
        source_time=NOW - timedelta(seconds=121),
    )
    cache.put(healthy, {"close": 2.0}, data_version="healthy", source_time=NOW)
    assert cache.get(degraded).state == "degraded"

    cache.put(incoming, {"close": 3.0}, data_version="incoming", source_time=NOW)

    assert cache.get(degraded) is None
    assert cache.get(healthy).value == {"close": 2.0}
    assert cache.get(incoming).value == {"close": 3.0}


def test_cache_rejects_out_of_order_positive_replacement() -> None:
    cache = BoundedLruCache(BuildCachePolicy())
    identity = BuildMarketCacheIdentity("600001")
    cache.put(
        identity,
        {"close": 2.0},
        data_version="a-newer-time",
        source_time=NOW,
    )

    older_time = cache.put(
        identity,
        {"close": 1.0},
        data_version="z-older-time",
        source_time=NOW - timedelta(seconds=1),
    )
    older_version = cache.put(
        identity,
        {"close": 1.5},
        data_version="0-older-version",
        source_time=NOW,
    )

    assert older_time is False
    assert older_version is False
    assert cache.get(identity).value == {"close": 2.0}
    assert cache.get(identity).data_version == "a-newer-time"


def test_cache_receipt_order_accepts_content_revisions_and_rejects_late_delivery() -> None:
    clocks = MutableClocks()
    cache = BoundedLruCache(BuildCachePolicy(), monotonic=clocks.monotonic, wall_clock=clocks.wall)
    identity = BuildMarketCacheIdentity("600001")
    assert cache.put(identity, (1,), data_version="hash:z", source_time=NOW, received_at=NOW)
    assert cache.put(identity, (2,), data_version="hash:a", source_time=NOW, received_at=NOW)
    received_at = NOW + timedelta(seconds=5)
    assert cache.put(identity, (3,), data_version="hash:0", source_time=NOW, received_at=received_at)
    cache.put_negative(identity, error_code="fixture-failure")
    clocks.advance(11)
    assert cache.get(identity).error_code is None
    assert not cache.put(identity, (1,), data_version="hash:z", source_time=NOW, received_at=NOW)
    assert not cache.put(
        identity, (0,), data_version="hash:zz", source_time=NOW - timedelta(minutes=1), received_at=received_at
    )
    assert cache.get(identity).value == (3,)
    assert cache.get(identity).data_version == "hash:0"
    assert cache.get(identity).source_time == NOW


def test_cache_rejects_one_entry_larger_than_its_group_byte_limit() -> None:
    cache = BoundedLruCache(BuildCachePolicy(group_bytes=512))
    identity = BuildMarketCacheIdentity("600001")

    cached = cache.put(
        identity,
        {"payload": "x" * 1024},
        data_version="oversized",
        source_time=NOW,
    )

    assert cached is False
    status = cache.status().datasets["daily_history"]["eastmoney"]
    assert status.entries == 0
    assert status.load_error == 1


def test_cache_status_uses_insert_time_scope_counters_without_scanning_entries() -> None:
    class NoStatusScanEntries(OrderedDict[object, object]):
        def items(self) -> NoReturn:
            raise AssertionError("cache status must not scan entry payloads")

    cache = BoundedLruCache(BuildCachePolicy())
    identity = BuildMarketCacheIdentity("600001")
    cache.put(identity, {"close": 1.0}, data_version="initial", source_time=NOW)
    cache._entries = NoStatusScanEntries(cache._entries)

    status = cache.status().datasets["daily_history"]["eastmoney"]

    assert status.entries == 1
    assert status.estimated_bytes > 0


def test_cache_insert_below_capacity_does_not_scan_existing_entries() -> None:
    class NoIterationEntries(OrderedDict[object, object]):
        def __iter__(self) -> NoReturn:
            raise AssertionError("cache insert below capacity must not scan existing entries")

    cache = BoundedLruCache(BuildCachePolicy(capacity=2))
    first = BuildMarketCacheIdentity("600001")
    second = BuildMarketCacheIdentity("600002")
    cache.put(first, {"close": 1.0}, data_version="initial", source_time=NOW)
    cache._entries = NoIterationEntries(cache._entries)

    assert cache.put(second, {"close": 2.0}, data_version="revision", source_time=NOW) is True


def test_cache_single_flight_capacity_check_uses_scope_counters() -> None:
    class NoIterationInflight(dict[object, object]):
        def __iter__(self) -> NoReturn:
            raise AssertionError("single-flight admission must not scan the in-flight registry")

    cache = BoundedLruCache(BuildCachePolicy())
    cache._inflight = NoIterationInflight()

    assert cache.coalesce(BuildMarketCacheIdentity("600001"), lambda: "loaded") == "loaded"


def _signal_when_waiter_joins(cache: BoundedLruCache[str], monkeypatch: pytest.MonkeyPatch) -> threading.Event:
    joined = threading.Event()
    claim = cache._claim_inflight

    def observe_claim(identity: CacheIdentity) -> tuple[Future[str], bool]:
        future, owner = claim(identity)
        if not owner:
            joined.set()
        return future, owner

    monkeypatch.setattr(cache, "_claim_inflight", observe_claim)
    return joined


def test_cache_single_flight_coalesces_physical_load_and_cleans_index(monkeypatch: pytest.MonkeyPatch) -> None:
    cache = BoundedLruCache[str](BuildCachePolicy())
    identity = BuildMarketCacheIdentity("600001")
    joined = _signal_when_waiter_joins(cache, monkeypatch)
    release = threading.Event()
    calls = 0
    results: list[str] = []

    def load() -> str:
        nonlocal calls
        calls += 1
        assert release.wait(5)
        return "loaded"

    threads = [threading.Thread(target=lambda: results.append(cache.coalesce(identity, load))) for _ in range(2)]
    for thread in threads:
        thread.start()
    try:
        assert joined.wait(2)
    finally:
        release.set()
        for thread in threads:
            thread.join(2)

    assert all(not thread.is_alive() for thread in threads)
    assert calls == 1
    assert results == ["loaded", "loaded"]
    assert cache.inflight_count == 0


def test_cache_stop_releases_waiters_but_keeps_loader_registered_until_exit(monkeypatch: pytest.MonkeyPatch) -> None:
    cache = BoundedLruCache[str](BuildCachePolicy())
    identity = BuildMarketCacheIdentity("600001")
    joined = _signal_when_waiter_joins(cache, monkeypatch)
    started = threading.Event()
    release = threading.Event()
    errors: list[str] = []

    def load() -> str:
        started.set()
        assert release.wait(5)
        return "late"

    owner = threading.Thread(
        target=lambda: CaptureRuntimeError(errors, lambda: cache.coalesce(identity, load)),
    )
    waiter = threading.Thread(
        target=lambda: CaptureRuntimeError(errors, lambda: cache.coalesce(identity, load)),
    )
    owner.start()
    try:
        assert started.wait(2)
        waiter.start()
        assert joined.wait(2)
        assert not cache.stop(wait=False).completed
        waiter.join(2)
        assert not waiter.is_alive()
        assert errors == ["cache stopped during load"]
        assert owner.is_alive()
        assert cache.inflight_count == 1
    finally:
        release.set()
        owner.join(2)
        if waiter.ident is not None:
            waiter.join(2)

    assert not owner.is_alive()
    assert errors == ["cache stopped during load", "cache stopped during load"]
    assert cache.inflight_count == 0
    assert cache.stop(wait=False).completed


@pytest.mark.parametrize("loader_fails", (False, True))
def test_repeated_and_expired_cache_stop_do_not_claim_running_loader_completed(loader_fails):
    from trader.infra.shutdown import ShutdownDeadline

    cache = BoundedLruCache(BuildCachePolicy())
    started, release = threading.Event(), threading.Event()
    errors: list[str] = []

    def load():
        started.set()
        assert release.wait(3)
        if loader_fails:
            raise ValueError("controlled loader failure")
        return "late"

    owner = threading.Thread(target=lambda: CaptureRuntimeError(
        errors, lambda: cache.coalesce(BuildMarketCacheIdentity("600001"), load),
    ))
    owner.start()
    try:
        assert started.wait(3)
        first = cache.stop(wait=False)
        repeated = cache.stop(wait=False)
        expired = cache.stop(deadline=ShutdownDeadline.start(0))
        assert not first.completed and not repeated.completed and not expired.completed
        assert first.cancelled_count == 1 and repeated.cancelled_count == expired.cancelled_count == 0
        assert expired.timed_out
        assert cache.inflight_count == 1
    finally:
        release.set()
        owner.join(3)
    assert not owner.is_alive()
    assert errors == ["cache stopped during load"]
    assert cache.inflight_count == 0
    assert cache.stop(wait=False).completed


pytestmark = [pytest.mark.slow_supplier]
