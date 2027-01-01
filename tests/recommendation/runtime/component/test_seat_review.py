import json
from dataclasses import replace
from datetime import timedelta
from unittest.mock import Mock

import pytest

from tests.helpers.recommendation.publication.freeze_identity import NOW, BuildScoredFreeze
from tests.helpers.recommendation.publication.freeze_queries import BuildFreezeItem
from tests.helpers.shared.configuration import RuntimeSettingsFixture
from trader.infra.openai.contracts import OpenAIModel, OpenAIResult
from trader.recommendation.application.runtime.gpt_schedule import GptSlot, GptTask
from trader.recommendation.domain.evidence.hotspots import HotspotSnapshot, HotspotStock, HotspotTheme, HotspotView
from trader.recommendation.domain.publication.models import RecommendationAction, Strategy
from trader.recommendation.domain.scoring.profile_identity import SCORING_PROFILE_IDS
from trader.recommendation.infra.market_data.seat_review import BuildSeatReviewRunner

FIRST = GptSlot(GptTask.FIRST_REVIEW, NOW.replace(minute=35), NOW.replace(minute=57))
SECOND = GptSlot(GptTask.SECOND_REVIEW, NOW.replace(minute=50), FIRST.deadline_at)
EMPTY = HotspotView("unavailable", None)


def _boards(*, duplicate=False):
    result = []
    for profile in SCORING_PROFILE_IDS:
        for strategy in (Strategy.TOMORROW, Strategy.D25):
            items = tuple(
                replace(BuildFreezeItem(
                    str(600000 + (0 if duplicate else len(result) * 6) + rank),
                    RecommendationAction.EXECUTABLE, rank=rank, final_score=90 - rank,
                ), risk_codes=("risk_a",) if rank == 1 else ())
                for rank in range(1, 7)
            )
            result.append((profile, replace(BuildScoredFreeze(strategy), items=items)))
    return tuple(result)


class _Scenario:
    def __init__(self, *, duplicate=False):
        self.now = NOW
        self.boards = _boards(duplicate=duplicate)
        self.client = Mock()
        self.client.respond.side_effect = self.respond
        self.runner = BuildSeatReviewRunner(
            self.client, lambda: self.boards, RuntimeSettingsFixture().gpt_schedule, lambda: self.now, lambda: 0.0,
        )

    def respond(self, request, *, deadline, parse):
        assert request.model == OpenAIModel.TERRA
        assert request.use_protected and not request.search_domains and request.max_search_calls == 0
        assert deadline > 0
        stocks = json.loads(request.input_text)["issuers"]
        assert 1 <= len(stocks) <= 4
        findings = json.loads(request.schema_json)["properties"]["findings"]
        assert findings["minItems"] == findings["maxItems"] == len(stocks)
        variants = [item["properties"] for item in findings["items"]["anyOf"]]
        assert {item["code"]["enum"][0] for item in variants} == {stock["code"] for stock in stocks}
        for item in variants:
            if item["source"]["enum"] == [""]:
                assert item["summary"]["enum"] == [""]
            else:
                assert item["summary"]["minLength"] == 1
        return OpenAIResult(parse({"findings": [
            {"code": stock["code"], "source": "risk_a", "summary": "待核"} for stock in stocks
        ]}))


def test_full_board_review_never_creates_actions_or_uses_another_issuers_sources():
    scenario = _Scenario()
    versions = [board.version for _, board in scenario.boards]
    assert scenario.runner.review(FIRST, EMPTY)
    assert not scenario.runner.review(FIRST, EMPTY)
    assert scenario.client.respond.call_count == 12
    rows = scenario.runner.read(NOW.date())
    assert len(rows) == 48
    assert sum(item.status == "pending_verification" for item in rows) == 8
    assert all(item.failure == "review_source_unverified" for item in rows if item.seat.rank > 1)
    assert [board.version for _, board in scenario.boards] == versions
    assert not scenario.runner.progress(NOW.date(), EMPTY).review_changed
    scenario.now = SECOND.scheduled_at
    assert not scenario.runner.review(SECOND, EMPTY)
    assert scenario.client.respond.call_count == 12
    assert not scenario.runner.read(NOW.date() + timedelta(days=1))


def test_duplicate_seats_share_one_request_per_code_and_only_new_event_is_checked():
    scenario = _Scenario(duplicate=True)
    assert scenario.runner.review(FIRST, EMPTY)
    assert len(scenario.runner.read(NOW.date())) == 48
    assert scenario.client.respond.call_count == 2
    url = "https://www.sse.com.cn/fixture"
    theme = HotspotTheme("公告", url, (HotspotStock("600001", "样例", url),))
    news = HotspotView("current", HotspotSnapshot(NOW, (theme,), "判断", "提醒"))
    scenario.now = SECOND.scheduled_at
    assert scenario.runner.progress(NOW.date(), news).review_changed
    assert scenario.runner.review(SECOND, news)
    assert not scenario.runner.review(SECOND, news)
    assert scenario.client.respond.call_count == 3
    last = json.loads(scenario.client.respond.call_args.args[0].input_text)
    assert last["issuers"][0]["news"] == [{"topic": "公告", "source_url": url}]
    rows = scenario.runner.read(NOW.date())
    assert len(rows) == 48
    updated = tuple(item for item in rows if item.observed_at == scenario.now)
    assert len(updated) == 8 and {item.seat.code for item in updated} == {"600001"}
    assert all(item.observed_at == NOW for item in rows if item.seat.code != "600001")


@pytest.mark.parametrize("failure", ["late", "unavailable", "duplicate", "authentication", "temporary_limit"])
def test_review_fails_closed_on_invalid_or_late_replies(failure):
    scenario = _Scenario(duplicate=True)

    def respond(request, *, deadline, parse):
        if failure == "late":
            scenario.now = FIRST.deadline_at
        elif failure == "duplicate":
            with pytest.raises(ValueError):
                parse({"findings": [{"code": "600001", "source": "", "summary": ""}] * 4})
        return OpenAIResult(error=failure)

    scenario.client.respond.side_effect = respond
    assert scenario.runner.review(FIRST, EMPTY) == (failure != "late")
    rows = scenario.runner.read(NOW.date())
    assert len(rows) == (0 if failure == "late" else 48)
    assert all(item.status == "unavailable" and not item.summary for item in rows)
    if failure in {"authentication", "temporary_limit"}:
        assert scenario.client.respond.call_count == 1
