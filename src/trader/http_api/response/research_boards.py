"""The public fields of the two research boards. Keep source identities private."""

from trader.recommendation.application.research_boards import ResearchBoards
from trader.recommendation.domain.publication.models import Strategy
from trader.recommendation.domain.v6_ranking import V6Seat


def _seat(row: V6Seat) -> dict[str, object]:
    return {
        "rank": row.rank, "code": row.code, "board": row.board, "industry": row.industry,
        "price": row.price, "amount": row.amount, "score": row.score,
        "quote_source_time": row.quote_source_time.isoformat(),
        "local_score": row.local_score, "v1_probability": row.v1_probability,
        "v2_probability": row.v2_probability, "v3_probability": row.v3_probability,
        "v3_ranking_score": row.v3_ranking_score, "local_percentile": row.local_percentile,
        "v1_percentile": row.v1_percentile, "v2_percentile": row.v2_percentile,
        "v3_percentile": row.v3_percentile, "disposition": row.disposition,
        "execution_gate": row.execution_gate,
    }


def ProjectResearchBoards(strategy: Strategy, views: ResearchBoards) -> dict[str, object]:
    v6: dict[str, object] = {
        "status": views.v6.status, "trade_date": views.v6.trade_date.isoformat() if views.v6.trade_date else None,
    }
    v8: dict[str, object] = {
        "status": views.v8.status, "trade_date": views.v8.trade_date.isoformat() if views.v8.trade_date else None,
    }
    ranking = views.v6.result
    if views.v6.failure:
        v6["failure"] = views.v6.failure
    if ranking is not None:
        v6.update({
            "observed_at": ranking.observed_at.isoformat(), "common_count": ranking.common_count,
            "population_count": ranking.population_count, "seats": [_seat(row) for row in ranking.seats],
        })
    daily = views.v8.result
    if daily is not None:
        v8.update({
            "observed_at": daily.observed_at.isoformat(), "generated_at": daily.generated_at.isoformat(),
            "previous_date": daily.previous_date.isoformat() if daily.previous_date else None,
            "universe_size": daily.basket.universe_size,
            "positions": [
                {"code": item.code, "industry": item.industry, "score": item.score, "price": item.price,
                 "weight": item.weight, "rank": item.rank, "reason": item.reason}
                for item in daily.basket.positions
            ],
            "exits": [{"code": exit_row.code, "reason": exit_row.reason} for exit_row in daily.basket.exits],
        })
    return {"strategy": strategy.value, "v6": v6, "v8": v8}


__all__ = ["ProjectResearchBoards"]
