"""Four local shortlists per target, using synthetic prices and a controlled Responses transport."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import timedelta
from unittest.mock import MagicMock

import pytest

from tests.helpers.recommendation.company_replay_fixture import _D25Predictor
from tests.helpers.recommendation.gpt_selection import SCAN, SelectionBatch
from tests.helpers.recommendation.publication.tomorrow_projection import _verified_feature, _with_model_features
from tests.helpers.recommendation.runtime.input_runtime import PolicyFixture
from tests.helpers.recommendation.scoring_helpers import BuildCrossSectionalScorer, BuildTestProfile
from trader.infra.http_contracts import HttpResponse
from trader.infra.openai.budget import OpenAIBudget
from trader.infra.openai.client import OpenAIClient
from trader.infra.openai.contracts import OpenAIGrant, OpenAIModel
from trader.infra.serialization.canonical import ContentHash
from trader.infra.settings.models import GptSettings
from trader.infra.sqlite_connection import SQLiteSession, SQLiteTransaction
from trader.recommendation.application.d25.v1.scoring import V1ScoringService
from trader.recommendation.application.pipeline.final_selection.freeze_projection import (
    BuildScoredLocal,
    ProfileShortlist,
    ScoredProjectionInputs,
)
from trader.recommendation.application.pipeline.freeze_publish.event_stream import UnifiedFreezeEventStream
from trader.recommendation.application.pipeline.freeze_publish.profile_ranking import ProfileRankings
from trader.recommendation.application.pipeline.freeze_publish.snapshot_publisher import UnifiedFreezeIndex
from trader.recommendation.application.pipeline.local_score.model_router import ModelScoringRouter
from trader.recommendation.application.pipeline.local_score.tomorrow_probability import TomorrowProbabilityCapability
from trader.recommendation.application.ports.runtime import FreezeUnavailableError
from trader.recommendation.application.ports.scoring import D25NativeInput, TomorrowNativeInput
from trader.recommendation.application.runtime.gpt_schedule import GptSlot, GptTask
from trader.recommendation.application.runtime.market_selection import GptMarketCapture, GptMarketSelection
from trader.recommendation.application.tomorrow.v1.plan import V1_TOMORROW_PLAN
from trader.recommendation.application.tomorrow.v2.plan import V2_TOMORROW_PLAN
from trader.recommendation.application.tomorrow.v3.plan import V3_TOMORROW_PLAN
from trader.recommendation.application.tomorrow.v5.plan import V5_TOMORROW_PLAN
from trader.recommendation.domain.candidate.filters import BoardForCode
from trader.recommendation.domain.evidence.hotspots import HotspotSnapshot, HotspotStock, HotspotTheme, HotspotView
from trader.recommendation.domain.evidence.seat_review import ReviewSeat, SeatReview
from trader.recommendation.domain.market.models import Board, ModelIndustryReference
from trader.recommendation.domain.market.return_probabilities import ReturnProbabilities
from trader.recommendation.domain.market.v1.features import LEARNED_RANK_FEATURE_IDS
from trader.recommendation.domain.market.v5.features import ModelPriceVolumeSequence
from trader.recommendation.domain.outcomes.prediction_target import PredictionTarget
from trader.recommendation.domain.publication.freeze_identity import FormalScoredFreeze, VisibleScoredSeats
from trader.recommendation.domain.publication.models import RecommendationAction, Strategy
from trader.recommendation.domain.scoring.profile_identity import SCORING_PROFILE_IDS
from trader.recommendation.infra.market_data.gpt_selection import OpenAISelectionSource
from trader.recommendation.infra.market_data.profile_ranking import AstraRanking
from trader.recommendation.infra.persistence.profile_ranking import SQLiteProfileRankings

LOCK = SCAN.replace(minute=50)
OBSERVED = LOCK - timedelta(seconds=4)
CLOSE = LOCK.replace(hour=15, minute=0, second=4)
SLOTS = {
    Strategy.TOMORROW: GptSlot(GptTask.RERANK_TOMORROW, LOCK, LOCK + timedelta(minutes=1)),
    Strategy.D25: GptSlot(GptTask.RERANK_D25, LOCK, LOCK + timedelta(minutes=1)),
}
PLANS = {plan.profile_id: plan for plan in (V1_TOMORROW_PLAN, V2_TOMORROW_PLAN, V3_TOMORROW_PLAN, V5_TOMORROW_PLAN)}
NO_NEWS = HotspotView("unavailable", None)


class _Predictor:
    identity = "b" * 64

    def predict_probabilities(self, rows):
        return tuple(ReturnProbabilities(0.05, 0.15 + i / 100, 0.80 - i / 100) for i in range(len(rows)))


def _runtime(profile, strategy):
    if strategy == Strategy.TOMORROW:
        scorer = TomorrowProbabilityCapability(PLANS[profile], _Predictor(), PredictionTarget(strategy, 500))
    else:
        predictor = _D25Predictor(profile)
        if profile == "v1":
            predictor.feature_ids = LEARNED_RANK_FEATURE_IDS
            scorer = V1ScoringService(
                BuildTestProfile(predictor, strategy), strategy, content_hash=ContentHash,
                prediction_target=PredictionTarget(strategy, 100),
            )
        else:
            scorer = BuildCrossSectionalScorer(
                BuildTestProfile(predictor, strategy), strategy, prediction_target=PredictionTarget(strategy, 100),
            )
    return ScoredProjectionInputs(model_scoring=ModelScoringRouter(profile, {strategy: scorer}))


@pytest.fixture
def projections(application_feature_factory):
    dates = tuple(OBSERVED.date() - timedelta(days=61 - i) for i in range(61))
    rows = []
    for i in range(12):
        code = ("600", "300", "688")[i // 4] + f"{i:03d}"
        base = _verified_feature(_with_model_features(application_feature_factory(code, OBSERVED), i))
        rows.append(replace(
            base, history_days=251,
            quote=replace(base.quote, board=BoardForCode(code), volume=1_000_000.0),
            model_industry=ModelIndustryReference(
                "capco:制造业", "中国上市公司协会上市公司行业分类标准", OBSERVED.date(), "fixture", "fixture",
            ),
            model_sequence=ModelPriceVolumeSequence(code, dates, (0.01,) * 360, "fixture"),
            values={**base.values, **dict.fromkeys(LEARNED_RANK_FEATURE_IDS, float(i)), "entry_quality": 95.0 - i},
        ))
    policy = PolicyFixture()
    weights = {
        strategy: {
            board: {name: float(name == "entry_quality") for name in policy.board_local_strategy_weights[strategy][board]}
            for board in (Board.MAIN, Board.CHINEXT, Board.STAR)
        } for strategy in SLOTS
    }
    policy = replace(policy, board_local_strategy_weights=weights)
    result = {}
    for native_type in (TomorrowNativeInput, D25NativeInput):
        native = native_type(
            OBSERVED.date(), "final_review", "fixture", "config", OBSERVED, tuple(rows),
            tuple(feature.quote.code for feature in rows), tuple(rows), 30.0, 30.0,
        )
        for profile in SCORING_PROFILE_IDS:
            projection = BuildScoredLocal(native, policy, sequence=1, runtime=_runtime(profile, native.strategy))
            shortlist = ProfileShortlist(projection, policy)
            assert len(shortlist) == 10, (profile, native.strategy, projection.local.filter_aggregates)
            assert shortlist[:6] == VisibleScoredSeats(projection.local)
            assert len({item.code for item in shortlist}) == 10
            assert all(item.target_probability is not None for item in shortlist)
            result[profile, native.strategy] = projection
    return result, tuple(rows), policy


class _Day:
    def __init__(self, tmp_path, projections):
        self.clock = LOCK
        self.projections, self.rows, self.policy = projections
        self.inputs = []
        self.change = lambda _answer: None
        grant = OpenAIGrant(
            organization="fixture", project="fixture", starts_at=SCAN, expires_at=SCAN + timedelta(days=1),
            allowance_nusd=77_000_000_000, protected_nusd=1_000_000_000, request_limit=100, requests_per_minute=100,
            models=(OpenAIModel.ASTRA,), price_verified=True, credit_only_verified=True,
        )
        budget = OpenAIBudget(tmp_path / "metadata/openai.json", lambda: self.clock)
        budget.initialize(grant)
        transport = MagicMock()
        transport.__enter__.return_value = transport
        transport.post.side_effect = self._send
        client = OpenAIClient(
            GptSettings(True, 20, "", "fixture-only"), budget, lambda: transport, lambda: grant,
            lambda: False, lambda: 0.0, lambda _: None, lambda: 0.0,
        )
        self.market = GptMarketSelection(
            GptMarketCapture(), OpenAISelectionSource(client), lambda: self.clock, lambda: 0.0,
            market_batch_size=100, top_k=6,
        )
        self.market.capture.capture(SelectionBatch(self.rows, OBSERVED), OBSERVED, self.policy.hard_filter)
        self.journal = SQLiteProfileRankings(tmp_path / "rankings.sqlite3")
        self.source = AstraRanking(client)
        self.ranking = ProfileRankings(self.source, self.journal)
        self.boards = tuple(
            (profile, self.ranking.project(profile, source.local, source, self.policy))
            for (profile, _), source in self.projections.items()
        )

    def _send(self, _url, **kwargs):
        payload = kwargs["json"]
        assert payload["model"] == OpenAIModel.ASTRA.value and payload["store"] is False
        assert payload["text"]["format"]["strict"] and "tools" not in payload
        data = json.loads(payload["input"])
        self.inputs.append(data)
        answer = {}
        for profile, rows in data["groups"].items():
            assert len(rows) == len({item["code"] for item in rows}) == 10
            checks = [
                {"code": item["code"], "source": 1 if item["sources"] else 0,
                 "summary": "核对风险" if item["sources"] else ""}
                for item in rows
            ]
            answer[profile] = {"checks": checks, "order": [row["code"] for row in rows[::-1][:6]]}
        self.change(answer)
        body = {
            "status": "completed", "model": payload["model"],
            "usage": {"input_tokens": 3200, "output_tokens": 1400,
                      "input_tokens_details": {"cached_tokens": 0, "cache_write_tokens": 0}},
            "output": [{"type": "message", "role": "assistant", "status": "completed",
                        "content": [{"type": "output_text", "text": json.dumps(answer)}]}],
        }
        return HttpResponse(200, json.dumps(body).encode())

    def rank(self, strategy, news=NO_NEWS, reviews=()):
        return self.ranking.rank(SLOTS[strategy], self.market, lambda: self.boards, news, reviews)


def test_one_request_each_reviews_the_whole_pool_and_recovers_both_targets(tmp_path, projections):
    day = _Day(tmp_path, projections)
    for strategy in SLOTS:
        locks = day.rank(strategy)
        assert {item.decision.profile for item in locks} == set(SCORING_PROFILE_IDS)
        assert not day.rank(strategy)
        submitted = day.inputs[-1]
        assert submitted["target"] == strategy.value and set(submitted["groups"]) == set(SCORING_PROFILE_IDS)
        for lock in locks:
            group = submitted["groups"][lock.decision.profile]
            assert {row.code for row in lock.decision.findings} == {row["code"] for row in group}
            assert lock.decision.order == tuple(row["code"] for row in group[::-1][:6])
            assert [item.rank for item in lock.items] == list(range(1, 7))
            assert all(item.target_probability is not None for item in lock.items)
    saved = day.journal.read(LOCK.date())
    assert len(saved) == 8 and not day.journal.read(LOCK.date() + timedelta(days=1))
    restored = ProfileRankings(day.source, SQLiteProfileRankings(day.journal.path))
    restored.restore(LOCK.date())
    for strategy in SLOTS:
        assert not restored.rank(SLOTS[strategy], day.market, lambda: day.boards, NO_NEWS, ())
    assert len(day.inputs) == 2
    for lock in saved:
        profile = lock.decision.profile
        source = day.projections[profile, lock.strategy]
        rebuilt = restored.project(profile, replace(source.local, observed_at=LOCK), source, day.policy)
        assert tuple(item.code for item in VisibleScoredSeats(rebuilt)) == lock.decision.order
        assert dict(rebuilt.input_versions)["astra_evidence"] == lock.evidence
    with SQLiteSession(day.journal.path) as db, SQLiteTransaction(db, immediate=True):
        db.run("UPDATE profile_orders SET digest='corrupt' WHERE strategy='tomorrow' AND profile='v2'")
    remaining = day.journal.read(LOCK.date())
    assert {(item.strategy, item.decision.profile) for item in remaining} == {
        (strategy, profile) for strategy in SLOTS for profile in SCORING_PROFILE_IDS
    } - {(Strategy.TOMORROW, "v2")}


def test_invalid_reserve_missing_check_and_cross_profile_picks_are_isolated(tmp_path, projections):
    day = _Day(tmp_path, projections)

    def broken(answer):
        answer["v1"]["checks"][-1]["source"] = 99
        answer["v1"]["checks"][-1]["summary"] = "越界"
        answer["v2"]["checks"].pop()
        answer["v3"]["order"][0] = "600999"

    day.change = broken
    locks = day.rank(Strategy.TOMORROW)
    assert [lock.decision.profile for lock in locks] == ["v5"]
    source = day.projections["v2", Strategy.TOMORROW]
    assert day.ranking.project("v2", source.local, source, day.policy) == source.local
    day.change = lambda _answer: None
    assert not day.rank(Strategy.TOMORROW)
    assert len(day.rank(Strategy.D25)) == 4
    assert len(day.inputs) == 2


def test_wait_for_an_eligible_cut_before_claiming_the_single_attempt(tmp_path, projections):
    day = _Day(tmp_path, projections)
    day.market.capture.capture(replace(SelectionBatch(day.rows, LOCK), used_fallback=True), LOCK, day.policy.hard_filter)
    assert not day.rank(Strategy.TOMORROW)
    day.clock += timedelta(seconds=3)
    day.market.capture.capture(SelectionBatch(day.rows, day.clock), day.clock, day.policy.hard_filter)
    assert len(day.rank(Strategy.TOMORROW)) == 4
    assert not day.rank(Strategy.TOMORROW)
    assert len(day.inputs) == 1


@pytest.mark.parametrize("failure", ("fallback", "late", "upper_limit"))
def test_no_admission_on_unusable_cut_late_result_or_price_limit_during_request(tmp_path, projections, failure):
    day = _Day(tmp_path, projections)
    if failure == "fallback":
        batch = replace(SelectionBatch(day.rows, LOCK), used_fallback=True)
        day.market.capture.capture(batch, LOCK, day.policy.hard_filter)

    def invalidate(answer):
        if failure == "late":
            day.clock = SLOTS[Strategy.TOMORROW].deadline_at
            return
        day.clock += timedelta(seconds=2)
        limited = {group["order"][0] for group in answer.values()}
        rows = []
        for row in day.rows:
            quote = replace(row.quote, source_time=day.clock, received_time=day.clock)
            if quote.code in limited:
                price = 12.82 if quote.board is Board.MAIN else 13.98
                quote = replace(quote, price=price, high=price, pct_change=10.04 if quote.board is Board.MAIN else 20.0)
            rows.append(replace(row, quote=quote, observed_at=day.clock))
        day.market.capture.capture(SelectionBatch(rows, day.clock), day.clock, day.policy.hard_filter)

    day.change = invalidate
    assert not day.rank(Strategy.TOMORROW)
    assert not day.rank(Strategy.TOMORROW)
    assert not day.journal.read(LOCK.date())
    assert len(day.inputs) == (0 if failure == "fallback" else 1)


@pytest.mark.parametrize("strategy", tuple(SLOTS))
def test_lock_published_to_each_index_then_limit_pauses_without_replacement_and_close_uses_current_prices(
    tmp_path, projections, strategy,
):
    day = _Day(tmp_path, projections)
    locks = day.rank(strategy)
    assert len(locks) == 4
    indexes = {key: UnifiedFreezeIndex() for key in SCORING_PROFILE_IDS}
    for key, index in indexes.items():
        assert index.publish(day.projections[key, strategy].local, expected_version=None).accepted
    day.ranking.publish(locks, indexes, day.market, UnifiedFreezeEventStream())
    for lock in locks:
        profile = lock.decision.profile
        published = indexes[profile].snapshot(strategy).current
        assert tuple(item.code for item in VisibleScoredSeats(published)) == lock.decision.order
        projection = day.projections[profile, strategy]
        close = replace(published, observed_at=CLOSE, sequence=published.sequence + 1)
        with pytest.raises(FreezeUnavailableError, match="closing_evidence_pending"):
            day.ranking.project(profile, close, projection, day.policy)
        first = lock.decision.order[0]
        quotes = tuple(
            replace(
                row.quote, source_time=CLOSE, received_time=CLOSE, high=14.0,
                price=(12.82 if row.quote.board is Board.MAIN else 13.98) if row.quote.code == first else 12.35,
            ) for row in day.rows
        )
        closing_rows = tuple(
            replace(row, quote=quote, observed_at=CLOSE) for row, quote in zip(day.rows, quotes, strict=True)
        )
        native = replace(
            projection.native_input, phase="close_fallback", evaluated_at=CLOSE, market_features=closing_rows,
            candidate_features=closing_rows, requested_codes=tuple(row.quote.code for row in closing_rows),
        )
        final = BuildScoredLocal(native, day.policy, sequence=close.sequence, runtime=_runtime(profile, strategy))
        first_quote = next(item for item in quotes if item.code == first)
        stale = replace(first_quote, price=12.35, data_version="a")
        corrected = replace(first_quote, received_time=CLOSE + timedelta(milliseconds=20))
        future = replace(stale, received_time=CLOSE + timedelta(seconds=2))
        projected = day.ranking.project(
            profile, replace(final.local, observed_at=CLOSE + timedelta(milliseconds=100)),
            replace(final, replay_market_quotes=(stale,), replay_directed_quotes=(corrected, future)), day.policy,
        )
        seats = VisibleScoredSeats(FormalScoredFreeze(projected))
        assert seats[0].quote.price == first_quote.price
        assert tuple(item.code for item in seats) == lock.decision.order
        assert seats[0].action is RecommendationAction.OBSERVE and seats[0].reason == "upper_price_limit"
        assert all(item.quote.source_time == CLOSE and item.quote.price == 12.35 for item in seats[1:])
    assert len(day.inputs) == 1


def test_new_risk_on_promoted_reserves_pauses_actions_without_reordering(tmp_path, projections):
    day = _Day(tmp_path, projections)
    lock = day.rank(Strategy.TOMORROW)[0]
    profile = lock.decision.profile
    source = day.projections[profile, lock.strategy]
    codes = lock.decision.order
    restrictions = {
        codes[0]: {"execution_restrictions": ("issuer_risk:regulatory_risk",)},
        codes[1]: {"is_one_price_limit": True},
        codes[2]: {"is_blacklisted": True},
    }
    assert not set(restrictions).intersection(item.code for item in VisibleScoredSeats(source.local))
    rows = tuple(
        replace(row, quote=replace(row.quote, **restrictions.get(row.quote.code, {}))) for row in day.rows
    )
    projection = replace(
        source, native_input=replace(source.native_input, market_features=rows),
        replay_market_quotes=tuple(row.quote for row in day.rows),
    )
    snapshot = day.ranking.project(profile, replace(source.local, observed_at=LOCK), projection, day.policy)
    seats = VisibleScoredSeats(snapshot)
    assert tuple(item.code for item in seats) == codes
    assert all(item.action is RecommendationAction.OBSERVE and item.reason == "locked_risk" for item in seats[:3])


def test_carry_forward_only_matches_one_profile_strategy_and_security(tmp_path, projections):
    day = _Day(tmp_path, projections)
    strategy = Strategy.TOMORROW
    board = day.projections["v2", strategy].local
    seat = VisibleScoredSeats(board)[0]
    url = "https://www.sse.com.cn/fixture"
    theme = HotspotTheme("公告", url, (HotspotStock(seat.code, seat.name, url),))
    news = HotspotView("current", HotspotSnapshot(OBSERVED, (theme,), "公告", "风险"))
    hint = SeatReview(
        ReviewSeat("v2", strategy, board.version, seat.rank, seat.code), OBSERVED,
        "pending_verification", url, "核验前次提示",
    )
    assert day.rank(strategy, news, (hint,))
    assert day.rank(Strategy.D25, news, (hint,))
    seen = [
        (data["target"], profile, row["code"])
        for data in day.inputs for profile, rows in data["groups"].items() for row in rows if row["earlier_hint"]
    ]
    assert seen == [("tomorrow", "v2", seat.code)]
