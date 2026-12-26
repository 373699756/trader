from __future__ import annotations

from tests.helpers.shared.configuration import SQLitePolicyFixture

import json

import shutil

from dataclasses import replace


from pathlib import Path


import pytest

from tests.helpers.recommendation.publication.freeze_identity import BuildScoredFreeze

from trader.recommendation.infra.settings.loading import LoadStrategySettings

from trader.recommendation.application.pipeline.freeze_publish.draft_index import UnifiedFreezeDraftIndex

from trader.recommendation.application.pipeline.freeze_publish.freeze_coordinator import FreezeRuntimeIdentity

from trader.recommendation.application.pipeline.freeze_publish.read_only_queries import UnifiedFreezeQueries

from trader.recommendation.application.pipeline.freeze_publish.snapshot_publisher import UnifiedFreezeIndex

from trader.recommendation.domain.publication.model_use import ModelUse
from trader.recommendation.domain.publication.models import Strategy

from trader.recommendation.infra.persistence.freeze_records import SQLiteFreezeRecords
from trader.training.domain.model_quality import ModelQuality
from trader.training.domain.probability_calibration import ProbabilityCalibration

from tests.helpers.recommendation.runtime.tomorrow_freezing import (
    PROJECT_ROOT,
    TomorrowFreezeClock,
    AssertFormalCurrentAndHistory,
    TomorrowFreezeTime,
    BuildFreezeCoordinator,
    PublishFreeze,
)


@pytest.mark.parametrize("strategy", (Strategy.TOMORROW, Strategy.D25))
def test_cold_start_requires_close_fallback_without_a_formal_record(tmp_path: Path, strategy: Strategy) -> None:
    records = SQLiteFreezeRecords(tmp_path / "freeze.sqlite3", sqlite_policy=SQLitePolicyFixture())
    records.initialize()
    index = UnifiedFreezeIndex()
    clock = TomorrowFreezeClock(TomorrowFreezeTime(15, 5))
    freezer = BuildFreezeCoordinator(index, records, clock, strategy)
    assert freezer.freeze_scheduled().status == "no_eligible_freeze"
    assert records.load(strategy, clock.now().date()) is None
    current = replace(BuildScoredFreeze(strategy), observed_at=clock.now())
    result = freezer.freeze_close_fallback(
        current, recovery_path="close_rebuild", official_close_version="official-close:fixture"
    )
    assert result.status == "frozen" and result.record is not None
    assert result.record.commit_kind == "close_fallback"
    AssertFormalCurrentAndHistory(index, records, clock, result.record)


@pytest.mark.parametrize("strategy", (Strategy.TOMORROW, Strategy.D25))
@pytest.mark.parametrize("cold_read", (False, True), ids=("hot", "cold"))
def test_scheduled_close_boundary_and_formal_reads(tmp_path: Path, strategy: Strategy, cold_read: bool) -> None:
    records = SQLiteFreezeRecords((tmp_path) / "freeze.sqlite3", sqlite_policy=SQLitePolicyFixture())
    records.initialize()
    index = UnifiedFreezeIndex()
    drafts = UnifiedFreezeDraftIndex()
    clock = TomorrowFreezeClock(TomorrowFreezeTime(9, 25))
    coordinator = BuildFreezeCoordinator(index, records, clock, strategy)
    queries = UnifiedFreezeQueries(index, drafts, records, clock)
    previous_version: str | None = None
    for sequence, at in enumerate((TomorrowFreezeTime(9, 25), TomorrowFreezeTime(14, 40), TomorrowFreezeTime(14, 50), TomorrowFreezeTime(14, 59, 59)), start=1):
        clock.value = at
        base = BuildScoredFreeze(strategy, sequence=sequence)
        item = base.items[0]
        assert item.quote is not None
        current = replace(base, observed_at=at, items=(replace(item, quote=replace(item.quote, source_time=at)),))
        assert index.publish(current, expected_version=previous_version).accepted
        previous_version = current.version
        assert drafts.publish(current).accepted
        assert coordinator.freeze_scheduled().status == "before_freeze"
        assert records.load(strategy, current.trade_date) is None
        view = queries.current(strategy)
        assert view.status == "ready"
        assert view.frozen is False
        assert view.freeze_version == current.version

    clock.value = TomorrowFreezeTime(15, 0)
    missing_formal = queries.current(strategy)
    assert missing_formal.status == "not_ready"
    assert missing_formal.items == ()
    assert missing_formal.draft is None
    assert missing_formal.etag is None

    result = coordinator.freeze_scheduled()
    assert result.status == "frozen"
    assert result.record is not None
    assert result.record.commit_kind == "scheduled"
    assert result.record.committed_at == TomorrowFreezeTime(15, 0)
    assert result.record.freeze.is_formal is True
    assert result.record.freeze.content_hash != current.content_hash
    if cold_read:
        records = SQLiteFreezeRecords((tmp_path) / "freeze.sqlite3", sqlite_policy=SQLitePolicyFixture())
        index = UnifiedFreezeIndex()
        coordinator = BuildFreezeCoordinator(index, records, clock, strategy)
        assert UnifiedFreezeQueries(index, drafts, records, clock).current(strategy).status == "not_ready"
        restored = coordinator.restore(current.trade_date)
        assert restored.status == "already_frozen"
        assert restored.record == result.record
    AssertFormalCurrentAndHistory(index, records, clock, result.record)

    late = replace(current, sequence=99, observed_at=TomorrowFreezeTime(15, 5), degraded_reasons=("late_result",))
    assert not index.publish(late, expected_version=current.version).accepted
    assert coordinator.freeze_scheduled().record == result.record
    assert (
        coordinator.freeze_close_fallback(
            late, recovery_path="close_rebuild", official_close_version="official-close:20260811"
        ).record
        == result.record
    )
    assert records.load(strategy, current.trade_date) == result.record


@pytest.mark.parametrize("strategy", (Strategy.TOMORROW, Strategy.D25))
@pytest.mark.parametrize("cold_start", (False, True), ids=("hot-current", "cold-rebuild"))
@pytest.mark.parametrize("recovery_minute", (0, 5), ids=("at-close", "after-close"))
def test_close_fallback_admission_and_recovered_formal_reads(
    tmp_path: Path, strategy: Strategy, cold_start: bool, recovery_minute: int
) -> None:
    records = SQLiteFreezeRecords((tmp_path) / "freeze.sqlite3", sqlite_policy=SQLitePolicyFixture())
    records.initialize()
    index = UnifiedFreezeIndex()
    current = replace(BuildScoredFreeze(strategy), observed_at=TomorrowFreezeTime(14, 59, 59))
    if not cold_start:
        PublishFreeze(index, current)
    clock = TomorrowFreezeClock(TomorrowFreezeTime(14, 59, 59))
    coordinator = BuildFreezeCoordinator(index, records, clock, strategy)
    recovery_path = "close_rebuild" if cold_start else "current"
    before = coordinator.freeze_close_fallback(
        current, recovery_path=recovery_path, official_close_version="official-close:20260811"
    )
    assert before.status == "before_close_recovery"
    assert records.load(strategy, current.trade_date) is None

    clock.value = TomorrowFreezeTime(15, recovery_minute)
    invalid = coordinator.freeze_close_fallback(
        current, recovery_path=recovery_path, official_close_version="candidate-initial"
    )
    assert invalid.status == "invalid_official_close"
    assert records.load(strategy, current.trade_date) is None
    result = coordinator.freeze_close_fallback(
        current, recovery_path=recovery_path, official_close_version="official-close:20260811"
    )
    assert result.status == "frozen"
    assert result.record is not None
    assert result.record.commit_kind == "close_fallback"
    assert result.record.committed_at == clock.now()
    assert dict(result.record.freeze.input_versions)["official_close"] == "official-close:20260811"
    AssertFormalCurrentAndHistory(index, records, clock, result.record)

    records = SQLiteFreezeRecords((tmp_path) / "freeze.sqlite3", sqlite_policy=SQLitePolicyFixture())
    restored = UnifiedFreezeIndex()
    coordinator = BuildFreezeCoordinator(restored, records, clock, strategy)
    duplicate = coordinator.freeze_close_fallback(
        replace(current, sequence=99, observed_at=clock.value, degraded_reasons=("late_result",)),
        recovery_path="close_rebuild",
        official_close_version="official-close:20260811-later",
    )
    assert duplicate.status == "already_frozen"
    assert duplicate.record == result.record
    AssertFormalCurrentAndHistory(restored, records, clock, result.record)


def test_late_generation_requires_fallback_and_failed_write_retries_with_actual_time(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    close = TomorrowFreezeTime(15, 0)
    clock = TomorrowFreezeClock(close)
    records = SQLiteFreezeRecords(tmp_path / "freeze.sqlite3", sqlite_policy=SQLitePolicyFixture())
    records.initialize()
    index = UnifiedFreezeIndex()
    coordinator = BuildFreezeCoordinator(index, records, clock)
    quality = ModelQuality(
        TomorrowFreezeTime(9, 0),
        close.date(),
        close.date(),
        ProbabilityCalibration("fitted", 1.0, 0.0, 1.0, 200, 40, 0.2, False),
        close.date(),
        close.date(),
        200,
        0.14,
        0.16,
        True,
    )
    model = ModelUse(
        "a" * 64,
        quality,
        TomorrowFreezeTime(15, 1),
        TomorrowFreezeTime(9, 30),
        close,
        (),
    )
    current = replace(
        BuildScoredFreeze(), observed_at=close, input_versions=(("score_model", model.model_hash),), model_use=model,
    )
    PublishFreeze(index, current)
    assert coordinator.freeze_scheduled().status == "no_eligible_freeze"
    assert coordinator.freeze_close_fallback(
        current, recovery_path="current", official_close_version="official-close:fixture",
    ).status == "invalid_official_close"
    assert not index.is_sealed(Strategy.TOMORROW, close.date())

    def unavailable(_record: object) -> None:
        raise OSError("controlled_write_failure")

    clock.value = model.generated_at
    with monkeypatch.context() as patch:
        patch.setattr(records, "commit", unavailable)
        assert coordinator.freeze_close_fallback(
            current, recovery_path="current", official_close_version="official-close:fixture",
        ).status == "persistence_failed"
    clock.value = TomorrowFreezeTime(15, 2)
    assert coordinator.freeze_scheduled().status == "no_eligible_freeze"
    result = coordinator.freeze_close_fallback(
        current, recovery_path="current", official_close_version="official-close:fixture",
    )
    assert result.status == "frozen" and result.record is not None
    assert result.record.freeze.observed_at == close
    assert result.record.freeze.model_use == model
    assert result.record.committed_at == clock.now()
    assert result.record.commit_kind == "close_fallback"
    clock.value = TomorrowFreezeTime(15, 3)
    duplicate = coordinator.freeze_close_fallback(
        current, recovery_path="current", official_close_version="official-close:fixture",
    )
    assert duplicate.status == "already_frozen" and duplicate.record == result.record


def test_weight_configuration_hash_participates_in_freeze_runtime_identity(tmp_path: Path) -> None:
    strategy_path = PROJECT_ROOT / "config" / "strategy.json"
    baseline = LoadStrategySettings(strategy_path)
    config_root = tmp_path / "config"
    shutil.copytree(PROJECT_ROOT / "config", config_root)
    scoring_path = config_root / "scoring.json"
    raw = json.loads(scoring_path.read_text(encoding="utf-8"))
    weights = raw["local_component_weights"]["tomorrow"]["trend"]
    weights["ma20_60_position"] -= 0.01
    weights["ma_slope"] += 0.01
    scoring_path.write_text(json.dumps(raw), encoding="utf-8")
    changed = LoadStrategySettings(config_root / "strategy.json")
    current = replace(BuildScoredFreeze(), strategy_version=baseline.strategy_version)

    baseline_identity = FreezeRuntimeIdentity(
        current.config_version,
        baseline.strategy_version,

    )
    changed_identity = replace(baseline_identity, strategy_version=changed.strategy_version)

    assert baseline.strategy_version != changed.strategy_version
    assert baseline_identity.matches(current)
    assert not changed_identity.matches(current)


def test_freeze_is_idempotent_non_overwritable_and_accepts_empty_formal_result(tmp_path: Path) -> None:
    records = SQLiteFreezeRecords((tmp_path) / "freeze.sqlite3", sqlite_policy=SQLitePolicyFixture())
    records.initialize()
    index = UnifiedFreezeIndex()
    empty = replace(BuildScoredFreeze(), observed_at=TomorrowFreezeTime(14, 59, 50), items=())
    PublishFreeze(index, empty)
    clock = TomorrowFreezeClock(TomorrowFreezeTime(15, 0))
    coordinator = BuildFreezeCoordinator(index, records, clock)

    first = coordinator.freeze_scheduled()
    second = coordinator.freeze_scheduled()

    assert first.status == "frozen"
    assert first.record is not None and first.record.freeze.items == ()
    assert second.status == "already_frozen"
    assert second.version == first.version
    late = replace(empty, sequence=3, observed_at=TomorrowFreezeTime(15, 0, 1))
    assert index.publish(late, expected_version=empty.version).reason == "freeze_sealed"


def test_close_fallback_requires_official_close_and_never_overwrites(tmp_path: Path) -> None:
    records = SQLiteFreezeRecords((tmp_path) / "freeze.sqlite3", sqlite_policy=SQLitePolicyFixture())
    records.initialize()
    index = UnifiedFreezeIndex()
    current = replace(BuildScoredFreeze(), observed_at=TomorrowFreezeTime(14, 49, 50))
    PublishFreeze(index, current)
    coordinator = BuildFreezeCoordinator(index, records, TomorrowFreezeClock(TomorrowFreezeTime(15, 0)))

    invalid = coordinator.freeze_close_fallback(
        current,
        recovery_path="current",
        official_close_version="candidate-initial",
    )
    frozen = coordinator.freeze_close_fallback(
        current,
        recovery_path="current",
        official_close_version="official-close:20260811",
    )
    duplicate = coordinator.freeze_close_fallback(
        current,
        recovery_path="current",
        official_close_version="official-close:20260811",
    )

    assert invalid.status == "invalid_official_close"
    assert frozen.status == "frozen"
    assert frozen.record is not None
    assert frozen.record.freeze.degraded_reasons == (
        "close_fallback",
        "local_only",
        "official_close",
    )
    assert dict(frozen.record.freeze.input_versions)["official_close"] == "official-close:20260811"
    assert duplicate.status == "already_frozen"


def test_d25_freeze_and_close_recovery_use_d25_path(tmp_path: Path) -> None:
    records = SQLiteFreezeRecords((tmp_path) / "freeze.sqlite3", sqlite_policy=SQLitePolicyFixture())
    records.initialize()
    index = UnifiedFreezeIndex()
    current = replace(
        BuildScoredFreeze(Strategy.D25),
        observed_at=TomorrowFreezeTime(14, 59, 35),
    )
    PublishFreeze(index, current)

    clock = TomorrowFreezeClock(TomorrowFreezeTime(15, 0))
    coordinator = BuildFreezeCoordinator(index, records, clock, strategy=Strategy.D25)
    result = coordinator.freeze_scheduled()

    assert result.status == "frozen"
    assert result.record is not None
    assert result.record.freeze.strategy is Strategy.D25
    restored = UnifiedFreezeIndex()
    assert (
        BuildFreezeCoordinator(restored, records, clock, strategy=Strategy.D25).restore(TomorrowFreezeTime(15, 0).date()).status
        == "already_frozen"
    )


def test_d25_freeze_close_fallback_persists_d25_formal_record(tmp_path: Path) -> None:
    records = SQLiteFreezeRecords((tmp_path) / "freeze.sqlite3", sqlite_policy=SQLitePolicyFixture())
    records.initialize()
    index = UnifiedFreezeIndex()
    current = replace(
        BuildScoredFreeze(Strategy.D25),
        observed_at=TomorrowFreezeTime(14, 49, 50),
        sequence=2,
    )
    PublishFreeze(index, current)
    coordinator = BuildFreezeCoordinator(index, records, TomorrowFreezeClock(TomorrowFreezeTime(15, 0, 1)), strategy=Strategy.D25)

    first = coordinator.freeze_close_fallback(
        current,
        recovery_path="current",
        official_close_version="official-close:20260811",
    )
    duplicate = coordinator.freeze_close_fallback(
        current,
        recovery_path="current",
        official_close_version="official-close:20260811",
    )

    assert first.status == "frozen"
    assert first.record is not None
    assert first.record.freeze.strategy is Strategy.D25
    assert dict(first.record.freeze.input_versions)["official_close"] == "official-close:20260811"
    assert duplicate.status == "already_frozen"


def test_d25_empty_formal_and_tomorrow_formal_are_isolated_by_strategy(tmp_path: Path) -> None:
    records = SQLiteFreezeRecords((tmp_path) / "freeze.sqlite3", sqlite_policy=SQLitePolicyFixture())
    records.initialize()
    index = UnifiedFreezeIndex()
    tomorrow = replace(BuildScoredFreeze(Strategy.TOMORROW), observed_at=TomorrowFreezeTime(14, 59, 50))
    d25 = replace(BuildScoredFreeze(Strategy.D25), observed_at=TomorrowFreezeTime(14, 59, 49), items=())
    PublishFreeze(index, tomorrow)
    PublishFreeze(index, d25)
    clock = TomorrowFreezeClock(TomorrowFreezeTime(15, 0))

    tomorrow_result = BuildFreezeCoordinator(index, records, clock, Strategy.TOMORROW).freeze_scheduled()
    d25_result = BuildFreezeCoordinator(index, records, clock, Strategy.D25).freeze_scheduled()

    assert tomorrow_result.status == "frozen"
    assert d25_result.status == "frozen"
    assert d25_result.record is not None and d25_result.record.freeze.items == ()
    assert records.load(Strategy.TOMORROW, d25.trade_date) == tomorrow_result.record
    assert records.load(Strategy.D25, d25.trade_date) == d25_result.record


@pytest.mark.parametrize("strategy", (Strategy.TOMORROW, Strategy.D25))
def test_close_fallback_rejects_pending_scheduled_seal(tmp_path: Path, strategy: Strategy) -> None:
    records = SQLiteFreezeRecords((tmp_path) / "freeze.sqlite3", sqlite_policy=SQLitePolicyFixture())
    records.initialize()
    index = UnifiedFreezeIndex()
    current = replace(BuildScoredFreeze(strategy), observed_at=TomorrowFreezeTime(14, 49, 50))
    PublishFreeze(index, current)
    assert index.seal_for_freeze(strategy, boundary_at=TomorrowFreezeTime(15, 0)).accepted
    coordinator = BuildFreezeCoordinator(index, records, TomorrowFreezeClock(TomorrowFreezeTime(15, 0, 1)), strategy)

    result = coordinator.freeze_close_fallback(
        current,
        recovery_path="current",
        official_close_version="official-close:20260811",
    )

    assert result.status == "scheduled_freeze_pending"
    assert records.load(strategy, current.trade_date) is None


def test_close_seal_retry_requires_the_same_source_boundary_and_official_identity() -> None:
    index = UnifiedFreezeIndex()
    current = replace(BuildScoredFreeze(), observed_at=TomorrowFreezeTime(15, 0))
    PublishFreeze(index, current)
    first = index.seal_close_fallback(current, boundary_at=TomorrowFreezeTime(15, 0), official_close_version="official-close:one")
    assert first.accepted
    duplicate = index.seal_close_fallback(current, boundary_at=TomorrowFreezeTime(15, 0), official_close_version="official-close:one")
    assert duplicate.accepted and duplicate.freeze is first.freeze
    for value, boundary, official in (
        (replace(current, sequence=2), TomorrowFreezeTime(15, 0), "official-close:one"),
        (current, TomorrowFreezeTime(15, 0, 1), "official-close:one"),
        (current, TomorrowFreezeTime(15, 0), "official-close:two"),
    ):
        assert not index.seal_close_fallback(value, boundary_at=boundary, official_close_version=official).accepted
