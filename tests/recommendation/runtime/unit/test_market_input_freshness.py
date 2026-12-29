from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest

from tests.helpers.recommendation.configuration import SyntheticBoardCodes
from tests.helpers.recommendation.cycle_fixture import BuildCycleFixture
from tests.helpers.recommendation.pipeline_helpers import ObservedMarketBatch
from tests.helpers.recommendation.publication.freeze_identity import BuildScoredFreeze
from tests.helpers.recommendation.runtime.input_runtime import (
    CycleRequestFixture,
    FreezeDependencies,
    MarketFixture,
    PrimeScoringCache,
    TEST_NOW,
)
from trader.recommendation.application.pipeline.data_source.input_assembly import FreezeObservedAt, MergeOverlayQuote
from trader.recommendation.application.ports.runtime import (
    DataRefreshUnavailableError,
    FreezeUnavailableError,
    PipelineTaskRequest,
)
from trader.recommendation.application.runtime.cadence import PipelineTask
from trader.recommendation.application.runtime.schedule import SHANGHAI
from trader.recommendation.domain.market.models import Board, Evidence
from trader.recommendation.domain.publication.freeze_identity import FreezeOverlay
from trader.recommendation.domain.publication.models import Strategy

pytestmark = [pytest.mark.slow_runtime]


def test_overlay_quote_normalizes_aware_utc_supplier_time(application_feature_factory) -> None:
    feature = application_feature_factory("600001", TEST_NOW)
    feature = replace(feature, quote=replace(feature.quote, source_time=TEST_NOW.astimezone(timezone.utc)))
    quotes = {}

    assert MergeOverlayQuote(quotes, feature, TEST_NOW)
    assert quotes["600001"].source_time.tzinfo == SHANGHAI


def test_generated_evidence_refresh_reuses_scoring_but_current_time_still_expires_quotes(
    application_feature_factory,
) -> None:
    observed_at = TEST_NOW
    now = [observed_at]
    feature = application_feature_factory("600001", observed_at)
    generated = Evidence("structured:600001:2026-08-12", "structured_point_in_time", "摘要", "fixture", observed_at)
    feature = replace(feature, quote=replace(feature.quote, board=Board.MAIN), evidence=(generated,))
    market = MarketFixture((feature,))
    adapter = BuildCycleFixture(
        market,
        config_version="test-config",
        freeze_build=FreezeDependencies(now=lambda: now[0]),
    )
    PrimeScoringCache(adapter, observed_at)
    first_epoch = adapter.market_inputs.scoring_epoch()
    first_request = CycleRequestFixture(observed_at, phase="afternoon")
    adapter.market_inputs.refresh(first_request)
    assert adapter.freezes.build_local(first_request).items
    reads = len(market.candidate_reads)
    now[0] = observed_at + timedelta(seconds=1)
    market._features = (
        replace(
            feature,
            observed_at=now[0],
            quote=replace(feature.quote, received_time=now[0]),
            evidence=(replace(generated, published_at=now[0], received_at=now[0]),),
        ),
    )
    refreshed = adapter.market_inputs.refresh_task(PipelineTaskRequest(PipelineTask.FULL_MARKET, now[0]))
    assert not refreshed.changed
    adapter.market_inputs.refresh_task(PipelineTaskRequest(PipelineTask.CANDIDATE_QUOTES, now[0]))
    assert adapter.market_inputs.scoring_epoch() == first_epoch
    request = CycleRequestFixture(now[0], phase="afternoon")
    adapter.market_inputs.refresh(request)
    assert adapter.freezes.build_local(request).items
    assert len(market.candidate_reads) == reads
    assert market.market_fetch_count == market.candidate_quote_refresh_count == 2
    now[0] = observed_at + timedelta(seconds=31)
    expired = CycleRequestFixture(now[0], phase="afternoon")
    adapter.market_inputs.refresh(expired)
    with pytest.raises(FreezeUnavailableError, match="transient_invalid_empty"):
        adapter.freezes.build_local(expired)
    assert len(market.candidate_reads) == reads


def test_refresh_outcome_normalizes_later_utc_completion_to_shanghai(
    application_feature_factory,
) -> None:
    observed_at = datetime(2026, 8, 12, 10, 0, tzinfo=SHANGHAI)
    completed_at = (observed_at + timedelta(seconds=3)).astimezone(timezone.utc)
    feature = application_feature_factory("600001", observed_at)
    feature = replace(
        feature,
        observed_at=completed_at,
        quote=replace(
            feature.quote,
            board=Board.MAIN,
            received_time=completed_at,
        ),
    )
    adapter = BuildCycleFixture(
        MarketFixture((feature,)),
        config_version="test-config",
        freeze_build=FreezeDependencies(),
    )

    outcome = adapter.market_inputs.refresh_task(PipelineTaskRequest(PipelineTask.CLOSE_QUOTES, observed_at))

    assert outcome.completed_at == completed_at.astimezone(SHANGHAI)
    assert outcome.completed_at.tzinfo is SHANGHAI


@pytest.mark.parametrize("minute", (0, 4))
def test_production_adapter_accepts_same_day_closing_quote(application_feature_factory, minute) -> None:
    observed_at = datetime(2026, 8, 12, 15, 5, tzinfo=SHANGHAI)
    feature = application_feature_factory("600001", observed_at.replace(minute=minute))
    closing = replace(feature, quote=replace(feature.quote, board=Board.MAIN))
    adapter = BuildCycleFixture(
        MarketFixture((closing,)),
        config_version="test-config",
        freeze_build=FreezeDependencies(),
    )
    request = CycleRequestFixture(observed_at)
    PrimeScoringCache(adapter, observed_at)
    adapter.market_inputs.refresh(request)

    result = adapter.freezes.build_local(request)

    assert tuple(item.code for item in result.items) == ("600001",)


def test_pending_empty_population_reports_stale_quotes_without_counting_them_as_rejections(
    application_feature_factory,
) -> None:
    observed_at = datetime(2026, 8, 12, 10, 0, tzinfo=SHANGHAI)
    source = application_feature_factory("600001", observed_at)
    stale = replace(source, quote=replace(source.quote, source_time=observed_at - timedelta(minutes=2)))
    adapter = BuildCycleFixture(MarketFixture((stale,)), config_version="test-config", freeze_build=FreezeDependencies())
    for task in (PipelineTask.FULL_MARKET, PipelineTask.CANDIDATE_QUOTES):
        adapter.market_inputs.refresh_task(PipelineTaskRequest(task, observed_at))
        for status in adapter.market_inputs.input_quality_status():
            assert status.primary_blocker == "stale_quote"
            assert status.refresh_pending_count == 1
            assert status.data_pending_count == 0
            assert status.population_rejected_count == status.candidate_rejected_count == 0
            assert dict(status.population_filter_reason_counts)["stale_quote"] == 1
            assert status.publishable is False


def test_production_adapter_rejects_vendor_future_time_without_local_observation_support(
    application_feature_factory,
) -> None:
    observed_at = datetime(2026, 8, 12, 13, 5, tzinfo=SHANGHAI)
    received_at = observed_at + timedelta(seconds=2)
    feature = application_feature_factory("600001", received_at)
    feature = replace(
        feature,
        quote=replace(
            feature.quote,
            board=Board.MAIN,
            source_time=received_at + timedelta(seconds=1),
            received_time=received_at,
            data_version="vendor-future",
        ),
        observed_at=received_at,
    )
    adapter = BuildCycleFixture(
        MarketFixture((feature,)),
        config_version="test-config",
        freeze_build=FreezeDependencies(),
    )
    request = CycleRequestFixture(observed_at, strategy=Strategy.TOMORROW, phase="afternoon")
    frozen_at = observed_at - timedelta(minutes=1)
    source = BuildScoredFreeze(Strategy.D25)
    frozen_quote = source.items[0].quote
    assert frozen_quote is not None
    frozen_quote = replace(frozen_quote, source_time=frozen_at)
    frozen = replace(
        source,
        trade_date=observed_at.date(),
        observed_at=frozen_at,
        items=(replace(source.items[0], quote=frozen_quote),),
    )
    previous = FreezeOverlay(
        frozen.strategy, frozen.trade_date, frozen.version, frozen.observed_at, (frozen_quote,), sequence=1
    )

    PrimeScoringCache(adapter, observed_at)
    adapter.market_inputs.refresh(request)

    assert adapter.freezes.refreshed_overlay(frozen, request, previous) is None


@pytest.mark.parametrize("quote_age", [0, 31])
def test_candidate_refresh_keeps_population_watermark_but_checks_raw_quote_age(
    application_feature_factory,
    quote_age: int,
) -> None:
    observed_at = datetime(2026, 8, 12, 10, 0, tzinfo=SHANGHAI)
    refresh_at = observed_at + timedelta(seconds=45)
    features = tuple(application_feature_factory(code, observed_at) for code in SyntheticBoardCodes(121))

    class LaterQuotesMarket(MarketFixture):
        def refresh_candidate_quotes(self, codes, observed_at, *, force=False, deadline=None, round_inputs=None):
            return tuple(
                replace(
                    feature,
                    observed_at=observed_at,
                    quote=replace(
                        feature.quote,
                        source_time=observed_at - timedelta(seconds=quote_age),
                        received_time=observed_at,
                    ),
                )
                for feature in super().refresh_candidate_quotes(codes, observed_at, force=force, deadline=deadline)
            )

    market = LaterQuotesMarket(features)
    adapter = BuildCycleFixture(
        market,
        config_version="test-config",
        freeze_build=FreezeDependencies(now=lambda: refresh_at),
    )
    adapter.market_inputs.refresh_task(PipelineTaskRequest(PipelineTask.FULL_MARKET, observed_at))
    original = adapter.market_inputs._candidate_plans
    assert original is not None and original.physical_union()
    adapter.market_inputs.refresh_task(PipelineTaskRequest(PipelineTask.CANDIDATE_QUOTES, refresh_at))
    statuses = adapter.market_inputs.input_quality_status()
    assert all(
        item.pipeline.stage("market_features").output_count == (121 if quote_age == 0 else 0) for item in statuses
    )
    assert adapter.market_inputs._candidate_plans.population_evaluated_at == observed_at
    assert all("stale_quote" not in plan.population_filter_reason_counts for plan in original.plans.values())

    with pytest.raises(DataRefreshUnavailableError, match="candidate_population_trade_date_mismatch"):
        adapter.market_inputs.refresh_task(PipelineTaskRequest(PipelineTask.CANDIDATE_QUOTES, refresh_at + timedelta(days=1)))


@pytest.mark.parametrize("source_delay_seconds", [5, 20])
def test_candidate_refresh_checks_quotes_at_receipt_time_without_accepting_future_source_time(
    application_feature_factory,
    source_delay_seconds: int,
) -> None:
    requested_at = datetime(2026, 8, 12, 10, 0, tzinfo=SHANGHAI)
    received_at = requested_at + timedelta(seconds=5)
    feature = application_feature_factory("600001", requested_at)
    current_time = [requested_at]

    class LaterCandidateMarket(MarketFixture):
        def refresh_candidate_quotes(self, codes, observed_at, *, force=False, deadline=None, round_inputs=None):
            current_time[0] = received_at
            return tuple(
                replace(
                    item,
                    observed_at=received_at,
                    quote=replace(
                        item.quote,
                        source_time=requested_at + timedelta(seconds=source_delay_seconds),
                        received_time=received_at,
                    ),
                )
                for item in super().refresh_candidate_quotes(codes, observed_at, force=force, deadline=deadline)
            )

    adapter = BuildCycleFixture(
        LaterCandidateMarket((feature,)),
        config_version="test-config",
        freeze_build=FreezeDependencies(now=lambda: current_time[0]),
    )
    adapter.market_inputs.refresh_task(PipelineTaskRequest(PipelineTask.FULL_MARKET, requested_at))
    outcome = adapter.market_inputs.refresh_task(PipelineTaskRequest(PipelineTask.CANDIDATE_QUOTES, requested_at))
    statuses = adapter.market_inputs.input_quality_status()

    assert outcome.completed_at == received_at
    assert adapter.market_inputs._candidate_plans.population_evaluated_at == requested_at
    for status in statuses:
        candidate = next(stage for stage in status.stage_snapshots if stage.stage.value == "market_features")
        quality = next(stage for stage in status.stage_snapshots if stage.stage.value == "market_features")
        if source_delay_seconds == 5:
            assert candidate.output_count == 1
            assert quality.output_count == 1
            assert not any(reason.code == "future_quote" for reason in quality.reasons)
        else:
            assert candidate.output_count == 0
            assert candidate.pending_count == 1
            assert any(reason.code == "future_quote" for reason in candidate.reasons)


@pytest.mark.parametrize("refresh_age_seconds", [0, 45])
def test_slow_market_assembly_refreshes_only_quotes_that_were_fresh_when_received(
    application_feature_factory,
    refresh_age_seconds: int,
) -> None:
    received_at = datetime(2026, 8, 12, 10, 0, tzinfo=SHANGHAI)
    assembled_at = received_at + timedelta(seconds=45)
    fresh = application_feature_factory("600001", received_at)
    old = replace(
        application_feature_factory("600002", received_at),
        quote=replace(fresh.quote, code="600002", source_time=received_at - timedelta(seconds=31)),
    )
    future = replace(
        application_feature_factory("600003", received_at),
        quote=replace(fresh.quote, code="600003", source_time=received_at + timedelta(seconds=1)),
    )
    st = replace(fresh, quote=replace(fresh.quote, code="600004", is_st=True))
    current_time = [received_at]

    class SlowMarket(MarketFixture):
        def fetch_market_feature_batch(self, observed_at, *, force=False, deadline=None, round_inputs=None):
            features = self.fetch_market_features(observed_at, force=force, deadline=deadline)
            current_time[0] = assembled_at
            return ObservedMarketBatch(features, assembled_at)

        def refresh_candidate_quotes(self, codes, observed_at, *, force=False, deadline=None, round_inputs=None):
            return tuple(
                replace(
                    item,
                    observed_at=assembled_at,
                    quote=replace(
                        item.quote,
                        source_time=assembled_at - timedelta(seconds=refresh_age_seconds),
                        received_time=assembled_at,
                    ),
                )
                for item in super().refresh_candidate_quotes(codes, observed_at, force=force, deadline=deadline)
            )

    market = SlowMarket((fresh, old, future, st))
    adapter = BuildCycleFixture(
        market,
        config_version="test-config",
        freeze_build=FreezeDependencies(now=lambda: current_time[0]),
    )

    adapter.market_inputs.refresh_task(PipelineTaskRequest(PipelineTask.FULL_MARKET, received_at))
    plans = adapter.market_inputs._candidate_plans
    assert plans is not None
    assert plans.physical_union() == (fresh.quote.code,)
    assert all(plans.strategy_codes(strategy) == (fresh.quote.code,) for strategy in (Strategy.TOMORROW, Strategy.D25))
    assert fresh.quote.source_time == fresh.observed_at == received_at
    for plan in plans.plans.values():
        evaluations = {item.code: item for item in plan.evaluations}
        retained = evaluations[fresh.quote.code].features
        assert retained.quote.source_time == retained.quote.received_time == received_at
        assert retained.observed_at == received_at
        assert "stale_quote" in {reason.code for reason in evaluations[old.quote.code].filter_reasons}
        assert "future_quote" in {reason.code for reason in evaluations[future.quote.code].filter_reasons}
        assert "st_or_delisting" in {reason.code for reason in evaluations[st.quote.code].filter_reasons}

    adapter.market_inputs.refresh_task(PipelineTaskRequest(PipelineTask.CANDIDATE_QUOTES, assembled_at))

    assert market.candidate_requests == [(fresh.quote.code,)]
    for status in adapter.market_inputs.input_quality_status():
        quality = next(stage for stage in status.stage_snapshots if stage.stage.value == "market_features")
        assert quality.output_count == (1 if refresh_age_seconds == 0 else 0)
        if refresh_age_seconds:
            assert any(reason.code == "stale_quote" for reason in quality.reasons)


def test_population_completion_does_not_make_an_expired_candidate_fresh(application_feature_factory):
    completed_at = TEST_NOW + timedelta(seconds=45)
    feature = application_feature_factory("600001", TEST_NOW)

    class AssembledMarket(MarketFixture):
        def fetch_market_feature_batch(self, observed_at, *, force=False, deadline=None, round_inputs=None):
            features = self.fetch_market_features(observed_at, force=force, deadline=deadline)
            return ObservedMarketBatch(features, completed_at)

    adapter = BuildCycleFixture(
        AssembledMarket((feature,)), config_version="test-config", freeze_build=FreezeDependencies(now=lambda: completed_at),
    )
    adapter.market_inputs.refresh_task(PipelineTaskRequest(PipelineTask.FULL_MARKET, TEST_NOW))
    adapter.market_inputs.refresh_task(PipelineTaskRequest(PipelineTask.CANDIDATE_QUOTES, completed_at))
    request = CycleRequestFixture(TEST_NOW, phase="afternoon")
    adapter.market_inputs.refresh(request)
    batch = adapter.market_inputs.batch(request)

    assert batch is not None
    assert FreezeObservedAt(batch) == completed_at
    with pytest.raises(FreezeUnavailableError, match="transient_invalid_empty"):
        adapter.freezes.build_local(request)
    assert feature.quote.source_time == feature.quote.received_time == TEST_NOW
