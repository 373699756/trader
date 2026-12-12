from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timedelta

import pytest

from tests.helpers.recommendation.cycle_fixture import BuildCycleFixture
from tests.helpers.recommendation.runtime.input_runtime import (
    CycleRequestFixture,
    FreezeDependencies,
    MarketFixture,
    PrimeScoringCache,
    TEST_NOW,
)
from trader.recommendation.application.ports.market_data import MarketDataUnavailableError
from trader.recommendation.application.ports.runtime import (
    CycleRequest,
    DataRefreshUnavailableError,
    PipelineTaskRequest,
)
from trader.recommendation.application.runtime.cadence import PipelineTask
from trader.recommendation.application.runtime.schedule import SHANGHAI
from trader.recommendation.domain.market.models import Board
from trader.recommendation.domain.market.refresh import IntradayInputIdentity, IntradayRefreshResult
from trader.recommendation.domain.publication.models import Strategy

pytestmark = [pytest.mark.slow_runtime]


def test_scoring_epoch_stays_stable_across_strategy_specific_native_batches(
    application_feature_factory,
    monkeypatch,
) -> None:
    observed_at = datetime(2026, 8, 12, 10, 0, tzinfo=SHANGHAI)
    feature = application_feature_factory("600001", observed_at)
    market = MarketFixture((replace(feature, quote=replace(feature.quote, board=Board.MAIN)),))
    adapter = BuildCycleFixture(
        market,
        config_version="test-config",
        freeze_build=FreezeDependencies(),
    )
    PrimeScoringCache(adapter, observed_at)
    shared_epoch = adapter.data.scoring_epoch()
    scoring_reads: list[bool] = []
    original_score_features = adapter.data._score_features

    def record_scoring_read(request, shared):
        scoring_reads.append(request.strategy is Strategy.TOMORROW)
        return original_score_features(request, shared)

    monkeypatch.setattr(adapter.data, "_score_features", record_scoring_read)

    adapter.data.refresh(CycleRequestFixture(observed_at, strategy=Strategy.TOMORROW))
    assert scoring_reads == [True]
    adapter.data.refresh(CycleRequestFixture(observed_at, strategy=Strategy.D25))
    assert scoring_reads == [True, False]
    assert adapter.data.scoring_epoch() == shared_epoch

    market._features = (
        replace(
            market._features[0],
            quote=replace(market._features[0].quote, price=(market._features[0].quote.price or 10.0) + 1.0),
        ),
    )
    changed = adapter.data.refresh_task(PipelineTaskRequest(PipelineTask.FULL_MARKET, observed_at))
    assert changed.changed
    assert adapter.data.scoring_epoch() != shared_epoch


def test_pair_capture_keeps_both_populations_when_source_refreshes_during_preparation(
    application_feature_factory,
) -> None:
    observed_at = TEST_NOW
    original = application_feature_factory("600001", observed_at)
    original = replace(original, quote=replace(original.quote, board=Board.MAIN))
    entered = threading.Event()
    release = threading.Event()

    class PinnedMarket(MarketFixture):
        def prepare_scoring_features(self, features, observed_at, *, include_intraday_tail):
            if include_intraday_tail:
                entered.set()
                assert release.wait(2)
            return features

    market = PinnedMarket((original,))
    adapter = BuildCycleFixture(market, config_version="test-config", freeze_build=FreezeDependencies())
    PrimeScoringCache(adapter, observed_at)
    requests = (
        CycleRequestFixture(observed_at, phase="afternoon"),
        CycleRequestFixture(observed_at, strategy=Strategy.D25, phase="afternoon"),
    )
    revision = adapter.data._quality_revision
    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(adapter.data.refresh_round_heads, requests)
        try:
            assert entered.wait(2)
            market._features = (replace(original, quote=replace(original.quote, price=99.0)),)
            PrimeScoringCache(adapter, observed_at + timedelta(seconds=1))
            assert adapter.data._quality_revision > revision
        finally:
            release.set()
        pending.result(timeout=2)
    first, second = (adapter.data.batch(request) for request in requests)
    assert first is not None and second is not None
    assert first.market_features is second.market_features
    assert first.population_qualifications.request.features == second.population_qualifications.request.features == (original,)
    assert first.population_qualifications.request.policy.strategy is Strategy.TOMORROW
    assert second.population_qualifications.request.policy.strategy is Strategy.D25
    assert first.candidate_features == second.candidate_features == (original,)
    assert first.quality_identity.source_revision == second.quality_identity.source_revision == revision
    assert market.candidate_reads == []


def test_head_preparation_failure_leaves_healthy_population_ready_for_the_wave(application_feature_factory) -> None:
    class FailingSecondMarket(MarketFixture):
        def prepare_scoring_features(self, features, observed_at, *, include_intraday_tail):
            if not include_intraday_tail:
                raise MarketDataUnavailableError("second_input_failed")
            return features

    feature = application_feature_factory("600001", TEST_NOW)
    feature = replace(feature, quote=replace(feature.quote, board=Board.MAIN))
    adapter = BuildCycleFixture(
        FailingSecondMarket((feature,)),
        config_version="test-config", freeze_build=FreezeDependencies(),
    )
    PrimeScoringCache(adapter, TEST_NOW)
    requests = (
        CycleRequestFixture(TEST_NOW, phase="afternoon"),
        CycleRequestFixture(TEST_NOW, strategy=Strategy.D25, phase="afternoon"),
    )
    failures = adapter.data.refresh_round_heads(requests)
    assert [(item.strategy, item.reason) for item in failures] == [(Strategy.D25, "scoring_input_preparation_failed")]
    assert adapter.data.batch(requests[0]) is not None
    assert adapter.data.batch(requests[1]) is None


def test_tomorrow_and_d25_share_one_fast_market_input_cycle(
    application_feature_factory,
) -> None:
    observed_at = datetime(2026, 8, 12, 10, 0, tzinfo=SHANGHAI)
    codes = (("600001", Board.MAIN), ("300001", Board.CHINEXT), ("688001", Board.STAR))
    features = tuple(
        replace(feature, quote=replace(feature.quote, board=board))
        for code, board in codes
        for feature in (application_feature_factory(code, observed_at),)
    )
    market = MarketFixture(features)
    adapter = BuildCycleFixture(
        market,
        config_version="test-config",
        freeze_build=FreezeDependencies(now=lambda: observed_at),
    )
    requests = tuple(
        CycleRequestFixture(observed_at, strategy=strategy, phase="morning") for strategy in (Strategy.TOMORROW, Strategy.D25)
    )
    PrimeScoringCache(adapter, observed_at)
    entered = threading.Barrier(len(requests))

    def refresh(request: CycleRequest) -> None:
        entered.wait(timeout=1.0)
        adapter.data.refresh(request)

    with ThreadPoolExecutor(max_workers=len(requests)) as executor:
        tuple(executor.map(refresh, requests))

    freezes = tuple(adapter.freezes.build_local(request) for request in requests)

    assert market.market_fetch_count == 1
    assert market.candidate_quote_refresh_count == 1
    assert set(market.requested_codes) == {"600001", "300001", "688001"}
    assert market.reference_requests == []
    assert all(freeze is not None for freeze in freezes)
    assert len(market.candidate_reads) == 1
    assert market.candidate_reads[0][1] is True
    assert all(read[2] for read in market.candidate_reads)


def test_tomorrow_scores_a_content_addressed_snapshot_when_tail_changes_during_capture(
    application_feature_factory,
) -> None:
    observed_at = datetime(2026, 8, 12, 14, 40, tzinfo=SHANGHAI)
    feature = application_feature_factory("600001", observed_at)

    class MutatingTailMarket(MarketFixture):
        on_first_read = None

        def read_candidate_features(self, codes, read_at, **options):
            if self.on_first_read is not None:
                callback = self.on_first_read
                self.on_first_read = None
                callback()
            return super().read_candidate_features(codes, read_at, **options)

        def refresh_intraday_tail(self, codes, _observed_at, *, deadline=None, round_inputs=None):
            assert tuple(codes) == ("600001",)
            return IntradayRefreshResult(
                (IntradayInputIdentity("600001", "minute:updated", (), _observed_at, _observed_at),),
                "intraday:updated",
                _observed_at,
                _observed_at,
            )

    market = MutatingTailMarket((replace(feature, quote=replace(feature.quote, board=Board.MAIN, is_st=True)),))
    adapter = BuildCycleFixture(
        market,
        config_version="test-config",
        freeze_build=FreezeDependencies(),
    )
    request = CycleRequestFixture(observed_at, phase="afternoon")
    PrimeScoringCache(adapter, observed_at)
    market.on_first_read = lambda: adapter.data.refresh_task(
        PipelineTaskRequest(PipelineTask.INTRADAY_TAIL, observed_at + timedelta(seconds=1))
    )

    adapter.data.refresh(request)
    built = adapter.freezes.build_local(request)

    assert built is not None
    assert built.trade_date == observed_at.date()


def test_intraday_changes_invalidate_scoring_only_for_content_or_qualification(application_feature_factory) -> None:
    observed_at = TEST_NOW

    class MinuteMarket(MarketFixture):
        content = "facts:first"
        restrictions = ()

        def refresh_intraday_tail(self, codes, checked_at, *, deadline=None, round_inputs=None):
            return IntradayRefreshResult(
                tuple(
                    IntradayInputIdentity(code, self.content, self.restrictions, observed_at, checked_at)
                    for code in codes
                ),
                f"intraday:{self.content}:{'-'.join(self.restrictions) or 'ready'}",
                checked_at,
                checked_at,
            )

    market = MinuteMarket((application_feature_factory("600001", observed_at),))
    adapter = BuildCycleFixture(market, config_version="test-config", freeze_build=FreezeDependencies())
    PrimeScoringCache(adapter, observed_at)
    first = adapter.data.refresh_task(PipelineTaskRequest(PipelineTask.INTRADAY_TAIL, observed_at))
    assert first.changed and first.changed_codes == ("600001",)
    adapter.data.refresh(CycleRequestFixture(observed_at, phase="afternoon"))
    reads = len(market.candidate_reads)
    epoch = adapter.data.scoring_epoch()

    checked_at = observed_at + timedelta(seconds=5)
    repeated = adapter.data.refresh_task(PipelineTaskRequest(PipelineTask.INTRADAY_TAIL, checked_at))
    assert not repeated.changed and repeated.changed_codes == ()
    assert adapter.data.scoring_epoch() == epoch
    adapter.data.refresh(CycleRequestFixture(checked_at, phase="afternoon"))
    assert len(market.candidate_reads) == reads

    for step, (content, restrictions) in enumerate(
        (("facts:corrected", ()), ("facts:corrected", ("intraday_data_degraded",))), start=2
    ):
        market.content, market.restrictions = content, restrictions
        checked_at = observed_at + timedelta(seconds=step * 5)
        revised = adapter.data.refresh_task(PipelineTaskRequest(PipelineTask.INTRADAY_TAIL, checked_at))
        assert revised.changed_codes == ("600001",)
        assert revised.changed and revised.used_fallback == bool(restrictions)
        assert adapter.data.scoring_epoch() != epoch
        epoch = adapter.data.scoring_epoch()
        adapter.data.refresh(CycleRequestFixture(checked_at, phase="afternoon"))
        assert len(market.candidate_reads) > reads
        reads = len(market.candidate_reads)

    old = adapter.data.refresh_task(PipelineTaskRequest(PipelineTask.INTRADAY_TAIL, observed_at))
    assert not old.changed
    assert adapter.data.scoring_epoch() == epoch


def test_completed_immutable_input_remains_scoreable_after_a_new_quote_epoch(
    application_feature_factory,
) -> None:
    observed_at = datetime(2026, 8, 12, 14, 40, tzinfo=SHANGHAI)
    feature = application_feature_factory("600001", observed_at)
    market = MarketFixture((replace(feature, quote=replace(feature.quote, board=Board.MAIN, is_st=True)),))
    adapter = BuildCycleFixture(
        market,
        config_version="test-config",
        freeze_build=FreezeDependencies(),
    )
    request = CycleRequestFixture(observed_at, strategy=Strategy.D25, phase="afternoon")
    PrimeScoringCache(adapter, observed_at)
    adapter.data.refresh(request)
    changed = replace(
        market._features[0],
        quote=replace(
            market._features[0].quote,
            data_version="newer-quote",
            source_time=observed_at + timedelta(seconds=1),
            received_time=observed_at + timedelta(seconds=1),
        ),
        observed_at=observed_at + timedelta(seconds=1),
    )
    market._features = (changed,)
    adapter.data.refresh_task(PipelineTaskRequest(PipelineTask.CANDIDATE_QUOTES, observed_at + timedelta(seconds=1)))

    built = adapter.freezes.build_local(request)

    assert built is not None
    assert built.observed_at == observed_at


def test_complete_projection_is_released_while_queued_audit_retains_original_facts(application_feature_factory) -> None:
    import gc
    import weakref

    from trader.training.application.research_audit import PrepareResearchAuditFactory

    observed_at = datetime(2026, 8, 12, 10, 0, tzinfo=SHANGHAI)
    full_projections = []

    def prepare_audit(projection):
        full_projections.append(weakref.ref(projection))
        return PrepareResearchAuditFactory(projection)

    adapter = BuildCycleFixture(
        MarketFixture((application_feature_factory("600001", observed_at),)),
        config_version="test-config",
        freeze_build=replace(FreezeDependencies(), research_audit_preparer=prepare_audit),
    )
    PrimeScoringCache(adapter, observed_at)

    def build(strategy):
        request = CycleRequestFixture(observed_at, strategy=strategy, phase="afternoon")
        adapter.data.refresh(request)
        result = adapter.freezes.build_local(request)
        adapter.data.release_scoring_input(request)
        assert result is not None
        return result

    first = build(Strategy.TOMORROW)
    reference = weakref.ref(adapter.freezes.projection(first.version))
    queued_audit = adapter.freezes.research_audit_factory(first.version)
    gc.collect()
    assert full_projections[0]() is None
    other = build(Strategy.D25)
    previous = build(Strategy.TOMORROW)
    current = build(Strategy.TOMORROW)
    assert adapter.freezes.projection(first.version) is None
    assert adapter.freezes.projection(previous.version) is not None
    assert adapter.freezes.projection(current.version) is not None
    assert adapter.freezes.projection(other.version) is not None
    gc.collect()
    assert reference() is None
    assert all(item() is None for item in full_projections)
    audit = queued_audit()
    assert audit is not None
    assert audit.freeze_version == first.version
    assert audit.freeze_hash == first.content_hash


def test_finished_scoring_input_releases_population_without_removing_replacement(
    application_feature_factory,
) -> None:
    observed_at = datetime(2026, 8, 12, 10, 0, tzinfo=SHANGHAI)
    feature = application_feature_factory("600001", observed_at)
    adapter = BuildCycleFixture(MarketFixture((feature,)), config_version="test-config", freeze_build=FreezeDependencies())
    PrimeScoringCache(adapter, observed_at)
    request = CycleRequestFixture(observed_at, strategy=Strategy.TOMORROW, phase="afternoon")
    replacement = replace(request)
    adapter.data.refresh(request)
    adapter.data.refresh(replacement)
    adapter.data.release_scoring_input(request)
    assert adapter.data.batch(replacement) is not None
    adapter.data.release_scoring_input(replacement)
    assert adapter.data.batch(replacement) is None
    assert not adapter.data._batches


@pytest.mark.parametrize("mismatch", ("data_version", "merge_epoch", "missing"))
def test_source_capture_rejects_discovery_from_another_market_cut(application_feature_factory, mismatch):
    feature = application_feature_factory("600001", TEST_NOW)
    adapter = BuildCycleFixture(
        MarketFixture((feature,)), config_version="test-config", freeze_build=FreezeDependencies(),
    )
    PrimeScoringCache(adapter, TEST_NOW)
    pipeline = adapter.data._candidate_pipeline
    qualifications = dict(pipeline.qualifications)
    if mismatch == "missing":
        qualifications.pop(Strategy.TOMORROW)
    else:
        original = qualifications[Strategy.TOMORROW]
        qualifications[Strategy.TOMORROW] = replace(
            original, request=replace(original.request, **{mismatch: "market:wrong-cut"}),
        )
    adapter.data._candidate_pipeline = replace(pipeline, qualifications=qualifications)
    with pytest.raises(DataRefreshUnavailableError, match="discovery_population_"):
        adapter.data.refresh(CycleRequestFixture(TEST_NOW, phase="afternoon"))
