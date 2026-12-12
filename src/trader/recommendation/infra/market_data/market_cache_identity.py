"""Market cache identities, population selection and quote age summaries."""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from datetime import datetime

from trader.infra.cache_contracts import CacheRequestKey, RequestKey
from trader.infra.serialization.canonical import ContentHash
from trader.recommendation.domain.market.models import MarketQuote
from trader.recommendation.domain.market.tail import MinuteBar
from trader.recommendation.infra.normalization.merge_quote import SourceName, SourcePriority


def BuildReferenceEpoch(versions: Mapping[str, str]) -> str:
    """Return the single immutable identity for the active static reference set."""

    return f"reference:{tuple(sorted(versions.items()))!r}"


def BuildSourceBatchIdentity(
    dataset: str,
    subjects: Sequence[str],
    observed_at: datetime,
    **options: object,
) -> CacheRequestKey:
    payload = {
        "dataset": dataset,
        "subjects": sorted(set(subjects)),
        "observed_at": observed_at,
        "options": options,
    }
    return RequestKey(payload)


def SelectHistoryPopulationCodes(quotes: Sequence[MarketQuote]) -> tuple[str, ...]:
    """Return the full supported population before candidate ranking limits apply."""
    board_order = {"main": 0, "chinext": 1, "star": 2}
    eligible = {
        quote.code: quote
        for quote in quotes
        if not quote.is_suspended
        and quote.price is not None
        and math.isfinite(quote.price)
        and quote.price > 0
        and _history_board(quote.code) in board_order
    }
    return tuple(
        quote.code
        for quote in sorted(
            eligible.values(),
            key=lambda quote: (
                board_order[_history_board(quote.code)],
                quote.industry or "unknown",
                quote.code,
            ),
        )
    )


def _history_board(code: str) -> str:
    if code.startswith(("000", "001", "002", "003", "600", "601", "603", "605")):
        return "main"
    if code.startswith(("300", "301")):
        return "chinext"
    if code.startswith(("688", "689")):
        return "star"
    return "unsupported"


def NormalizeMarketCodes(codes: Sequence[str]) -> tuple[str, ...]:
    return tuple(dict.fromkeys(code for code in codes if len(code) == 6 and code.isdigit()))


def AddActionRestriction(
    restrictions: dict[str, set[str]] | None,
    code: str,
    reason: str,
) -> None:
    if restrictions is not None:
        restrictions.setdefault(code, set()).add(reason)


def BuildQuoteVersion(quote: MarketQuote) -> tuple[datetime, datetime, int, str, str]:
    source = SourceName(quote.source)
    return (
        quote.source_time,
        quote.received_time,
        SourcePriority(source),
        source,
        quote.data_version,
    )


def SummarizeQuoteAges(quotes: Sequence[MarketQuote], measured_at: datetime) -> Mapping[str, object]:
    if not quotes:
        return {
            "sample_count": 0,
            "p50_seconds": None,
            "p95_seconds": None,
            "maximum_seconds": None,
            "latest_source_time": None,
        }
    ages = sorted(quote.age_seconds(measured_at) for quote in quotes)
    return {
        "sample_count": len(ages),
        "p50_seconds": round(ages[max(0, math.ceil(len(ages) * 0.50) - 1)], 3),
        "p95_seconds": round(ages[max(0, math.ceil(len(ages) * 0.95) - 1)], 3),
        "maximum_seconds": round(ages[-1], 3),
        "latest_source_time": max(quote.source_time for quote in quotes).isoformat(),
    }


def BuildMinuteVersion(bars: Sequence[MinuteBar]) -> tuple[float, float]:
    return max(
        ((bar.source_time.timestamp(), bar.received_time.timestamp()) for bar in bars),
        default=(float("-inf"), float("-inf")),
    )


def MinuteContentVersion(bars: Sequence[MinuteBar]) -> str:
    """Identify normalized minute facts without polling or delivery timestamps."""
    facts = [
        (
            bar.source_time.timestamp(),
            bar.source,
            bar.close if math.isfinite(bar.close) else None,
            bar.volume if bar.volume is not None and math.isfinite(bar.volume) else None,
        )
        for bar in sorted(bars, key=lambda item: (item.source_time, item.source, repr(item.close), repr(item.volume)))
    ]
    return f"intraday:{ContentHash(facts)}"


def AsDatetime(raw: object) -> datetime | None:
    if raw is None:
        return None
    if not isinstance(raw, str) or not raw:
        raise ValueError("received_at must be ISO-8601 string or null")
    value = datetime.fromisoformat(raw)
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("received_at must be timezone-aware")
    return value


__all__ = [
    "BuildReferenceEpoch",
    "BuildSourceBatchIdentity",
    "SelectHistoryPopulationCodes",
    "NormalizeMarketCodes",
    "AddActionRestriction",
    "BuildQuoteVersion",
    "SummarizeQuoteAges",
    "BuildMinuteVersion",
    "MinuteContentVersion",
    "AsDatetime",
]
