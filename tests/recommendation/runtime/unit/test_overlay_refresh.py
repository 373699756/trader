from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta

import pytest

from tests.helpers.recommendation.cycle_fixture import BuildCycleFixture
from tests.helpers.recommendation.publication.freeze_identity import BuildScoredFreeze
from tests.helpers.recommendation.runtime.input_runtime import (
    CycleRequestFixture,
    FreezeDependencies,
    MarketFixture,
    PipelineFacetCount,
    PrimeScoringCache,
)
from trader.recommendation.application.ports.runtime import DataRefreshUnavailableError, PipelineTaskRequest
from trader.recommendation.application.runtime.cadence import PipelineTask
from trader.recommendation.application.runtime.schedule import SHANGHAI
from trader.recommendation.domain.evidence.pipeline import PIPELINE_STAGE_ORDER
from trader.recommendation.domain.market.models import Board
from trader.recommendation.domain.publication.freeze_identity import FreezeOverlay
from trader.recommendation.domain.publication.models import RecommendationAction, Strategy

pytestmark = [pytest.mark.slow_runtime]


def test_production_adapter_builds_current_overlay_from_another_scored_lane_batch(
    application_feature_factory,
) -> None:
    observed_at = datetime(2026, 8, 12, 13, 5, tzinfo=SHANGHAI)
    network_completed_at = observed_at + timedelta(seconds=3)
    features = tuple(
        replace(
            application_feature_factory(code, network_completed_at),
            quote=replace(application_feature_factory(code, network_completed_at).quote, board=Board.MAIN),
        )
        for code in ("600001", "600003")
    )
    adapter = BuildCycleFixture(
        MarketFixture(features),
        config_version="test-config",
        freeze_build=FreezeDependencies(),
    )
    request = CycleRequestFixture(observed_at, strategy=Strategy.TOMORROW, phase="afternoon")
    frozen = BuildScoredFreeze(Strategy.D25)
    frozen_quote = frozen.items[0].quote
    assert frozen_quote is not None
    frozen_at = observed_at.replace(hour=11, minute=19, second=59)
    items = tuple(
        replace(
            frozen.items[0],
            code=code,
            rank=rank,
            quote=replace(
                frozen_quote,
                code=code,
                source_time=frozen_at,
                data_version=f"frozen:{code}",
            ),
        )
        for rank, code in enumerate(("600001", "600002", "600003"), start=1)
    )
    frozen = replace(
        frozen,
        trade_date=observed_at.date(),
        observed_at=frozen_at,
        items=items,
    )
    previous = FreezeOverlay(
        frozen.strategy,
        frozen.trade_date,
        frozen.version,
        frozen_at,
        tuple(item.quote for item in items if item.quote is not None),
        sequence=1,
    )

    PrimeScoringCache(adapter, observed_at)
    adapter.market_inputs.refresh(request)
    overlay = adapter.freezes.refreshed_overlay(frozen, request, previous)

    assert overlay is not None
    assert overlay.strategy is Strategy.D25
    assert overlay.parent_version == frozen.version
    assert overlay.observed_at == network_completed_at
    quotes = {quote.code: quote for quote in overlay.quotes}
    assert quotes["600001"].data_version == features[0].quote.data_version
    assert quotes["600003"].data_version == features[1].quote.data_version
    assert quotes["600002"].data_version == "frozen:600002"
    assert quotes["600002"].price == frozen_quote.price


def test_topk_overlay_batch_is_independent_from_full_market_and_scoring_cache(
    application_feature_factory,
) -> None:
    observed_at = datetime(2026, 8, 12, 15, 5, tzinfo=SHANGHAI)
    feature = application_feature_factory("600001", observed_at)
    visible_unselected_feature = application_feature_factory("600002", observed_at)
    market = MarketFixture((feature, visible_unselected_feature))
    adapter = BuildCycleFixture(
        market,
        config_version="test-config",
        freeze_build=FreezeDependencies(now=lambda: observed_at),
    )
    source = BuildScoredFreeze(Strategy.TOMORROW)
    anchor = source.items[0].quote
    assert anchor is not None
    frozen_at = observed_at.replace(hour=14, minute=50)
    frozen = replace(
        source,
        trade_date=observed_at.date(),
        observed_at=frozen_at,
        items=(
            replace(source.items[0], quote=replace(anchor, source_time=frozen_at)),
            replace(
                source.items[0],
                code="600002",
                selected=False,
                rank=0,
                selection_rank=0,
                action=RecommendationAction.UNAVAILABLE,
                quote=replace(anchor, code="600002", source_time=frozen_at),
            ),
        ),
    )
    frozen_quote = frozen.items[0].quote
    assert frozen_quote is not None
    previous = FreezeOverlay(frozen.strategy, frozen.trade_date, frozen.version, frozen_at, (frozen_quote,), sequence=1)
    request = CycleRequestFixture(observed_at, strategy=Strategy.TOMORROW, phase="quote_overlay")

    adapter.market_inputs.refresh_task(PipelineTaskRequest(PipelineTask.TOPK_QUOTES, observed_at, ("600001", "600002")))
    overlay = adapter.freezes.refreshed_overlay(frozen, request, previous)

    assert overlay is not None
    assert market.market_fetch_count == 0
    assert market.topk_quote_refresh_count == 1
    assert market.candidate_quote_refresh_count == 0
    assert market.candidate_reads == []
    assert {quote.code: quote.data_version for quote in overlay.quotes} == {
        "600001": feature.quote.data_version,
    }


def test_topk_refresh_reuses_returned_features_without_a_second_feature_read(
    application_feature_factory,
) -> None:
    observed_at = datetime(2026, 8, 12, 10, 0, tzinfo=SHANGHAI)
    feature = application_feature_factory("600001", observed_at)
    market = MarketFixture((replace(feature, quote=replace(feature.quote, board=Board.MAIN)),))
    adapter = BuildCycleFixture(
        market,
        config_version="test-config",
        freeze_build=FreezeDependencies(),
    )

    outcome = adapter.market_inputs.refresh_task(
        PipelineTaskRequest(PipelineTask.TOPK_QUOTES, observed_at, selected_codes=("600001",))
    )

    assert outcome.changed is True
    assert market.topk_quote_refresh_count == 1
    assert market.candidate_reads == []


def test_research_intent_prioritizes_published_output_before_bounded_candidates(
    application_feature_factory,
) -> None:
    observed_at = datetime(2026, 8, 12, 14, 40, tzinfo=SHANGHAI)
    features = []
    for code in ("600001", "600002"):
        feature = application_feature_factory(code, observed_at - timedelta(seconds=1))
        features.append(
            replace(
                feature,
                quote=replace(
                    feature.quote,
                    board=Board.MAIN,
                    board_source="exchange_rule",
                    board_reliability="high",
                    exchange="SSE",
                    listing_date=observed_at.date() - timedelta(days=365),
                    listing_age_sessions=240,
                    is_relisted_first_session=False,
                    is_delisting_period_first_session=False,
                    has_price_limit=True,
                    exchange_limit_pct=10.0,
                    strategy_hot_cap_pct=8.0,
                    rule_version="test-rule",
                    rule_effective_date=observed_at.date() - timedelta(days=365),
                ),
            )
        )
    market = MarketFixture(tuple(features))
    adapter = BuildCycleFixture(
        market,
        config_version="test-config",
        freeze_build=FreezeDependencies(),
    )
    request = CycleRequestFixture(observed_at, phase="afternoon")

    PrimeScoringCache(adapter, observed_at)
    adapter.market_inputs.refresh(request)
    freeze = adapter.freezes.build_local(request)

    assert freeze is not None
    diagnostics = freeze.selection_diagnostics
    assert diagnostics is not None
    status = next(item for item in adapter.market_inputs.input_quality_status() if item.strategy is Strategy.TOMORROW)
    assert freeze.pipeline is not None
    assert freeze.pipeline == status.pipeline
    assert len(freeze.pipeline.stages) == len(PIPELINE_STAGE_ORDER)
    assert PipelineFacetCount(status, "action_publish", "action_observe") == sum(
        item.action.value == "observe" for item in freeze.items
    )
    assert PipelineFacetCount(status, "action_publish", "action_executable") == sum(
        item.action.value == "executable" for item in freeze.items
    )
    intent = adapter.freezes.research_intent(freeze)
    assert intent.priority_codes == tuple(item.code for item in freeze.items)
    assert intent.candidate_codes == market.requested_codes
    next_refresh = observed_at + timedelta(seconds=10)
    adapter.market_inputs.refresh_task(PipelineTaskRequest(PipelineTask.FULL_MARKET, next_refresh))
    pending = next(item for item in adapter.market_inputs.input_quality_status() if item.strategy is Strategy.TOMORROW)
    assert pending is status
    with pytest.raises(DataRefreshUnavailableError, match="candidate_quotes_pending"):
        adapter.market_inputs.refresh(CycleRequestFixture(next_refresh, phase="afternoon"))
    assert pending.stage_snapshots[4].as_of == observed_at
    assert pending.stage_snapshots[4].output_batch_id == status.stage_snapshots[4].output_batch_id
    assert adapter.freezes.projection(freeze.version).local is freeze
