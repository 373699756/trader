"""Public, shared market research fields. Provider diagnostics stay private."""

from __future__ import annotations

import math
import re

from trader.recommendation.domain.evidence.hotspots import HOTSPOT_SOURCE_DOMAINS, HotspotView
from trader.recommendation.domain.evidence.seat_review import SeatReview
from trader.recommendation.domain.publication.models import Strategy
from trader.recommendation.domain.selection.current import ResearchCurrent, ResearchQuote, ResearchStatus

_ORIGINAL = re.compile(
    r"https://(?:[A-Za-z0-9-]+\.)*(?:" + "|".join(map(re.escape, HOTSPOT_SOURCE_DOMAINS))
    + r")(?::443)?(?:/[^\s\\]*)?", re.ASCII | re.IGNORECASE,
)


def _trusted_link(url: str) -> bool:
    return isinstance(url, str) and len(url) <= 2048 and url.isprintable() and _ORIGINAL.fullmatch(url) is not None


def SerializeHotspots(view: HotspotView | None) -> dict[str, object]:
    empty: dict[str, object] = {
        "status": "unavailable", "updated_at": None, "themes": [], "judgment": "", "risk": "",
    }
    if view is not None and view.reason == "news_context_unavailable":
        empty["reason"] = "news_context_unavailable"
    if view is None or view.status not in ("current", "stale") or view.snapshot is None:
        return empty
    snapshot = view.snapshot
    if not 1 <= len(snapshot.themes) <= 6 or snapshot.updated_at.utcoffset() is None:
        return empty
    themes = []
    seen: set[str] = set()
    for theme in snapshot.themes:
        if not _trusted_link(theme.source_url):
            continue
        stocks = []
        for item in theme.stocks:
            if len(seen) >= 2:
                break
            if not _trusted_link(item.source_url) or not re.fullmatch("[0-9]{6}", item.code) or item.code in seen:
                continue
            seen.add(item.code)
            stocks.append({"code": item.code, "name": item.name, "source_url": item.source_url})
        themes.append({"name": theme.name, "source_url": theme.source_url, "stocks": stocks})
    if not themes:
        return empty
    return {
        "status": view.status, "updated_at": snapshot.updated_at.isoformat(), "themes": themes,
        "judgment": snapshot.judgment, "risk": snapshot.risk,
    }


def _finite(value: float | None) -> float | None:
    return value if value is not None and math.isfinite(value) else None


def _quote(value: ResearchQuote | None) -> dict[str, object]:
    if value is None:
        return {"status": "missing"}
    quote = value.quote
    return {
        "status": value.freshness, "source_time": quote.source_time.isoformat(), "source": quote.source,
        "price": quote.price, "pct_change": _finite(quote.pct_change), "amount": _finite(quote.amount),
        "turnover_rate": _finite(quote.turnover_rate), "market_cap": _finite(quote.market_cap),
        "industry": quote.industry, "unverified_st": value.unverified_st,
    }


def _review(item: SeatReview) -> dict[str, object] | None:
    if item.status != "pending_verification":
        return None
    article = _trusted_link(item.source)
    if not article and not re.fullmatch("[a-z][a-z0-9_]{0,79}", item.source):
        return None
    return {
        "profile": item.seat.profile, "strategy": item.seat.strategy.value, "snapshot": item.seat.snapshot,
        "rank": item.seat.rank, "code": item.seat.code, "observed_at": item.observed_at.isoformat(),
        "status": item.status, "summary": item.summary,
        "source_url": item.source if article else None, "risk_code": None if article else item.source,
    }


def SerializeResearchCurrent(current: ResearchCurrent) -> dict[str, object]:
    view = current.selection
    quotes = {row.quote.code: row for row in current.quotes}
    errors = dict(view.errors)
    boards: dict[str, object] = {}
    for strategy in (Strategy.TOMORROW, Strategy.D25):
        original = next((item for item in view.originals if item.strategy is strategy), None)
        if original is None or original.published_at.date() != view.trade_date:
            reason = errors.get(strategy, "no_original")
            if reason not in {
                "journal_unavailable", "coverage_not_authorized", "market_incomplete", "scan_incomplete",
                "wrong_target", "late_selection", "no_candidates", "evidence_unavailable", "no_original",
                "coverage_incomplete", "selection_unavailable", "outside_final_window", "outside_scan_window",
                "selection_limits_changed", "duplicate_selection", "outside_selection_input", "unverified_source",
                "invalid_rank", "invalid_selection_size", "board_limit",
            }:
                reason = "selection_unavailable"
            status = "missing" if reason == "no_original" else "unavailable"
            boards[strategy.value] = {"status": status, "reason": reason, "items": []}
            continue
        boards[strategy.value] = {
            "status": "published", "published_at": original.published_at.isoformat(),
            "publication_id": original.digest, "news_status": original.news_status,
            "coverage": {
                "total": original.total, "eligible": original.eligible,
                "covered": original.covered, "batches": original.batch_count,
            },
            "items": [{
                "rank": seat.rank, "code": seat.code, "name": seat.name, "board": seat.board.value,
                "reason": seat.reason, "risk": seat.risk,
                "unverified_st": seat.unverified_st,
                "source_url": seat.source if _trusted_link(seat.source) else None,
                "original_price": seat.price, "original_time": seat.source_time.isoformat(),
                "original_source": seat.quote_source, "quote": _quote(quotes.get(seat.code)),
            } for seat in original.seats],
        }
    reviews = [review for item in current.reviews if (review := _review(item)) is not None]
    return {"source": "gpt", "trade_date": view.trade_date.isoformat(), "boards": boards, "reviews": reviews}


def SerializeResearchStatus(status: ResearchStatus) -> dict[str, object]:
    def schedule(minute: int) -> str:
        return f"{minute // 60:02d}:{minute % 60:02d}"

    news = status.news
    return {
        "role": "primary" if status.primary else "preview",
        "enabled": status.enabled, "throughput_verified": status.throughput_verified,
        "trade_date": status.selection.trade_date.isoformat(),
        "hotspots": {
            "status": news.status,
            "updated_at": news.snapshot.updated_at.isoformat() if news.snapshot is not None else None,
            "reason": news.reason if news.reason in {"journal_unavailable", "news_context_unavailable"} else None,
        },
        "times": {
            "scan": schedule(status.market_scan_time), "final": schedule(status.final_selection_time),
            "publish": schedule(status.publish_time), "cutoff": schedule(status.request_cutoff),
        },
        "boards": {
            item.strategy.value: {
                "published_at": item.published_at.isoformat(), "publication_id": item.digest,
                "total": item.total, "eligible": item.eligible, "covered": item.covered,
            } for item in status.selection.originals
        },
    }


__all__ = ["SerializeHotspots", "SerializeResearchCurrent", "SerializeResearchStatus"]
