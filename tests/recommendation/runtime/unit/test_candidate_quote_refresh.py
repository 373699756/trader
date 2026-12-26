from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta

import pytest

from tests.helpers.recommendation.cycle_fixture import BuildCycleFixture
from tests.helpers.recommendation.runtime.input_runtime import (
    CycleRequestFixture,
    FreezeDependencies,
    MarketFixture,
    PrimeScoringCache,
)
from trader.recommendation.application.pipeline.freeze_publish.draft_index import UnifiedFreezeDraftIndex
from trader.recommendation.application.ports.runtime import (
    DataRefreshUnavailableError,
    FreezeUnavailableError,
    PipelineTaskRequest,
    RefreshOutcome,
)
from trader.recommendation.application.runtime.cadence import PipelineTask
from trader.recommendation.application.runtime.schedule import SHANGHAI
from trader.recommendation.domain.market.models import Board
from trader.recommendation.domain.publication.models import Strategy

pytestmark = [pytest.mark.slow_runtime]


def test_refresh_outcome_is_versioned_and_identical_candidate_data_does_not_change(
    application_feature_factory,
) -> None:
    observed_at = datetime(2026, 8, 12, 10, 0, tzinfo=SHANGHAI)
    feature = application_feature_factory("600001", observed_at)
    feature = replace(feature, quote=replace(feature.quote, board=Board.MAIN))
    adapter = BuildCycleFixture(
        MarketFixture((feature,)),
        config_version="test-config",
        freeze_build=FreezeDependencies(),
    )

    market = adapter.market_inputs.refresh_task(PipelineTaskRequest(PipelineTask.FULL_MARKET, observed_at))
    first = adapter.market_inputs.refresh_task(PipelineTaskRequest(PipelineTask.CANDIDATE_QUOTES, observed_at))
    second = adapter.market_inputs.refresh_task(
        PipelineTaskRequest(PipelineTask.CANDIDATE_QUOTES, observed_at + timedelta(seconds=1))
    )

    assert isinstance(market, RefreshOutcome)
    assert market.changed is True
    assert first.changed is True
    assert first.data_version
    assert first.changed_codes == ("600001",)
    assert second.changed is False
    assert second.data_version == first.data_version


@pytest.mark.parametrize("strategy", (Strategy.TOMORROW, Strategy.D25))
@pytest.mark.parametrize(
    ("hour", "minute", "second", "phase"),
    (
        (9, 25, 0, "morning"),
        (14, 40, 0, "afternoon"),
        (14, 59, 59, "final_quote"),
        (15, 0, 0, "close_fallback"),
        (15, 5, 0, "close_fallback"),
    ),
)
def test_invalid_candidate_refresh_cannot_replace_the_previous_valid_projection(
    application_feature_factory,
    strategy,
    hour,
    minute,
    second,
    phase,
) -> None:
    observed_at = datetime(2026, 8, 12, hour, minute, second, tzinfo=SHANGHAI)
    source_time = observed_at - timedelta(seconds=1)
    if phase == "close_fallback":
        source_time = max(source_time, observed_at.replace(hour=15, minute=0, second=0))
    feature = application_feature_factory("600001", source_time)
    market = MarketFixture((feature,))
    drafts = UnifiedFreezeDraftIndex()
    adapter = BuildCycleFixture(
        market,
        config_version="test-config",
        freeze_build=FreezeDependencies(drafts, now=lambda: observed_at),
    )
    request = CycleRequestFixture(observed_at, strategy=strategy, phase=phase)
    PrimeScoringCache(adapter, observed_at)
    adapter.market_inputs.refresh(request)
    previous = adapter.freezes.build_local(request)
    assert previous is not None
    previous_projection = adapter.freezes.projection(previous.version)

    market._features = (replace(feature, quote=replace(feature.quote, price=None)),)
    adapter.market_inputs.refresh_task(PipelineTaskRequest(PipelineTask.CANDIDATE_QUOTES, observed_at))
    updated_request = replace(request, input_version=request.input_version + ":invalid")
    adapter.market_inputs.refresh(updated_request)

    with pytest.raises(FreezeUnavailableError, match="transient_invalid_empty"):
        adapter.freezes.build_local(updated_request)

    assert adapter.freezes.projection(previous.version) is previous_projection
    assert previous_projection is not None and previous_projection.local is previous
    draft = drafts.snapshot(strategy)
    assert draft is not None
    assert adapter.freezes.projection(draft.version) is None
    status = next(item for item in adapter.market_inputs.input_quality_status() if item.strategy is strategy)
    assert not status.publishable
    assert status.status == "transient_invalid_empty"


@pytest.mark.parametrize("strategy", (Strategy.TOMORROW, Strategy.D25))
def test_invalid_market_input_does_not_block_another_eligible_stock(application_feature_factory, strategy) -> None:
    observed_at = datetime(2026, 8, 12, 14, 40, tzinfo=SHANGHAI)
    complete = application_feature_factory("600001", observed_at - timedelta(seconds=1))
    source = application_feature_factory("600002", observed_at - timedelta(seconds=1))
    invalid = replace(source, quote=replace(source.quote, price=None))
    adapter = BuildCycleFixture(
        MarketFixture((complete, invalid)),
        config_version="test-config",
        freeze_build=FreezeDependencies(now=lambda: observed_at),
    )
    request = CycleRequestFixture(observed_at, strategy=strategy, phase="afternoon")
    PrimeScoringCache(adapter, observed_at)
    adapter.market_inputs.refresh(request)

    result = adapter.freezes.build_local(request)

    assert result is not None
    assert {item.code for item in result.items} == {"600001"}
    status = next(item for item in adapter.market_inputs.input_quality_status() if item.strategy is strategy)
    assert status.publishable
    assert status.candidate_scored_count == 1
    assert status.population_rejected_count == 0


def test_complete_population_is_requested_for_each_supported_board(
    application_feature_factory,
) -> None:
    observed_at = datetime(2026, 8, 12, 10, 0, tzinfo=SHANGHAI)
    codes = (
        ("600001", Board.MAIN),
        ("600002", Board.MAIN),
        ("300001", Board.CHINEXT),
        ("300002", Board.CHINEXT),
        ("688001", Board.STAR),
        ("688002", Board.STAR),
    )
    features = tuple(
        replace(feature, quote=replace(feature.quote, board=board))
        for code, board in codes
        for feature in (application_feature_factory(code, observed_at),)
    )
    market = MarketFixture(features)
    adapter = BuildCycleFixture(
        market,
        config_version="test-config",
        freeze_build=FreezeDependencies(),
    )

    PrimeScoringCache(adapter, observed_at)

    assert len(market.requested_codes) == 6
    assert {code[:3] for code in market.requested_codes} == {"600", "300", "688"}


def test_qualification_precedes_one_complete_quote_request_without_refill(
    application_feature_factory,
) -> None:
    observed_at = datetime(2026, 8, 12, 10, 0, tzinfo=SHANGHAI)

    def ranked(code: str, score: float, *, is_st: bool = False):
        feature = application_feature_factory(code, observed_at)
        return replace(
            feature,
            quote=replace(
                feature.quote,
                board=Board.MAIN,
                is_st=is_st,
                board_source="security_master",
                board_reliability="verified",
                listing_age_sessions=100,
                change_5m=1.0,
                speed=1.0,
                volume_ratio=2.0,
            ),
            values={
                **feature.values,
                "amount_percentile_20d": score,
                "speed_percentile": score,
                "relative_strength_5d": score,
                "trend_score": score,
                "low_volatility_score": score,
                "low_drawdown_score": score,
                "turnover_shock_score": score,
                "amount_shock_score": score,
                "capacity_score": score,
                "moderate_amplitude": score,
                "price_executability": score,
            },
        )

    features = (
        ranked("600001", 100.0, is_st=True),
        ranked("600002", 90.0),
        ranked("600003", 80.0),
    )

    class MissingFirstQuoteMarket(MarketFixture):
        def refresh_candidate_quotes(self, codes, observed_at, *, force=False, deadline=None, round_inputs=None):
            self.candidate_quote_refresh_count += 1
            self.requested_codes = tuple(codes)
            self.candidate_requests.append(tuple(codes))
            if self.candidate_quote_refresh_count == 1:
                return ()
            requested = set(codes)
            return tuple(feature for feature in self._features if feature.quote.code in requested)

    market = MissingFirstQuoteMarket(features)
    adapter = BuildCycleFixture(
        market,
        config_version="test-config",
        freeze_build=FreezeDependencies(now=lambda: observed_at),
    )

    adapter.market_inputs.refresh_task(PipelineTaskRequest(PipelineTask.FULL_MARKET, observed_at))
    adapter.market_inputs.refresh_task(PipelineTaskRequest(PipelineTask.CANDIDATE_QUOTES, observed_at))

    assert market.candidate_requests == [("600002", "600003")]
    statuses = {item.strategy: item for item in adapter.market_inputs.input_quality_status()}
    assert all(item.pipeline.stage("market_features").pending_count == 2 for item in statuses.values())


def test_all_121_inputs_are_requested_once_even_when_first_quote_fails(
    application_feature_factory,
) -> None:
    observed_at = datetime(2026, 8, 12, 10, 0, tzinfo=SHANGHAI)
    features = tuple(
        replace(
            application_feature_factory(f"600{index:03d}", observed_at),
            quote=replace(
                application_feature_factory(f"600{index:03d}", observed_at).quote,
                board=Board.MAIN,
                board_source="security_master",
                board_reliability="verified",
                listing_age_sessions=100,
            ),
        )
        for index in range(121)
    )

    class RankOneFailureMarket(MarketFixture):
        def refresh_candidate_quotes(self, codes, observed_at, *, force=False, deadline=None, round_inputs=None):
            refreshed = super().refresh_candidate_quotes(codes, observed_at, force=force, deadline=deadline)
            if self.candidate_quote_refresh_count == 1:
                return tuple(item for item in refreshed if item.quote.code != "600000")
            return refreshed

    market = RankOneFailureMarket(features)
    adapter = BuildCycleFixture(
        market,
        config_version="test-config",
        freeze_build=FreezeDependencies(now=lambda: observed_at),
    )

    adapter.market_inputs.refresh_task(PipelineTaskRequest(PipelineTask.FULL_MARKET, observed_at))
    adapter.market_inputs.refresh_task(PipelineTaskRequest(PipelineTask.CANDIDATE_QUOTES, observed_at))

    assert market.candidate_requests == [tuple(f"600{index:03d}" for index in range(121))]
    assert len(tuple(code for wave in market.candidate_requests for code in wave)) == 121
    assert len(set(code for wave in market.candidate_requests for code in wave)) == 121
    assert adapter.market_inputs._strategy_requested_codes[Strategy.TOMORROW] == tuple(f"600{index:03d}" for index in range(121))


def test_candidate_refresh_retains_unrequested_history_pending_reasons(application_feature_factory) -> None:
    observed_at = datetime(2026, 8, 12, 10, 0, tzinfo=SHANGHAI)
    ready = application_feature_factory("600001", observed_at)
    short = replace(application_feature_factory("600002", observed_at), history_days=19)
    adapter = BuildCycleFixture(
        MarketFixture((ready, short)),
        config_version="test-config",
        freeze_build=FreezeDependencies(now=lambda: observed_at),
    )
    adapter.market_inputs.refresh_task(PipelineTaskRequest(PipelineTask.FULL_MARKET, observed_at))
    adapter.market_inputs.refresh_task(PipelineTaskRequest(PipelineTask.CANDIDATE_QUOTES, observed_at))

    for status in adapter.market_inputs.input_quality_status():
        stage = next(item for item in status.stage_snapshots if item.stage.value == "market_features")
        assert stage.input_count == 2
        assert stage.output_count == 1
        assert stage.pending_count == 1
        assert any(reason.code == "strategy_history_insufficient" and reason.count == 1 for reason in stage.reasons)


def test_deadline_stops_refresh_and_preserves_the_last_complete_candidate_batch(
    application_feature_factory,
) -> None:
    observed_at = datetime(2026, 8, 12, 10, 0, tzinfo=SHANGHAI)
    current_time = [observed_at]
    features = tuple(
        replace(
            application_feature_factory(f"600{index:03d}", observed_at),
            quote=replace(
                application_feature_factory(f"600{index:03d}", observed_at).quote,
                board=Board.MAIN,
                board_source="security_master",
                board_reliability="verified",
                listing_age_sessions=100,
            ),
        )
        for index in range(121)
    )

    class DeadlineMarket(MarketFixture):
        def refresh_candidate_quotes(self, codes, observed_at, *, force=False, deadline=None, round_inputs=None):
            refreshed = super().refresh_candidate_quotes(codes, observed_at, force=force, deadline=deadline)
            if self.candidate_quote_refresh_count == 2:
                assert deadline is not None
                current_time[0] = deadline
                return tuple(item for item in refreshed if item.quote.code != "600000")
            if self.candidate_quote_refresh_count > 2:
                raise AssertionError("candidate refill must stop after its deadline")
            return refreshed

    market = DeadlineMarket(features)
    adapter = BuildCycleFixture(
        market,
        config_version="test-config",
        freeze_build=FreezeDependencies(now=lambda: current_time[0]),
    )
    adapter.market_inputs.refresh_task(PipelineTaskRequest(PipelineTask.FULL_MARKET, observed_at))
    first = adapter.market_inputs.refresh_task(PipelineTaskRequest(PipelineTask.CANDIDATE_QUOTES, observed_at))
    first_codes = adapter.market_inputs._strategy_requested_codes[Strategy.TOMORROW]
    first_features = adapter.market_inputs._strategy_candidate_features[Strategy.TOMORROW]

    second = adapter.market_inputs.refresh_task(
        PipelineTaskRequest(PipelineTask.CANDIDATE_QUOTES, observed_at + timedelta(seconds=1))
    )

    assert second.changed is False
    assert second.used_fallback is True
    assert second.data_version == first.data_version
    assert market.candidate_quote_refresh_count == 2
    assert adapter.market_inputs._strategy_requested_codes[Strategy.TOMORROW] == first_codes
    assert adapter.market_inputs._strategy_candidate_features[Strategy.TOMORROW] == first_features


def test_candidate_quote_exhaustion_is_reported_as_transient_empty(
    application_feature_factory,
) -> None:
    observed_at = datetime(2026, 8, 12, 10, 0, tzinfo=SHANGHAI)
    feature = replace(
        application_feature_factory("600001", observed_at),
        quote=replace(
            application_feature_factory("600001", observed_at).quote,
            board=Board.MAIN,
            board_source="security_master",
            board_reliability="verified",
            listing_age_sessions=100,
        ),
    )

    class EmptyCandidateMarket(MarketFixture):
        def refresh_candidate_quotes(self, codes, observed_at, *, force=False, deadline=None, round_inputs=None):
            self.candidate_quote_refresh_count += 1
            self.candidate_requests.append(tuple(codes))
            return ()

    market = EmptyCandidateMarket((feature,))
    adapter = BuildCycleFixture(
        market,
        config_version="test-config",
        freeze_build=FreezeDependencies(),
    )
    adapter.market_inputs.refresh_task(PipelineTaskRequest(PipelineTask.FULL_MARKET, observed_at))
    adapter.market_inputs.refresh_task(PipelineTaskRequest(PipelineTask.CANDIDATE_QUOTES, observed_at))
    request = CycleRequestFixture(observed_at, phase="morning")

    adapter.market_inputs.refresh(request)

    with pytest.raises(FreezeUnavailableError, match="not_ready"):
        adapter.freezes.build_local(request)
    status = next(item for item in adapter.market_inputs.input_quality_status() if item.strategy is Strategy.TOMORROW)
    assert status.status == "not_ready"
    assert status.publishable is False


def test_unrequested_vendor_candidate_is_discarded_before_scoring(
    application_feature_factory,
) -> None:
    observed_at = datetime(2026, 8, 12, 10, 0, tzinfo=SHANGHAI)
    feature = replace(
        application_feature_factory("600001", observed_at),
        quote=replace(
            application_feature_factory("600001", observed_at).quote,
            board=Board.MAIN,
            board_source="security_master",
            board_reliability="verified",
            listing_age_sessions=100,
        ),
    )
    extra = replace(feature, quote=replace(feature.quote, code="600999"))

    class ExtraCandidateMarket(MarketFixture):
        def refresh_candidate_quotes(self, codes, observed_at, *, force=False, deadline=None, round_inputs=None):
            return (
                *super().refresh_candidate_quotes(codes, observed_at, force=force, deadline=deadline),
                extra,
            )

        def read_candidate_features(
            self,
            codes,
            observed_at,
            *,
            include_intraday_tail=False,
            include_structured_research=False,
            observe_quotes=None,
        ):
            return (
                *super().read_candidate_features(
                    codes,
                    observed_at,
                    include_intraday_tail=include_intraday_tail,
                    include_structured_research=include_structured_research,
                    observe_quotes=observe_quotes,
                ),
                extra,
            )

    market = ExtraCandidateMarket((feature,))
    adapter = BuildCycleFixture(
        market,
        config_version="test-config",
        freeze_build=FreezeDependencies(),
    )
    request = CycleRequestFixture(observed_at, phase="morning")

    PrimeScoringCache(adapter, observed_at)
    adapter.market_inputs.refresh(request)
    built = adapter.freezes.build_local(request)

    assert built is not None
    batch = adapter.market_inputs._batches[(Strategy.TOMORROW, request.input_version)]
    assert tuple(feature.quote.code for feature in batch.candidate_features) == ("600001",)
    assert all(item.code != "600999" for item in built.items)


def test_stale_candidate_quote_stays_pending_without_a_replacement(
    application_feature_factory,
) -> None:
    observed_at = datetime(2026, 8, 12, 10, 0, tzinfo=SHANGHAI)

    def ranked(code: str, score: float, *, is_st: bool = False):
        feature = application_feature_factory(code, observed_at)
        return replace(
            feature,
            quote=replace(
                feature.quote,
                board=Board.MAIN,
                is_st=is_st,
                board_source="security_master",
                board_reliability="verified",
                listing_age_sessions=100,
                change_5m=1.0,
                speed=1.0,
                volume_ratio=2.0,
            ),
            values={
                **feature.values,
                "amount_percentile_20d": score,
                "speed_percentile": score,
                "relative_strength_5d": score,
                "trend_score": score,
                "low_volatility_score": score,
                "low_drawdown_score": score,
                "turnover_shock_score": score,
                "amount_shock_score": score,
                "capacity_score": score,
                "moderate_amplitude": score,
                "price_executability": score,
            },
        )

    first = ranked("600001", 100.0, is_st=True)
    stale_source = observed_at - timedelta(minutes=1)
    valid_first = ranked("600002", 90.0)
    stale = replace(
        valid_first,
        observed_at=stale_source,
        quote=replace(
            valid_first.quote,
            source_time=stale_source,
            received_time=stale_source,
        ),
    )
    valid_second = ranked("600003", 85.0)
    invalid = replace(valid_second, quote=replace(valid_second.quote, price=None))
    successor = ranked("600004", 80.0)

    class StaleFirstCandidateMarket(MarketFixture):
        def refresh_candidate_quotes(self, codes, observed_at, *, force=False, deadline=None, round_inputs=None):
            self.candidate_quote_refresh_count += 1
            self.candidate_requests.append(tuple(codes))
            requested = set(codes)
            if self.candidate_quote_refresh_count == 1:
                return (stale,) if "600002" in requested else ()
            if self.candidate_quote_refresh_count == 2:
                return (invalid,) if "600003" in requested else ()
            return (successor,) if "600004" in requested else ()

    market = StaleFirstCandidateMarket((first, valid_first, valid_second, successor))
    adapter = BuildCycleFixture(
        market,
        config_version="test-config",
        freeze_build=FreezeDependencies(now=lambda: observed_at),
    )

    adapter.market_inputs.refresh_task(PipelineTaskRequest(PipelineTask.FULL_MARKET, observed_at))
    adapter.market_inputs.refresh_task(PipelineTaskRequest(PipelineTask.CANDIDATE_QUOTES, observed_at))

    assert market.candidate_requests == [("600002", "600003", "600004")]
    assert adapter.market_inputs._strategy_requested_codes[Strategy.TOMORROW] == ("600002", "600003", "600004")


def test_two_strategy_candidate_windows_share_deduplicated_quote_io(
    application_feature_factory,
) -> None:
    observed_at = datetime(2026, 8, 12, 10, 0, tzinfo=SHANGHAI)
    today = application_feature_factory("600001", observed_at)
    later = application_feature_factory("600002", observed_at)
    common_quote = {
        "board": Board.MAIN,
        "board_source": "security_master",
        "board_reliability": "verified",
        "listing_age_sessions": 100,
    }
    today = replace(
        today,
        quote=replace(today.quote, **common_quote, change_5m=1.0, speed=1.0, volume_ratio=2.0),
        values={
            **today.values,
            "amount_percentile_20d": 100.0,
            "speed_percentile": 100.0,
            "turnover_shock_score": 100.0,
            "amount_shock_score": 100.0,
            "trend_score": 0.0,
            "low_volatility_score": 0.0,
            "low_drawdown_score": 0.0,
            "capacity_score": 0.0,
            "moderate_amplitude": 0.0,
            "price_executability": 0.0,
        },
    )
    later = replace(
        later,
        quote=replace(later.quote, **common_quote, change_5m=0.0, speed=0.0, volume_ratio=1.0),
        values={
            **later.values,
            "amount_percentile_20d": 60.0,
            "speed_percentile": 30.0,
            "turnover_shock_score": 30.0,
            "amount_shock_score": 30.0,
            "trend_score": 100.0,
            "low_volatility_score": 100.0,
            "low_drawdown_score": 100.0,
            "capacity_score": 100.0,
            "moderate_amplitude": 100.0,
            "price_executability": 100.0,
        },
    )
    market = MarketFixture((today, later))
    adapter = BuildCycleFixture(
        market,
        config_version="test-config",
        freeze_build=FreezeDependencies(),
    )

    PrimeScoringCache(adapter, observed_at)
    requests = tuple(
        CycleRequestFixture(observed_at, strategy=strategy, phase="morning_main") for strategy in (Strategy.TOMORROW, Strategy.D25)
    )
    for request in requests:
        adapter.market_inputs.refresh(request)

    assert set(market.candidate_requests[0]) == {"600001", "600002"}
    requested_by_strategy = {code for request in market.candidate_reads for code in request[0]}
    assert requested_by_strategy == {"600001", "600002"}
    assert any(codes == ("600001", "600002") for codes, _tail, _research in market.candidate_reads)
    batches = {
        request.strategy: adapter.market_inputs._batches[(request.strategy, request.input_version)] for request in requests
    }
    assert batches[Strategy.TOMORROW].requested_codes == ("600001", "600002")
    assert batches[Strategy.D25].requested_codes == ("600001", "600002")
    assert all(
        {feature.quote.code for feature in batch.candidate_features} <= set(batch.requested_codes)
        for batch in batches.values()
    )


def test_candidate_refresh_rejects_results_from_a_superseded_observed_population(application_feature_factory) -> None:
    observed_at = datetime(2026, 8, 12, 10, 0, tzinfo=SHANGHAI)
    feature = application_feature_factory("600001", observed_at)

    class SupersedingMarket(MarketFixture):
        def refresh_candidate_quotes(self, codes, observed_at, **kwargs):
            adapter.market_inputs.refresh_task(PipelineTaskRequest(PipelineTask.FULL_MARKET, observed_at + timedelta(seconds=1)))
            return super().refresh_candidate_quotes(codes, observed_at, **kwargs)

    adapter = BuildCycleFixture(
        SupersedingMarket((feature,)),
        config_version="test-config",
        freeze_build=FreezeDependencies(now=lambda: observed_at),
    )
    adapter.market_inputs.refresh_task(PipelineTaskRequest(PipelineTask.FULL_MARKET, observed_at))
    with pytest.raises(DataRefreshUnavailableError, match="candidate_population_superseded"):
        adapter.market_inputs.refresh_task(PipelineTaskRequest(PipelineTask.CANDIDATE_QUOTES, observed_at))
    assert all(item.primary_blocker == "candidate_quotes_pending" for item in adapter.market_inputs.input_quality_status())
    assert all(
        item.stage_snapshots[4].as_of == observed_at + timedelta(seconds=1)
        for item in adapter.market_inputs.input_quality_status()
    )
