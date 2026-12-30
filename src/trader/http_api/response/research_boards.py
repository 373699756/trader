"""Public fields of the research boards. Keep source identities private."""

from datetime import date, datetime, time

from trader.recommendation.application.research_boards import ResearchBoards
from trader.recommendation.domain.market.models import MarketQuote
from trader.recommendation.domain.market.return_probabilities import ReturnProbabilities
from trader.recommendation.domain.market.static import StaticIssuer
from trader.recommendation.domain.publication.models import Strategy
from trader.recommendation.domain.v6_ranking import V6_BASE_PROFILES, CountDownsideVotes, V6Seat
from trader.recommendation.domain.v9 import V9Seat


def ProjectV6Votes(voters: tuple[ReturnProbabilities, ...]) -> dict[str, object]:
    if not voters:
        return {}
    return {
        "downside_votes": CountDownsideVotes(tuple(voter.downside_probability for voter in voters)),
        "voters": [
            {
                "profile": profile,
                "downside_probability": voter.downside_probability,
                "neutral_probability": voter.neutral_probability,
                "target_probability": voter.target_probability,
            }
            for profile, voter in zip(V6_BASE_PROFILES, voters, strict=True)
        ],
    }


def _market(
    quote: MarketQuote | None, issuer: StaticIssuer | None, day: date, earliest: datetime,
) -> dict[str, object] | None:
    if quote is None or quote.source_time.astimezone(earliest.tzinfo).date() != day:
        return {"name": issuer.name, "board": issuer.board.value} if issuer else None
    name = quote.name if quote.name.strip() or issuer is None else issuer.name
    fields: dict[str, object] = {"name": name, "board": quote.board.value}
    if quote.source_time >= earliest and quote.price is not None and quote.price > 0:
        fields.update(price=quote.price, pct_change=quote.pct_change, turnover_rate=quote.turnover_rate,
                      amount=quote.amount, market_cap=quote.market_cap, source_time=quote.source_time.isoformat())
    return fields


def _seat(row: V6Seat, quote: MarketQuote | None, issuer: StaticIssuer | None, day: date) -> dict[str, object]:
    return {
        "rank": row.rank, "code": row.code, "board": row.board, "industry": row.industry,
        "market": _market(quote, issuer, day, row.quote_source_time),
        "price": row.price, "amount": row.amount, "score": row.score,
        "quote_source_time": row.quote_source_time.isoformat(),
        "local_score": row.local_score, "v1_probability": row.v1_probability,
        "v2_probability": row.v2_probability, "v3_probability": row.v3_probability,
        "v3_ranking_score": row.v3_ranking_score, "local_percentile": row.local_percentile,
        "v1_percentile": row.v1_percentile, "v2_percentile": row.v2_percentile,
        "v3_percentile": row.v3_percentile, "disposition": row.disposition,
        "execution_gate": row.execution_gate,
        **ProjectV6Votes(row.voters),
    }


def ProjectV9Signals(seat: V9Seat) -> dict[str, object]:
    return {
        "predicted_return": seat.candidate.predicted_return, "risk_probability": seat.candidate.risk_probability,
        "return_percentile": seat.return_percentile, "rank_percentile": seat.rank_percentile,
        "safety_percentile": seat.safety_percentile,
    }


def _v9_seat(seat: V9Seat, quote: MarketQuote | None, issuer: StaticIssuer | None, day: date) -> dict[str, object]:
    row = seat.candidate
    return {
        "rank": seat.rank, "code": row.code, "board": row.board, "industry": row.industry,
        "market": _market(quote, issuer, day, row.quote_source_time) or {"name": row.name, "board": row.board},
        "price": row.price, "amount": row.amount, "score": seat.score,
        "quote_source_time": row.quote_source_time.isoformat(),
        "disposition": row.disposition, "execution_gate": row.execution_gate,
        **ProjectV9Signals(seat),
    }


def ProjectResearchBoards(strategy: Strategy, views: ResearchBoards) -> dict[str, object]:
    v6: dict[str, object] = {
        "status": views.v6.status, "trade_date": views.v6.trade_date.isoformat() if views.v6.trade_date else None,
    }
    v8: dict[str, object] = {
        "status": views.v8.status, "trade_date": views.v8.trade_date.isoformat() if views.v8.trade_date else None,
    }
    ranking = views.v6.result
    issuers = {issuer.code: issuer for issuer in views.issuers}
    if views.v6.failure:
        v6["failure"] = views.v6.failure
    if ranking is not None:
        quotes = {quote.code: quote for quote in views.v6.quotes}
        generated = ranking.generated_at.isoformat() if ranking.generated_at else None
        if views.v6.status == "closed":
            v6.update(frozen=True, frozen_at=generated)
        v6.update({
            "observed_at": ranking.observed_at.isoformat(), "common_count": ranking.common_count,
            "generated_at": generated, "percentile_count": ranking.percentile_count,
            **({"veto_count": ranking.veto_count} if ranking.veto_count is not None else {}),
            "population_count": ranking.population_count,
            "seats": [_seat(row, quotes.get(row.code), issuers.get(row.code), ranking.trade_date) for row in ranking.seats],
        })
    daily = views.v8.result
    if views.v8.failure:
        v8["failure"] = views.v8.failure
    if views.v8.missing_days:
        v8["missing_days"] = dict(views.v8.missing_days)
    if daily is not None:
        quotes = {quote.code: quote for quote in views.v8.quotes}
        close = datetime.combine(daily.trade_date, time(15), tzinfo=daily.generated_at.tzinfo)
        anchors = {item.code: item for item in daily.close.anchors} if daily.close else {}
        quote_times = dict(views.v8.quote_times)
        if daily.close is not None:
            quote_times = {anchor.code: anchor.source_time for anchor in daily.close.anchors}
            v8.update(
                frozen=True, frozen_at=daily.generated_at.isoformat(),
                signal_at=daily.close.signal_at.isoformat() if daily.close.signal_at else None,
            )
        markets = {}
        for item in daily.basket.positions:
            market = _market(
                quotes.get(item.code), issuers.get(item.code), daily.trade_date, quote_times.get(item.code, close),
            )
            anchor = anchors.get(item.code)
            if anchor and (market is None or "price" not in market):
                market = {
                    "name": anchor.name, "board": anchor.board, "price": item.price,
                    "pct_change": anchor.pct_change, "source_time": anchor.source_time.isoformat(),
                }
            markets[item.code] = market
        v8.update({
            "factor_source": "daily" if views.v8.status == "closed" and daily.close is None else "local_estimate",
            "observed_at": daily.observed_at.isoformat(), "generated_at": daily.generated_at.isoformat(),
            "previous_date": daily.previous_date.isoformat() if daily.previous_date else None,
            "universe_size": daily.basket.universe_size,
            "positions": [
                {"code": item.code, "industry": item.industry, "score": item.score, "price": item.price,
                 "market": markets[item.code],
                 "quote_source_time": quote_times.get(item.code, close).isoformat(),
                 "weight": item.weight, "rank": item.rank, "reason": item.reason}
                for item in daily.basket.positions
            ],
            "exits": [{"code": exit_row.code, "reason": exit_row.reason} for exit_row in daily.basket.exits],
        })
    v9: dict[str, object] = {
        "status": views.v9.status, "trade_date": views.v9.trade_date.isoformat() if views.v9.trade_date else None,
    }
    if views.v9.failure:
        v9["failure"] = views.v9.failure
    local = views.v9.result
    if local:
        quotes = {quote.code: quote for quote in views.v9.quotes}
        if views.v9.status == "closed":
            v9.update(frozen=True, frozen_at=local.generated_at.isoformat())
        v9.update({
            "observed_at": local.observed_at.isoformat(), "generated_at": local.generated_at.isoformat(),
            "trained_at": local.trained_at.isoformat(), "source_cutoff": local.source_cutoff.isoformat(),
            "population_count": local.population_count, "common_count": local.common_count,
            "seats": [_v9_seat(row, quotes.get(row.code), issuers.get(row.code), local.trade_date) for row in local.seats],
        })
    return {"strategy": strategy.value, "v6": v6, "v8": v8, "v9": v9}


__all__ = ["ProjectResearchBoards", "ProjectV6Votes", "ProjectV9Signals"]
