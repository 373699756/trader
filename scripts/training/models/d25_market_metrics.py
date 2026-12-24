"""Paired D25 daily diagnostics with separate denominators for hits, prices and benchmark excess."""

from __future__ import annotations

from statistics import fmean

from trader.training.domain.evaluation.frozen_baseline import BASELINE_SEATS
from trader.training.domain.evaluation.selection_experiment import SELECTION_COST_BPS
from trader.training.domain.evaluation.study_selection import SelectionDay


def _summary(pairs: tuple[tuple[SelectionDay, SelectionDay], ...]) -> dict[str, object]:
    hits: list[tuple[int, int]] = []
    returns: list[tuple[float, float]] = []
    excess: list[tuple[tuple[float, ...], tuple[float, ...]]] = []
    for left, right in pairs:
        if any(day.selected.count != BASELINE_SEATS or day.selected.pending for day in (left, right)):
            continue
        hits.append((left.selected.hits, right.selected.hits))
        if left.priced != BASELINE_SEATS or right.priced != BASELINE_SEATS:
            continue
        if left.mean_return_pct is None or right.mean_return_pct is None:
            raise ValueError("d25_market_return_missing")
        returns.append((left.mean_return_pct, right.mean_return_pct))
        if left.benchmark_pct is not None and left.net_excess_pct and right.net_excess_pct:
            if any(len(day.net_excess_pct) != len(SELECTION_COST_BPS) for day in (left, right)):
                raise ValueError("d25_market_costs_invalid")
            excess.append((left.net_excess_pct, right.net_excess_pct))

    return {
        "days": len(pairs),
        "settled_days": len(hits),
        "priced_days": len(returns),
        "benchmark_days": sum(left.benchmark_pct is not None for left, _ in pairs),
        "excess_days": len(excess),
        "control_hits": sum(a for a, _ in hits),
        "candidate_hits": sum(b for _, b in hits),
        "candidate_wins": sum(b > a for a, b in hits),
        "ties": sum(b == a for a, b in hits),
        "candidate_losses": sum(b < a for a, b in hits),
        "costs": [
            {
                "cost_bps": bps,
                "control_mean_net_pct": fmean(a for a, _ in returns) - bps / 100 if returns else None,
                "candidate_mean_net_pct": fmean(b for _, b in returns) - bps / 100 if returns else None,
                "control_mean_excess_pct": fmean(a[i] for a, _ in excess) if excess else None,
                "candidate_mean_excess_pct": fmean(b[i] for _, b in excess) if excess else None,
            }
            for i, bps in enumerate(SELECTION_COST_BPS)
        ],
    }


def MarketPairMetrics(control: tuple[SelectionDay, ...], candidate: tuple[SelectionDay, ...]) -> dict[str, object]:
    """Report available paired observations only. EvaluateStudyFamily handles full-period inference."""
    pairs = tuple(zip(control, candidate, strict=True))
    previous = None
    for left, right in pairs:
        if (
            left.trade_date != right.trade_date
            or (previous is not None and left.trade_date <= previous)
            or left.regime not in (-1, 0, 1)
            or left.regime != right.regime
            or left.benchmark_pct != right.benchmark_pct
        ):
            raise ValueError("d25_market_pair_mismatch")
        previous = left.trade_date
    return {
        "overall": _summary(pairs),
        "regimes": {
            str(key): _summary(tuple(pair for pair in pairs if pair[0].regime == key)) for key in (-1, 0, 1)
        },
    }
