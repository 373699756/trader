from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import replace
from datetime import date, datetime, timedelta
from itertools import count

import pytest

from tests.helpers.recommendation.runtime.long_runtime import LongQuotes
from tests.helpers.shared.web_contract import NOW, WebContractClock, WebFreezeRecords
from trader.http_api.response.freeze_projection import SerializeFreezeView
from trader.infra.shutdown import ShutdownDeadline
from trader.recommendation.application.long_runtime import LongRuntime, LongRuntimeDependencies
from trader.recommendation.application.pipeline.freeze_publish.draft_index import UnifiedFreezeDraftIndex
from trader.recommendation.application.pipeline.freeze_publish.read_only_queries import UnifiedFreezeQueries
from trader.recommendation.application.pipeline.freeze_publish.snapshot_publisher import UnifiedFreezeIndex
from trader.recommendation.application.ports.long import LongRefreshRequest
from trader.recommendation.domain.market.long_review import LongReview
from trader.recommendation.domain.market.models import MarketQuote
from trader.recommendation.domain.publication.long_groups import (
    LongFilingEvidence,
    LongGroupDefinition,
    LongWatchItemDefinition,
)
from trader.recommendation.domain.publication.models import Strategy


class _Reviews:
    def __init__(self) -> None:
        self.calls: list[tuple[LongWatchItemDefinition, ...]] = []

    def review(
        self,
        items: tuple[LongWatchItemDefinition, ...],
        quotes: Mapping[str, MarketQuote],
        observed_at: datetime,
        *,
        quote_exclusions: frozenset[str],
    ) -> Mapping[str, LongReview]:
        assert not quote_exclusions
        self.calls.append(items)
        filing = items[1].filing
        assert filing is not None
        if len(self.calls) == 2:
            raise OSError(filing.source)
        passed = LongReview(
            "pass", ("财务符合条件",), observed_at.date(), report_date=filing.report_date,
            close_date=observed_at.date() - timedelta(days=1), close_price=11.5,
            tags=("负债率下降",), filing_verified_on=filing.verified_at.date(),
        )
        # An unsolicited result for another category must never appear in the response.
        return {
            "600001": passed,
            "600002": passed,
            "600003": LongReview("fail", ("现金流未达正值",), observed_at.date()),
        }


def test_long_review_preserves_members_and_live_quotes_when_evidence_becomes_unavailable(
    application_feature_factory,
) -> None:
    filing = LongFilingEvidence(
        date(2026, 6, 30), NOW - timedelta(days=4), NOW - timedelta(days=3), "private-filing-text",
    )
    items = (
        LongWatchItemDefinition("600003", "丙", "设备", date(2026, 7, 1), 9.5),
        LongWatchItemDefinition("600001", "甲", "材料", date(2026, 7, 2), 10.0),
        LongWatchItemDefinition("600002", "乙", "软件", date(2026, 7, 3), 11.0, filing),
    )
    groups = (
        LongGroupDefinition("设备组", "low_price_potential", ("600003",)),
        LongGroupDefinition("材料组", "future_growth", ("600001",)),
        LongGroupDefinition("软件组", "low_price_potential", ("600002",)),
    )
    first = NOW - timedelta(seconds=1)
    initial = tuple(application_feature_factory(item.code, first) for item in reversed(items))
    updated = tuple(
        replace(feature, quote=replace(feature.quote, source_time=NOW, received_time=NOW, price=12.1))
        for feature in initial
    )
    index = UnifiedFreezeIndex()
    reviews = _Reviews()
    runtime = LongRuntime(
        LongRuntimeDependencies(
            quotes=LongQuotes([initial, updated]), reviews=reviews, index=index, now=lambda: NOW,
            next_sequence=count(1).__next__, quote_max_age_seconds=30,
        ),
        config_version="test-config", watchlist_version="test-list", items=items, groups=groups,
    )
    queries = UnifiedFreezeQueries(index, UnifiedFreezeDraftIndex(), WebFreezeRecords(), WebContractClock())
    runtime.start()
    try:
        for observed_at, price in ((first, 12.0), (NOW, 12.1)):
            assert runtime.offer_refresh(LongRefreshRequest(observed_at, "morning_main"))
            assert runtime.wait_idle(2)
            payload = SerializeFreezeView(queries.current(Strategy.LONG))
            assert filing.source not in json.dumps(payload, ensure_ascii=False, allow_nan=False)
            assert payload["score_status"] == "not_applicable"
            rows = payload["items"]
            assert isinstance(rows, list)
            assert [row["code"] for row in rows] == [item.code for item in items]
            for row, item in zip(rows, items, strict=True):
                assert row["selection_anchor"] == {"date": item.selected_on.isoformat(), "price": item.selection_price}
                assert row["selection_to_now_pct"] == pytest.approx((price / item.selection_price - 1) * 100)
                assert row["quote"]["status"] == "live"
                assert row["quote"]["price"] == price
            assert "long_review" not in rows[1]
            left, right = rows[0]["long_review"], rows[2]["long_review"]
            if observed_at == first:
                assert (left["status"], right["status"]) == ("fail", "pass")
                assert left["reasons"] == ["现金流未达正值"]
                assert right["tags"] == ["负债率下降"]
                assert right["close_price"] == 11.5
                assert right["filing_verified_on"] == filing.verified_at.date().isoformat()
            else:
                for result in (left, right):
                    assert result["status"] == "pending"
                    assert result["reasons"] and result["tags"] == []
                    assert result["filing_verified_on"] is None
        assert reviews.calls == [(items[0], items[2])] * 2
    finally:
        assert runtime.stop(wait=True, deadline=ShutdownDeadline.start(2)).completed
