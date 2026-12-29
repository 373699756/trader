from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta

import pytest

from tests.helpers.recommendation.cycle_fixture import BuildCycleFixture
from tests.helpers.recommendation.pipeline_helpers import ObservedMarketBatch
from tests.helpers.recommendation.runtime.input_runtime import (
    TEST_NOW,
    CycleRequestFixture,
    FreezeDependencies,
    MarketFixture,
    PrimeScoringCache,
)
from trader.recommendation.application.pipeline.data_source.input_assembly import (
    BuildModelScoringContext as _model_scoring_context,
)
from trader.recommendation.application.pipeline.data_source.input_assembly import (
    FreezeObservedAt,
)
from trader.recommendation.application.ports.runtime import FreezeUnavailableError, PipelineTaskRequest
from trader.recommendation.application.ports.scoring_inputs import InputBatch
from trader.recommendation.application.runtime.cadence import PipelineTask
from trader.recommendation.application.runtime.schedule import SHANGHAI
from trader.recommendation.domain.market.models import Board
from trader.recommendation.domain.publication.models import Strategy
from trader.recommendation.domain.publication.preview import PreviewContext

pytestmark = [pytest.mark.slow_runtime]


def test_model_scoring_context_uses_the_freeze_budget_and_input_age(application_feature_factory) -> None:
    observed_at = datetime(2026, 8, 12, 14, 49, 45, tzinfo=SHANGHAI)
    feature = application_feature_factory("600001", observed_at)
    request = CycleRequestFixture(observed_at, phase="final_quote")
    batch = InputBatch(request, (feature,), (feature.quote.code,), (feature,), "test-data")

    context = _model_scoring_context(
        request,
        batch,
        datetime(2026, 8, 12, 14, 49, 51, tzinfo=SHANGHAI),
    )
    close_context = _model_scoring_context(
        replace(request, phase="close_fallback"),
        batch,
        datetime(2026, 8, 12, 15, 1, tzinfo=SHANGHAI),
    )

    assert context.time_budget_seconds == 609.0
    assert context.input_age_seconds == 6.0
    assert close_context.time_budget_seconds is None


@pytest.mark.parametrize(
    ("strategy", "observed_at", "expected_budget"),
    (
        (Strategy.TOMORROW, datetime(2026, 8, 12, 14, 49, 45, tzinfo=SHANGHAI), 609.0),
        (Strategy.D25, datetime(2026, 8, 12, 14, 49, 45, tzinfo=SHANGHAI), 609.0),
    ),
)
def test_model_scoring_context_uses_each_strategy_freeze_deadline(
    application_feature_factory,
    strategy: Strategy,
    observed_at: datetime,
    expected_budget: float,
) -> None:
    feature = application_feature_factory("600001", observed_at)
    request = CycleRequestFixture(observed_at, strategy=strategy, phase="final_quote")
    batch = InputBatch(request, (feature,), (feature.quote.code,), (feature,), "test-data")

    context = _model_scoring_context(request, batch, observed_at + timedelta(seconds=6))

    assert context.time_budget_seconds == expected_budget


def test_tomorrow_and_d25_use_refresh_completion_as_the_freeze_time(
    application_feature_factory,
) -> None:
    requested_at = datetime(2026, 8, 12, 10, 0, tzinfo=SHANGHAI)
    completed_at = requested_at + timedelta(seconds=5)
    features = []
    for code, board in (("600001", Board.MAIN), ("300001", Board.CHINEXT), ("688001", Board.STAR)):
        feature = application_feature_factory(code, requested_at)
        features.append(replace(feature, quote=replace(feature.quote, board=board)))

    class AdvancingMarket(MarketFixture):
        def refresh_candidate_quotes(self, codes, _observed_at, *, force=False, deadline=None, round_inputs=None):
            result = super().refresh_candidate_quotes(codes, _observed_at, force=force, deadline=deadline)
            completed = tuple(
                replace(
                    feature,
                    observed_at=completed_at,
                    quote=replace(
                        feature.quote,
                        source_time=completed_at,
                        received_time=completed_at,
                    ),
                )
                for feature in result
            )
            self._features = completed
            return completed

    market = AdvancingMarket(tuple(features))
    adapter = BuildCycleFixture(
        market,
        config_version="test-config",
        freeze_build=FreezeDependencies(),
    )
    requests = tuple(
        CycleRequestFixture(requested_at, strategy=strategy, phase="morning") for strategy in (Strategy.TOMORROW, Strategy.D25)
    )

    PrimeScoringCache(adapter, requested_at)
    for request in requests:
        adapter.market_inputs.refresh(request)
    freezes = tuple(adapter.freezes.build_local(request) for request in requests)

    assert all(freeze is not None for freeze in freezes)
    assert all(freeze.observed_at == completed_at for freeze in freezes if freeze is not None)


def test_freeze_time_does_not_trust_a_future_vendor_source_time(
    application_feature_factory,
) -> None:
    requested_at = datetime(2026, 8, 12, 10, 0, tzinfo=SHANGHAI)
    feature = application_feature_factory("600001", requested_at)
    feature = replace(
        feature,
        quote=replace(
            feature.quote,
            board=Board.MAIN,
            is_st=True,
            source_time=requested_at + timedelta(minutes=1),
        ),
    )
    adapter = BuildCycleFixture(
        MarketFixture((feature,)),
        config_version="test-config",
        freeze_build=FreezeDependencies(),
    )
    request = CycleRequestFixture(requested_at, phase="morning")

    PrimeScoringCache(adapter, requested_at)
    adapter.market_inputs.refresh(request)

    with pytest.raises(FreezeUnavailableError, match="future_input_time"):
        adapter.freezes.build_local(request)


def test_reference_refresh_scheduling_failure_does_not_block_local_freeze(
    application_feature_factory,
) -> None:
    observed_at = datetime(2026, 8, 12, 14, 40, tzinfo=SHANGHAI)
    feature = application_feature_factory("600001", observed_at - timedelta(seconds=1))
    blocked = replace(feature, quote=replace(feature.quote, board=Board.MAIN, is_st=True))

    class ReferenceFailureMarket(MarketFixture):
        def schedule_reference_data(
            self,
            codes,
            observed_at,
            *,
            force=False,
            security_master_codes=None,
        ):
            del codes, observed_at, force, security_master_codes
            raise RuntimeError("reference lane unavailable")

    adapter = BuildCycleFixture(
        ReferenceFailureMarket((blocked,)),
        config_version="test-config",
        freeze_build=FreezeDependencies(),
    )
    request = CycleRequestFixture(observed_at, phase="afternoon")

    PrimeScoringCache(adapter, observed_at)
    adapter.market_inputs.refresh(request)

    freeze = adapter.freezes.build_local(request)
    assert freeze is not None
    assert freeze.items == ()


def test_close_fallback_can_use_sealed_market_quotes_before_candidate_refresh(application_feature_factory) -> None:
    observed_at = datetime(2026, 8, 12, 15, 0, 10, tzinfo=SHANGHAI)
    feature = application_feature_factory("600001", observed_at)
    market = MarketFixture((feature,))
    adapter = BuildCycleFixture(
        market,
        config_version="test-config",
        freeze_build=FreezeDependencies(now=lambda: observed_at),
    )
    adapter.market_inputs.refresh_task(PipelineTaskRequest(PipelineTask.CLOSE_QUOTES, observed_at))
    request = CycleRequestFixture(observed_at, phase="close_fallback")

    adapter.market_inputs.refresh(request)
    batch = adapter.market_inputs.batch(request)

    assert batch is not None
    assert batch.requested_codes == ("600001",)
    assert batch.candidate_quote_eligible == len(batch.candidate_features)
    assert market.candidate_quote_refresh_count == 0


@pytest.mark.parametrize("strategy", (Strategy.TOMORROW, Strategy.D25))
@pytest.mark.parametrize("previous_empty", (False, True))
def test_close_fallback_replaces_an_accepted_intraday_candidate_cut(
    application_feature_factory, strategy, previous_empty
) -> None:
    before_close = TEST_NOW.replace(hour=14, minute=59)
    closed_at = before_close.replace(hour=15, minute=0, second=10)
    previous = application_feature_factory("600002", before_close)
    if previous_empty:
        previous = replace(previous, quote=replace(previous.quote, source_time=before_close - timedelta(minutes=2)))
    market = MarketFixture((previous,))
    clock = [before_close]
    adapter = BuildCycleFixture(
        market, config_version="test-config", freeze_build=FreezeDependencies(now=lambda: clock[0]),
    )
    adapter.market_inputs.refresh_task(PipelineTaskRequest(PipelineTask.FULL_MARKET, before_close))
    adapter.market_inputs.refresh_task(PipelineTaskRequest(PipelineTask.CANDIDATE_QUOTES, before_close))
    previous_refreshes = market.candidate_quote_refresh_count
    if not previous_empty:
        assert market.requested_codes == ("600002",)
    current = application_feature_factory("600001", closed_at)
    market._features = (current,)
    clock[0] = closed_at
    adapter.market_inputs.refresh_task(PipelineTaskRequest(PipelineTask.CLOSE_QUOTES, closed_at))
    request = CycleRequestFixture(closed_at, strategy=strategy, phase="close_fallback")

    adapter.market_inputs.refresh(request)
    batch = adapter.market_inputs.batch(request)

    assert batch is not None
    assert batch.requested_codes == ("600001",)
    assert tuple(item.quote.code for item in batch.candidate_features) == ("600001",)
    assert all(item.features is not None for item in batch.candidate_stage.records)
    assert market.candidate_quote_refresh_count == previous_refreshes


@pytest.mark.parametrize("strategy", (Strategy.TOMORROW, Strategy.D25))
@pytest.mark.parametrize("mode", ("after_assembly", "close_fallback", "preview"))
def test_freeze_observation_includes_the_bound_population_completion(
    application_feature_factory, strategy, mode,
):
    observed_at = TEST_NOW.replace(hour=15, minute=5) if mode == "close_fallback" else TEST_NOW
    preview = None
    if mode == "preview":
        observed_at = TEST_NOW.replace(day=15, hour=10, minute=0)
        preview = PreviewContext("completed-population-preview", observed_at.date() - timedelta(days=1), observed_at)
    completed_at = observed_at + timedelta(seconds=5)
    feature = application_feature_factory("600001", observed_at)
    source_time = (
        preview.market_as_of if preview is not None
        else observed_at.replace(hour=15, minute=0) if mode == "close_fallback"
        else observed_at
    )
    feature = replace(feature, quote=replace(feature.quote, source_time=source_time), preview_context=preview)

    class AssembledMarket(MarketFixture):
        def fetch_market_feature_batch(self, observed_at, *, force=False, deadline=None, round_inputs=None):
            features = self.fetch_market_features(observed_at, force=force, deadline=deadline)
            return ObservedMarketBatch(features, completed_at)

    adapter = BuildCycleFixture(
        AssembledMarket((feature,)), config_version="test-config", freeze_build=FreezeDependencies(now=lambda: completed_at),
    )
    task = PipelineTask.CLOSE_QUOTES if mode == "close_fallback" else PipelineTask.FULL_MARKET
    adapter.market_inputs.refresh_task(PipelineTaskRequest(task, observed_at, preview_context=preview))
    if mode != "close_fallback":
        adapter.market_inputs.refresh_task(PipelineTaskRequest(PipelineTask.CANDIDATE_QUOTES, observed_at, preview_context=preview))
    request = replace(
        CycleRequestFixture(observed_at, strategy=strategy, phase="close_fallback" if mode == "close_fallback" else "afternoon"),
        preview_context=preview,
    )
    adapter.market_inputs.refresh(request)
    batch = adapter.market_inputs.batch(request)

    assert batch is not None and batch.population_qualifications is not None
    assert batch.population_qualifications.request.evaluated_at == completed_at
    assert FreezeObservedAt(batch) == completed_at
    assert batch.market_features[0].quote.source_time == source_time
    assert batch.market_features[0].quote.received_time == observed_at
    result = adapter.freezes.build_local(request)
    assert result is not None and len(result.items) == 1
    assert result.observed_at == completed_at


def test_production_freeze_does_not_recompute_missing_discovery(application_feature_factory, monkeypatch):
    feature = application_feature_factory("600001", TEST_NOW)
    adapter = BuildCycleFixture(
        MarketFixture((feature,)), config_version="test-config", freeze_build=FreezeDependencies(),
    )
    PrimeScoringCache(adapter, TEST_NOW)
    request = CycleRequestFixture(TEST_NOW, phase="afternoon")
    adapter.market_inputs.refresh(request)
    batch = adapter.market_inputs.batch(request)
    assert batch.population_qualifications is not None
    monkeypatch.setattr(adapter.market_inputs, "batch", lambda _request: replace(batch, population_qualifications=None))
    with pytest.raises(FreezeUnavailableError, match="discovery population qualifications are unavailable"):
        adapter.freezes.build_local(request)
