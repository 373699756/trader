"""Synthetic full-market cuts independent of local scoring and live issuer data."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import replace
from datetime import datetime

from tests.helpers.recommendation.market_data import BuildMarketQuote
from tests.helpers.recommendation.pipeline_helpers import ObservedMarketBatch
from trader.recommendation.application.ports.market_data import FullMarketFeatureBatch
from trader.recommendation.application.runtime.schedule import SHANGHAI
from trader.recommendation.domain.candidate.filters import BoardForCode
from trader.recommendation.domain.market.eligibility import IssuerPopulation
from trader.recommendation.domain.market.models import FeatureSnapshot
from trader.recommendation.domain.market.static import StaticIssuer, StaticMarketReference

SCAN = datetime(2027, 1, 4, 14, 25, tzinfo=SHANGHAI)


def SelectionFeatures(count: int, now: datetime = SCAN) -> list[FeatureSnapshot]:
    prefixes = ("600", "601", "603", "605", "300")
    result = []
    for index in range(count):
        code = f"{prefixes[index // 1000]}{index % 1000:03d}"
        quote = replace(
            BuildMarketQuote(code), board=BoardForCode(code), source_time=now, received_time=now,
        )
        result.append(FeatureSnapshot(quote, {"amount_median_20d": 90e6}, now, history_days=20))
    return result


def SelectionBatch(features: Sequence[FeatureSnapshot], now: datetime = SCAN) -> FullMarketFeatureBatch:
    batch = ObservedMarketBatch(features, now)
    quotes = tuple(feature.quote for feature in features)
    records = tuple(StaticIssuer(
        quote.code, quote.name, quote.board, quote.exchange, None, False, False,
    ) for quote in quotes)
    published = now.replace(hour=8, minute=0, second=0, microsecond=0)
    population = IssuerPopulation(
        StaticMarketReference(records, "fixture", published), (), frozenset(), frozenset({"600000"}),
    )
    return replace(batch, issuer_eligibility=replace(batch.issuer_eligibility, population=population), raw_quotes=quotes)
