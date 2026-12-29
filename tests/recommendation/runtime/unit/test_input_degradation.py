from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta

import pytest

from tests.helpers.recommendation.configuration import SyntheticBoardCodes
from tests.helpers.recommendation.cycle_fixture import BuildCycleFixture, CycleFixtureDependencies
from tests.helpers.recommendation.runtime.input_runtime import (
    TEST_NOW,
    CycleRequestFixture,
    FreezeDependencies,
    LongRuntimeFixture,
    MarketFixture,
    PipelineFacetCount,
    PolicyFixture,
    PrimeScoringCache,
)
from trader.recommendation.application.pipeline.freeze_publish.draft_index import UnifiedFreezeDraftIndex
from trader.recommendation.application.ports.market_data import MarketDataPendingError, MarketDataUnavailableError
from trader.recommendation.application.ports.runtime import (
    DataRefreshPendingError,
    DataRefreshUnavailableError,
    FreezeUnavailableError,
    PipelineTaskRequest,
)
from trader.recommendation.application.runtime.cadence import PipelineTask
from trader.recommendation.application.runtime.schedule import SHANGHAI
from trader.recommendation.domain.evidence.pipeline import PIPELINE_STAGES
from trader.recommendation.domain.market.history_alignment import ModelHistoryQuality
from trader.recommendation.domain.market.models import Board
from trader.recommendation.domain.publication.models import Strategy

pytestmark = [pytest.mark.slow_runtime]


def test_shared_collection_cancellation_keeps_its_type_for_preview_retry(application_feature_factory):
    from trader.recommendation.application.runtime.round_inputs import RoundInputCancelled

    class CancelledMarket(MarketFixture):
        def fetch_market_features(self, _observed_at, *, force=False, deadline=None):
            raise RoundInputCancelled("round_input_cancelled")

    adapter = BuildCycleFixture(
        CancelledMarket((application_feature_factory("600001", TEST_NOW),)),
        config_version="test-config", freeze_build=FreezeDependencies(),
    )
    with pytest.raises(RoundInputCancelled, match="round_input_cancelled"):
        adapter.market_inputs.refresh_task(PipelineTaskRequest(PipelineTask.FULL_MARKET, TEST_NOW))


def test_loading_local_history_is_pending_without_a_refresh_failure(application_feature_factory, caplog) -> None:
    class LoadingMarket(MarketFixture):
        def fetch_market_features(self, _observed_at, *, force=False, deadline=None):
            raise MarketDataPendingError("history_projection_loading")

    adapter = BuildCycleFixture(
        LoadingMarket((application_feature_factory("600001", TEST_NOW),)),
        config_version="test-config",
        freeze_build=FreezeDependencies(),
    )

    with pytest.raises(DataRefreshPendingError, match="history_projection_loading"):
        adapter.market_inputs.refresh_task(PipelineTaskRequest(PipelineTask.FULL_MARKET, TEST_NOW))
    assert not any("refresh failed" in record.getMessage() for record in caplog.records)


@pytest.mark.parametrize("reason", (
    "history_preload_deadline", "history_control_invalid", "sqlite_publication_checksum_mismatch",
    "static_reference_degraded",
))
def test_terminal_preload_failure_logs_once_until_recovery(application_feature_factory, caplog, reason) -> None:
    class FailedMarket(MarketFixture):
        failed = True

        def fetch_market_features(self, observed_at, *, force=False, deadline=None):
            if self.failed:
                raise MarketDataUnavailableError(reason)
            return super().fetch_market_features(observed_at, force=force, deadline=deadline)

    market = FailedMarket((application_feature_factory("600001", TEST_NOW),))
    adapter = BuildCycleFixture(market, config_version="test-config", freeze_build=FreezeDependencies())
    request = PipelineTaskRequest(PipelineTask.FULL_MARKET, TEST_NOW)
    for _ in range(3):
        with pytest.raises(DataRefreshUnavailableError, match=reason):
            adapter.market_inputs.refresh_task(request)
    assert sum("refresh failed" in item.getMessage() for item in caplog.records) == 1
    market.failed = False
    adapter.market_inputs.refresh_task(request)
    market.failed = True
    with pytest.raises(DataRefreshUnavailableError, match=reason):
        adapter.market_inputs.refresh_task(request)
    assert sum("refresh failed" in item.getMessage() for item in caplog.records) == 2


def test_long_refresh_rejection_is_visible_to_scheduler_recovery() -> None:
    observed_at = datetime(2026, 8, 12, 12, 15, tzinfo=SHANGHAI)
    adapter = BuildCycleFixture(
        MarketFixture(()),
        config_version="test-config",
        freeze_build=CycleFixtureDependencies(
            LongRuntimeFixture(accept=False),
            PolicyFixture(),
            UnifiedFreezeDraftIndex(),
            lambda: TEST_NOW,
        ),
    )

    with pytest.raises(DataRefreshUnavailableError, match="long_refresh_rejected"):
        adapter.market_inputs.refresh(CycleRequestFixture(observed_at, strategy=Strategy.LONG, phase="midday_recovery"))


def test_production_adapter_rejects_transient_invalid_empty_projection(
    application_feature_factory,
) -> None:
    observed_at = datetime(2026, 8, 12, 15, 5, tzinfo=SHANGHAI)
    feature = application_feature_factory("600001", observed_at.replace(hour=14, minute=59))
    stale = replace(feature, quote=replace(feature.quote, board=Board.MAIN))
    adapter = BuildCycleFixture(
        MarketFixture((stale,)),
        config_version="test-config",
        freeze_build=FreezeDependencies(),
    )
    request = CycleRequestFixture(observed_at)

    PrimeScoringCache(adapter, observed_at)
    adapter.market_inputs.refresh(request)

    with pytest.raises(FreezeUnavailableError, match="transient_invalid_empty"):
        adapter.freezes.build_local(request)


def test_primary_blocker_reports_blocked_history_and_retains_partial_stale_market(
    application_feature_factory,
) -> None:
    observed_at = datetime(2026, 8, 12, 15, 5, tzinfo=SHANGHAI)
    stale_source = application_feature_factory("600001", observed_at.replace(hour=14, minute=59))
    stale = replace(stale_source, quote=replace(stale_source.quote, board=Board.MAIN, received_time=observed_at))
    fresh_source = application_feature_factory("600002", observed_at - timedelta(seconds=1))
    history_incomplete = replace(
        fresh_source,
        quote=replace(fresh_source.quote, board=Board.MAIN),
        history_days=19,
    )
    adapter = BuildCycleFixture(
        MarketFixture((stale, history_incomplete)),
        config_version="test-config",
        freeze_build=FreezeDependencies(),
    )
    request = CycleRequestFixture(observed_at)

    PrimeScoringCache(adapter, observed_at)
    adapter.market_inputs.refresh(request)

    with pytest.raises(FreezeUnavailableError, match="transient_invalid_empty"):
        adapter.freezes.build_local(request)
    status = next(item for item in adapter.market_inputs.input_quality_status() if item.strategy is Strategy.TOMORROW)
    assert status.pipeline.stage("market_features").input_count == 1
    assert dict(status.population_filter_reason_counts)["stale_quote"] == 1
    assert status.pipeline.stage("dynamic_filter").reason_counts[0].reason == "stale_quote"
    assert status.pipeline.stage("dynamic_filter").reason_counts[0].count == 1
    assert status.pipeline.stage("dynamic_filter").state == "degraded"
    assert status.primary_blocker == "strategy_history_insufficient"


def test_primary_blocker_reports_dominant_missing_market_liquidity_history(
    application_feature_factory,
) -> None:
    observed_at = datetime(2026, 8, 12, 15, 5, tzinfo=SHANGHAI)
    features = []
    for code in ("600001", "600002"):
        feature = application_feature_factory(code, observed_at - timedelta(seconds=1))
        values = dict(feature.values)
        values.pop("amount_median_20d")
        features.append(replace(feature, values=values, history_days=19))
    adapter = BuildCycleFixture(
        MarketFixture(tuple(features)),
        config_version="test-config",
        freeze_build=FreezeDependencies(),
    )
    request = CycleRequestFixture(observed_at)

    PrimeScoringCache(adapter, observed_at)
    adapter.market_inputs.refresh(request)

    with pytest.raises(FreezeUnavailableError, match="transient_invalid_empty"):
        adapter.freezes.build_local(request)
    status = next(item for item in adapter.market_inputs.input_quality_status() if item.strategy is Strategy.TOMORROW)
    assert status.pipeline.stage("market_features").input_count == 0
    assert dict(status.population_filter_reason_counts)["missing_liquidity_history"] == 2
    assert status.primary_blocker == "missing_liquidity_history"


@pytest.mark.parametrize("suspended", (False, True))
def test_production_adapter_preserves_publishable_business_empty_projection(
    application_feature_factory, suspended,
) -> None:
    observed_at = datetime(2026, 8, 12, 14, 40, tzinfo=SHANGHAI)
    feature = application_feature_factory("600001", observed_at - timedelta(seconds=1))
    blocked = replace(feature, quote=replace(feature.quote, board=Board.MAIN, is_st=not suspended, is_suspended=suspended))
    adapter = BuildCycleFixture(
        MarketFixture((blocked,)),
        config_version="test-config",
        freeze_build=FreezeDependencies(),
    )
    request = CycleRequestFixture(observed_at, phase="afternoon")

    PrimeScoringCache(adapter, observed_at)
    adapter.market_inputs.refresh(request)
    freeze = adapter.freezes.build_local(request)

    assert freeze is not None
    assert freeze.items == ()
    assert "strategy_history_coverage_partial" not in freeze.degraded_reasons
    assert dict(freeze.selection_diagnostics.quality_counts)["strategy_history_total"] == 0


def test_full_market_acquisition_exposes_pending_funnel_without_treating_unknown_stages_as_business_zero(
    application_feature_factory,
) -> None:
    observed_at = datetime(2026, 8, 12, 10, 0, tzinfo=SHANGHAI)
    source = application_feature_factory("600001", observed_at)
    feature = replace(source, quote=replace(source.quote, board=Board.MAIN))
    ticks = iter(index / 10 for index in range(100))
    adapter = BuildCycleFixture(
        MarketFixture((feature,)),
        config_version="test-config",
        freeze_build=FreezeDependencies(monotonic=lambda: next(ticks)),
    )

    adapter.market_inputs.refresh_task(PipelineTaskRequest(PipelineTask.FULL_MARKET, observed_at))

    statuses = adapter.market_inputs.input_quality_status()
    assert {status.strategy for status in statuses} == {Strategy.TOMORROW, Strategy.D25}
    assert all(status.status == "not_ready" for status in statuses)
    assert all(status.primary_blocker == "candidate_quotes_pending" for status in statuses)
    assert all(status.pipeline.stage("market_features").input_count == 1 for status in statuses)
    assert all(status.pipeline.stage("market_features").output_count == 0 for status in statuses)
    assert all(status.pipeline.stage("market_features").pending_count == 1 for status in statuses)
    assert all(tuple(stage.stage for stage in status.stage_snapshots) == PIPELINE_STAGES for status in statuses)
    assert all(status.stage_snapshots[-1].stage.value == "action_publish" for status in statuses)
    assert all(tuple(stage.latency_ms for stage in status.stage_snapshots[:2]) == (11, 12) for status in statuses)
    assert all(status.stage_snapshots[0].input_batch_id == "observed-static-fixture" for status in statuses)
    assert all(status.stage_snapshots[5].latency_ms is None for status in statuses)
    assert all(
        all(
            left.output_batch_id == right.input_batch_id and left.output_count == right.input_count
            for left, right in zip(status.stage_snapshots[:8], status.stage_snapshots[1:9], strict=True)
        )
        for status in statuses
    )

    adapter.market_inputs.refresh_task(PipelineTaskRequest(PipelineTask.CANDIDATE_QUOTES, observed_at))

    assert all(status.primary_blocker == "scoring_pending" for status in adapter.market_inputs.input_quality_status())


@pytest.mark.parametrize(
    ("sessions", "failure", "reason"),
    (
        (19, None, "strategy_history_insufficient"),
        (60, "history_window_insufficient", "history_window_insufficient"),
        (60, "history_price_basis_unavailable", "history_price_basis_unavailable"),
    ),
)
def test_production_adapter_publishes_eligible_scores_with_partial_history_coverage(
    application_feature_factory, sessions, failure, reason,
) -> None:
    observed_at = datetime(2026, 8, 12, 14, 40, tzinfo=SHANGHAI)
    complete = replace(
        application_feature_factory("600001", observed_at - timedelta(seconds=1)),
        quote=replace(application_feature_factory("600001", observed_at).quote, board=Board.MAIN),
        history_days=20,
    )
    incomplete = replace(
        application_feature_factory("600002", observed_at - timedelta(seconds=1)),
        quote=replace(application_feature_factory("600002", observed_at).quote, board=Board.MAIN),
        history_days=sessions,
        model_history_quality=ModelHistoryQuality(failure),
    )
    drafts = UnifiedFreezeDraftIndex()
    adapter = BuildCycleFixture(
        MarketFixture((complete, incomplete)),
        config_version="test-config",
        freeze_build=FreezeDependencies(drafts),
    )
    request = CycleRequestFixture(observed_at, phase="afternoon")

    PrimeScoringCache(adapter, observed_at)
    adapter.market_inputs.refresh(request)

    freeze = adapter.freezes.build_local(request)

    assert freeze is not None
    assert {item.code for item in freeze.items} == {"600001"}
    assert drafts.snapshot(Strategy.TOMORROW) is None
    status = next(item for item in adapter.market_inputs.input_quality_status() if item.strategy is Strategy.TOMORROW)
    assert status.history_covered_count == 1
    assert status.history_coverage_ratio == 0.5
    assert status.strategy_history_total == 2
    assert "strategy_history_coverage_partial" in freeze.degraded_reasons
    counts = dict(freeze.selection_diagnostics.quality_counts)
    assert counts[reason] == 1
    assert counts["strategy_history_eligible"] == 1
    assert counts["strategy_history_total"] == 2
    assert status.candidate_scored_count == 1
    assert status.publishable is True
    assert status.primary_blocker != "history_coverage_incomplete"


def test_production_adapter_does_not_publish_business_empty_when_all_candidate_history_is_insufficient(
    application_feature_factory,
) -> None:
    observed_at = datetime(2026, 8, 12, 14, 40, tzinfo=SHANGHAI)
    incomplete = replace(
        application_feature_factory("600001", observed_at - timedelta(seconds=1)),
        quote=replace(application_feature_factory("600001", observed_at).quote, board=Board.MAIN),
        history_days=19,
    )
    adapter = BuildCycleFixture(
        MarketFixture((incomplete,)),
        config_version="test-config",
        freeze_build=FreezeDependencies(),
    )
    request = CycleRequestFixture(observed_at, phase="afternoon")

    PrimeScoringCache(adapter, observed_at)
    adapter.market_inputs.refresh(request)

    with pytest.raises(FreezeUnavailableError, match="transient_invalid_empty"):
        adapter.freezes.build_local(request)
    status = next(item for item in adapter.market_inputs.input_quality_status() if item.strategy is Strategy.TOMORROW)
    assert status.candidate_scored_count == 0
    assert status.status == "transient_invalid_empty"
    assert status.publishable is False
    assert status.primary_blocker == "strategy_history_insufficient"
    quality_stage = next(item for item in status.stage_snapshots if item.stage.value == "market_features")
    scoring_stage = next(item for item in status.stage_snapshots if item.stage.value == "local_score")
    assert quality_stage.input_count == status.pipeline.stage("dynamic_filter").output_count
    assert (scoring_stage.input_count, scoring_stage.output_count) == (0, 0)
    assert scoring_stage.output_count == 0


def test_production_adapter_rejects_candidate_security_identity_degradation(
    application_feature_factory,
) -> None:
    observed_at = datetime(2026, 8, 12, 14, 40, tzinfo=SHANGHAI)
    feature = application_feature_factory("600001", observed_at - timedelta(seconds=1))
    degraded = replace(
        feature,
        quote=replace(
            feature.quote,
            board=Board.MAIN,
            execution_restrictions=("missing_listing_date",),
        ),
    )
    adapter = BuildCycleFixture(
        MarketFixture((degraded,)),
        config_version="test-config",
        freeze_build=FreezeDependencies(),
    )
    request = CycleRequestFixture(observed_at, phase="afternoon")

    PrimeScoringCache(adapter, observed_at)
    adapter.market_inputs.refresh(request)

    with pytest.raises(FreezeUnavailableError, match="not_ready"):
        adapter.freezes.build_local(request)

    status = next(item for item in adapter.market_inputs.input_quality_status() if item.strategy is Strategy.TOMORROW)
    assert status.strategy is Strategy.TOMORROW
    assert status.security_master_covered_count == 0
    assert status.security_master_coverage_ratio == 0.0
    assert "security_master_coverage_incomplete" in status.degraded_reasons
    assert status.pipeline.stage("market_features").input_count == 1
    assert PipelineFacetCount(status, "market_features", "security_master") == 0
    assert status.primary_blocker == "security_master_coverage_incomplete"
    assert status.summary.quote_total_count == 1
    assert status.summary.trade_date == observed_at.date()
    assert status.summary.quote_covered_count == 1
    assert status.summary.quote_missing_count == 0
    assert status.summary.security_identity_missing_count == 1
    assert status.summary.latest_quote_source == degraded.quote.source
    assert status.summary.latest_quote_source_time == degraded.quote.source_time
    assert status.summary.highest_final_score is None


def test_production_adapter_accepts_exactly_ninety_nine_percent_history_coverage(
    application_feature_factory,
) -> None:
    observed_at = datetime(2026, 8, 12, 14, 40, tzinfo=SHANGHAI)
    features = tuple(
        replace(
            application_feature_factory(code, observed_at - timedelta(seconds=1)),
            quote=replace(
                application_feature_factory(code, observed_at).quote,
                board=Board.MAIN,
            ),
            history_days=19 if index == 0 else 60,
        )
        for index, code in enumerate(SyntheticBoardCodes(100))
    )
    adapter = BuildCycleFixture(
        MarketFixture(features),
        config_version="test-config",
        freeze_build=FreezeDependencies(),
    )
    request = CycleRequestFixture(observed_at, phase="afternoon")

    PrimeScoringCache(adapter, observed_at)
    adapter.market_inputs.refresh(request)
    freeze = adapter.freezes.build_local(request)

    assert freeze is not None
    status = next(item for item in adapter.market_inputs.input_quality_status() if item.strategy is Strategy.TOMORROW)
    assert status.history_covered_count == 99
    assert status.history_coverage_ratio == 0.99
    assert status.publishable is True
    assert status.pipeline.stage("market_features").output_count == 99
    assert status.pipeline.stage("local_data").output_count == 100
    assert status.pipeline.stage("dynamic_filter").output_count == 100
    assert status.pipeline.stage("dynamic_filter").rejected_count == 0


def test_production_adapter_rejects_partial_candidate_feature_response(
    application_feature_factory,
) -> None:
    observed_at = datetime(2026, 8, 12, 14, 40, tzinfo=SHANGHAI)
    features = tuple(
        replace(
            application_feature_factory(code, observed_at - timedelta(seconds=1)),
            quote=replace(application_feature_factory(code, observed_at).quote, board=board),
        )
        for code, board in (("600001", Board.MAIN), ("300001", Board.CHINEXT))
    )

    class PartialCandidateMarket(MarketFixture):
        def read_candidate_features(self, codes, observed_at, **options):
            return super().read_candidate_features(codes, observed_at, **options)[:1]

    adapter = BuildCycleFixture(
        PartialCandidateMarket(features),
        config_version="test-config",
        freeze_build=FreezeDependencies(),
    )
    request = CycleRequestFixture(observed_at, phase="afternoon")

    PrimeScoringCache(adapter, observed_at)
    adapter.market_inputs.refresh(request)

    with pytest.raises(FreezeUnavailableError, match="not_ready"):
        adapter.freezes.build_local(request)
    status = next(item for item in adapter.market_inputs.input_quality_status() if item.strategy is Strategy.TOMORROW)
    assert status.candidate_count == 2
    assert status.candidate_feature_count == 1
    assert status.candidate_feature_coverage_ratio == 0.5
    assert (status.history_covered_count, status.strategy_history_total) == (1, 1)
    assert status.pipeline.stage("market_features").input_count == 2
    assert PipelineFacetCount(status, "market_features", "candidate_features") == 1
    assert status.primary_blocker == "candidate_quotes_pending"
    assert status.summary.quote_total_count == 2
    assert status.summary.quote_covered_count == 1
    assert status.summary.quote_missing_count == 1
    assert "600" not in repr(status) and "300" not in repr(status)


def test_unexpected_shared_input_failure_releases_single_flight_owner(
    application_feature_factory,
) -> None:
    observed_at = datetime(2026, 8, 12, 10, 0, tzinfo=SHANGHAI)
    feature = application_feature_factory("600001", observed_at)
    feature = replace(feature, quote=replace(feature.quote, board=Board.MAIN, is_st=True))

    class RetryMarket(MarketFixture):
        def fetch_market_features(self, _observed_at, *, force=False, deadline=None):
            if self.market_fetch_count == 0:
                self.market_fetch_count += 1
                raise KeyError("unexpected implementation failure")
            return super().fetch_market_features(_observed_at, force=force, deadline=deadline)

    market = RetryMarket((feature,))
    adapter = BuildCycleFixture(
        market,
        config_version="test-config",
        freeze_build=FreezeDependencies(),
    )
    request = CycleRequestFixture(observed_at, phase="morning")

    with pytest.raises(KeyError, match="unexpected implementation failure"):
        adapter.market_inputs.refresh_task(PipelineTaskRequest(PipelineTask.FULL_MARKET, observed_at))
    PrimeScoringCache(adapter, observed_at)
    adapter.market_inputs.refresh(request)

    assert market.market_fetch_count == 2
    assert adapter.freezes.build_local(request) is not None
