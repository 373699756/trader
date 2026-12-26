"""Aggregate D25 V5 window comparisons without retaining daily stock predictions."""

from collections import Counter, defaultdict
from collections.abc import Callable, Mapping
from math import fsum
from statistics import fmean

from scripts.training.models.d25_market_metrics import MarketPairMetrics
from trader.recommendation.domain.publication.models import Strategy
from trader.training.domain.evaluation.frozen_baseline import BASELINE_SEATS
from trader.training.domain.evaluation.selection_experiment import SELECTION_COST_BPS, MaximumExcessDrawdown
from trader.training.domain.evaluation.study_inference import EvaluateStudyFamily
from trader.training.domain.evaluation.study_metrics import CandidateMetrics
from trader.training.domain.evaluation.study_run import StudyRun
from trader.training.domain.evaluation.study_schedule import StudyCandidate
from trader.training.domain.evaluation.study_selection import CountLabels, RankStudySignals, SelectionDay
from trader.training.entrypoints.daily_study_projection import ProjectStudyMetrics
from trader.training.entrypoints.study_inference_projection import ProjectStudyInference


def WindowIndustrySeats(
    eligible: Mapping[str, int], candidate: StudyCandidate, run: StudyRun, base: StudyCandidate,
    control: StudyRun | None, metrics: CandidateMetrics,
) -> list[dict[str, object]]:
    """Separate pre-heat eligibility, model coverage and board-constrained replacements by industry."""
    coverage = {row.segment: row for row in metrics.segments if row.dimension == "industry"}
    selected: defaultdict[str, list[bool | None]] = defaultdict(list)
    entrants: Counter[str] = Counter()
    replaced: Counter[str] = Counter()
    for index, day in enumerate(run.forecasts):
        seats = frozenset(RankStudySignals(candidate, day.signals).selected)
        industries = {code: industry or "unknown" for code, _, industry in day.model_population}
        if control is not None:
            reference = control.forecasts[index]
            if day.trade_date != reference.trade_date or day.model_population != reference.model_population:
                raise ValueError("d25_window_industry_population_changed")
            previous = frozenset(RankStudySignals(base, reference.signals).selected)
            entrants.update(industries[code] for code in seats - previous)
            replaced.update(industries[code] for code in previous - seats)
        for outcome in day.outcomes:
            if outcome.code in seats:
                selected[industries[outcome.code]].append(outcome.hit)
    if any(row.expected > eligible.get(industry, 0) for industry, row in coverage.items()):
        raise ValueError("d25_window_industry_count_changed")
    report = []
    for industry in sorted(eligible):
        segment = coverage.get(industry)
        counts = CountLabels(tuple(selected[industry]))
        report.append({
            "industry": industry, "eligible": eligible[industry],
            "model_population": segment.expected if segment else 0,
            "scored": segment.covered if segment else 0,
            "selected": counts.count, "hits": counts.hits, "pending": counts.pending,
            "entrants": entrants[industry] if control is not None else None,
            "replaced": replaced[industry] if control is not None else None,
        })
    return report


def _cost_summary(days: tuple[SelectionDay, ...], selected: int, index: int) -> dict[str, object]:
    bps = SELECTION_COST_BPS[index]
    slots = len(days) * BASELINE_SEATS
    net = excess = drawdown = None
    if days and all(day.priced == day.selected.count and not day.selected.pending for day in days):
        net = fsum(
            (day.mean_return_pct - bps / 100) * day.selected.count
            for day in days if day.mean_return_pct is not None
        )
        # The daily excess already includes costs and the six-slot denominator.
        # Cash needs neither a price nor a benchmark, and accrues no costs.
        if all(not day.selected.count or day.net_excess_pct for day in days):
            daily = tuple(day.net_excess_pct[index] if day.selected.count else 0.0 for day in days)
            excess = fsum(daily) * BASELINE_SEATS
            drawdown = MaximumExcessDrawdown(daily)
    return {
        "cost_bps": bps,
        "stress_only": bps == 100,
        "mean_six_slot_net_pct": net / slots if net is not None else None,
        "mean_selected_net_pct": net / selected if net is not None and selected else None,
        "mean_six_slot_net_excess_pct": excess / slots if excess is not None else None,
        "mean_selected_net_excess_pct": excess / selected if excess is not None and selected else None,
        "max_cumulative_excess_drawdown_pct": drawdown,
    }


def WindowSeatSummary(days: tuple[SelectionDay, ...]) -> dict[str, object]:
    """Compare the full window by fixed slots and selected stock-days, keeping unresolved seats unknown."""
    dates = tuple(day.trade_date for day in days)
    if dates != tuple(sorted(set(dates))) or any(
        (day.mean_return_pct is None) != (day.priced == 0)
        or day.net_excess_pct and (day.benchmark_pct is None or len(day.net_excess_pct) != len(SELECTION_COST_BPS))
        for day in days
    ):
        raise ValueError("d25_window_seat_evidence_invalid")
    slots = len(days) * BASELINE_SEATS
    selected = sum(day.selected.count for day in days)
    hits = sum(day.selected.hits for day in days)
    pending = sum(day.selected.pending for day in days)
    priced = sum(day.priced for day in days)
    losses = sum(day.severe_losses for day in days)
    settled = tuple(day for day in days if not day.selected.pending)
    turnovers = tuple(day.turnover for day in days[1:] if day.turnover is not None)
    streak = longest = 0
    for day in days:
        streak = 0 if day.selected.pending or day.selected.hits else streak + 1
        longest = max(longest, streak)
    return {
        "days": len(days),
        "slots": slots,
        "selected": selected,
        "empty_slots": slots - selected,
        "empty_days": sum(not day.selected.count for day in days),
        "known_hits": hits,
        "pending": pending,
        "fixed_six_hit_rate_lower": hits / slots if slots else None,
        "fixed_six_hit_rate_upper": (hits + pending) / slots if slots else None,
        "selected_hit_rate_lower": hits / selected if selected else None,
        "selected_hit_rate_upper": (hits + pending) / selected if selected else None,
        "settled_days": len(settled),
        "days_with_at_least_one_hit": sum(day.selected.hits > 0 for day in settled) if settled else None,
        "longest_miss_streak": longest if settled else None,
        "priced": priced,
        "missing_prices": selected - priced,
        "missing_benchmark_days": sum(day.benchmark_pct is None for day in days),
        "close_losses_at_least_5pct": losses,
        "close_loss_at_least_5pct_rate": losses / priced if priced and priced == selected else None,
        "turnover_pairs": len(turnovers),
        "turnover_at_6": fmean(turnovers) if turnovers and len(turnovers) == len(days) - 1 else None,
        "costs": [_cost_summary(days, selected, i) for i in range(len(SELECTION_COST_BPS))],
    }


def WindowComparison(
    identity: str,
    candidates: tuple[StudyCandidate, ...],
    metrics: tuple[CandidateMetrics | None, ...],
    check: Callable[[], None],
) -> dict[str, object]:
    """Keep every challenger in the Holm family even if it or its control could not be fitted."""
    names = tuple(item.identifier for item in candidates)
    if (
        len(names) < 2 or len(names) != len(metrics) or len(set(names)) != len(names)
        or any(item.profile != "v5" or item.target.strategy is not Strategy.D25
               or item.target != candidates[0].target for item in candidates)
    ):
        raise ValueError("d25_window_family_invalid")
    control = metrics[0].days if metrics[0] is not None else ()
    trials = tuple(
        (name, item.days if control and item is not None else ())
        for name, item in zip(names[1:], metrics[1:], strict=True)
    )
    reports = EvaluateStudyFamily(identity, Strategy.D25, control, trials, check=check)
    pairs: dict[str, object] = {}
    for result, item in zip(reports, metrics[1:], strict=True):
        pair: dict[str, object] = {"inference": ProjectStudyInference(result)}
        if not control:
            pair["unavailable"] = "control_unavailable"
        elif item is None:
            pair["unavailable"] = "candidate_unavailable"
        else:
            if any(day.entrants is None or day.replaced is None or day.common_rows is None for day in item.days):
                raise ValueError("d25_window_unpaired_seats")
            pair.update(MarketPairMetrics(control, item.days))
        pairs[result.candidate_id] = pair
    return {
        "control": names[0],
        "arms": {
            name: {**ProjectStudyMetrics(item), "seat_summary": WindowSeatSummary(item.days)}
            if item is not None else None
            for name, item in zip(names, metrics, strict=True)
        },
        "paired": pairs,
    }
