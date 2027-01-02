"""Synthetic full-market cuts independent of local scoring and live issuer data."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import replace
from datetime import datetime

from tests.helpers.recommendation.market_data import BuildMarketQuote
from tests.helpers.recommendation.pipeline_helpers import ObservedMarketBatch
from trader.infra.openai.contracts import OpenAIRequest
from trader.recommendation.application.ports.market_data import FullMarketFeatureBatch
from trader.recommendation.application.runtime.market_selection import (
    SelectionChoice,
    SelectionInput,
    SelectionViolation,
)
from trader.recommendation.application.runtime.schedule import SHANGHAI
from trader.recommendation.domain.candidate.filters import BoardForCode
from trader.recommendation.domain.market.eligibility import IssuerPopulation
from trader.recommendation.domain.market.models import FeatureSnapshot
from trader.recommendation.domain.market.static import StaticIssuer, StaticMarketReference
from trader.recommendation.domain.publication.models import Strategy
from trader.recommendation.domain.selection.gpt_market import SelectionStock
from trader.recommendation.infra.market_data import gpt_selection

SCAN = datetime(2027, 1, 4, 14, 25, tzinfo=SHANGHAI)


def SelectionFeatures(count: int, now: datetime = SCAN) -> list[FeatureSnapshot]:
    prefixes = ("600", "601", "603", "605", "300")
    result = []
    for index in range(count):
        code = f"{prefixes[index // 1000]}{index % 1000:03d}"
        quote = replace(
            BuildMarketQuote(code), board=BoardForCode(code), previous_close=11.65, source_time=now, received_time=now,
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


def SelectionProbe(
    task: str, target: Strategy | None = None,
) -> tuple[OpenAIRequest, Callable[[object], tuple[SelectionChoice, ...]]]:
    """Construct one synthetic contract probe. No client, credentials, I/O or trading task IDs."""
    if target not in (None, Strategy.TOMORROW, Strategy.D25):
        raise ValueError("invalid_probe_target")
    count = 100 if target is None else 92
    at = SCAN if target is None else SCAN.replace(minute=42)
    stocks: list[SelectionStock] = []
    nominations: list[SelectionChoice] = []
    for index in range(count):
        code = f"{600 if index % 2 else 688}{index:03d}"
        stock = SelectionStock(
            code, f"模拟股份{index:03d}", BoardForCode(code), f"模拟行业{index % 7}", index == 0,
            "synthetic", at, at, 12.0 + index, round((index % 13 - 6) / 2, 2),
            300_000_000.0 + index * 1_000_000.0, 2.0 + index % 9, 1.0 + index % 3,
            30_000_000_000.0 + index * 10_000_000.0, 0.0, None, (), (),
            1.5, 3.4, 2.9, -4.7, 150_000_000, 62.0, 0.3,
        )
        stocks.append(stock)
        if target is not None:
            original = replace(stock, source_time=SCAN, received_time=SCAN)
            nominations.append(SelectionChoice(
                target, code, 0, "模拟量价活跃，成交规模较大。", "模拟行情波动，注意追高风险。", original.quote_id,
            ))
    kind = "scan" if target is None else target.value
    batch = SelectionInput(f"synthetic.{task}.{kind}", at, tuple(stocks), None, 6, target, tuple(nominations))
    request = replace(gpt_selection._request(batch), max_attempts=1, use_protected=False)

    def parse(raw: object) -> tuple[SelectionChoice, ...]:
        choices = gpt_selection._parse_scan(raw) if target is None else gpt_selection._parse_final(raw)
        issue = SelectionViolation(batch, choices)
        if issue:
            raise ValueError(issue)
        return choices

    return request, parse
