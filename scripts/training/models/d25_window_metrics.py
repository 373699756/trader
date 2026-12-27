"""Aggregate D25 V5 window comparisons without retaining daily stock predictions."""

from collections import Counter, defaultdict
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass, replace
from datetime import date
from math import fsum, isfinite
from statistics import fmean

from scripts.training.models.d25_market_metrics import MarketPairMetrics, WindowCostSummary
from trader.recommendation.domain.publication.models import Strategy
from trader.training.domain.evaluation.frozen_baseline import BASELINE_SEATS
from trader.training.domain.evaluation.selection_experiment import SELECTION_COST_BPS
from trader.training.domain.evaluation.study_inference import EvaluateStudyFamily
from trader.training.domain.evaluation.study_metrics import CandidateMetrics
from trader.training.domain.evaluation.study_run import StudyRun
from trader.training.domain.evaluation.study_schedule import StudyCandidate
from trader.training.domain.evaluation.study_selection import CountLabels, RankStudySignals, SelectionDay
from trader.training.entrypoints.daily_study_projection import ProjectStudyMetrics
from trader.training.entrypoints.study_inference_projection import ProjectStudyInference


@dataclass(frozen=True, slots=True)
class _Seat:
    industry: str
    hit: bool | None
    return_pct: float | None


def _day_seats(day: object, expected: date, industries: dict[str, str]) -> dict[str, _Seat]:
    """Read only published seat fields, checking the fixed current-industry grouping across dates."""
    if not isinstance(day, dict) or day.get("date") != expected.isoformat():
        raise ValueError("d25_window_change_date_mismatch")
    rows = day.get("seats")
    if not isinstance(rows, list) or len(rows) > BASELINE_SEATS:
        raise ValueError("d25_window_change_seats_invalid")
    selected: dict[str, _Seat] = {}
    for row in rows:
        if not isinstance(row, dict) or not {"code", "industry", "hit", "return_pct"} <= row.keys():
            raise ValueError("d25_window_change_seats_invalid")
        code, industry, hit, value = row["code"], row["industry"], row["hit"], row["return_pct"]
        if (
            not isinstance(code, str) or len(code) != 6 or not code.isascii() or not code.isdecimal() or code in selected
            or not isinstance(industry, str) or not industry.strip()
            or hit is not None and type(hit) is not bool
            or value is not None and (
                type(value) not in (int, float) or not isfinite(value) or value < -100 or hit != (value >= 1)
            )
        ):
            raise ValueError("d25_window_change_seats_invalid")
        if industries.setdefault(code, industry) != industry:
            raise ValueError("d25_window_change_industry_mismatch")
        selected[code] = _Seat(industry, hit, value)
    return selected


def _change_summary(incoming: tuple[_Seat, ...], outgoing: tuple[_Seat, ...], slots: int) -> dict[str, object]:
    def counts(rows: tuple[_Seat, ...]) -> dict[str, int]:
        prices = tuple(row.return_pct for row in rows if row.return_pct is not None)
        return {
            **asdict(CountLabels(tuple(row.hit for row in rows))),
            "priced": len(prices), "missing_prices": len(rows) - len(prices),
            "close_losses_at_least_5pct": sum(price <= -5 for price in prices),
        }

    def contribution(rows: tuple[_Seat, ...], bps: int) -> float | None:
        if any(row.return_pct is None for row in rows):
            return None
        return fsum(row.return_pct - bps / 100 for row in rows if row.return_pct is not None) / slots

    costs = []
    for bps in SELECTION_COST_BPS:
        added, removed = contribution(incoming, bps), contribution(outgoing, bps)
        costs.append({
            "cost_bps": bps, "stress_only": bps == 100,
            "incoming_net_pct": added, "outgoing_net_pct": removed,
            "delta_net_pct": added - removed if added is not None and removed is not None else None,
        })
    return {"incoming": counts(incoming), "outgoing": counts(outgoing), "costs": costs}


def WindowIndustryChanges(
    evaluation: tuple[date, ...], control: Mapping[str, object], candidate: Mapping[str, object],
) -> dict[str, object]:
    """Attribute fixed-six net returns to replacements by industry using the two daily seat reports."""
    left, right = control.get("daily"), candidate.get("daily")
    if (
        not evaluation or evaluation != tuple(sorted(set(evaluation)))
        or not isinstance(left, list) or not isinstance(right, list)
        or len(left) != len(evaluation) or len(right) != len(left)
    ):
        raise ValueError("d25_window_change_date_mismatch")
    industries: dict[str, str] = {}
    incoming: list[_Seat] = []
    outgoing: list[_Seat] = []
    for expected, original, trial in zip(evaluation, left, right, strict=True):
        old = _day_seats(original, expected, industries)
        new = _day_seats(trial, expected, industries)
        if any(old[code] != new[code] for code in old.keys() & new.keys()):
            raise ValueError("d25_window_change_outcome_mismatch")
        for key, seats, other, rows in (("incoming", new, old, incoming), ("outgoing", old, new, outgoing)):
            codes = tuple(code for code in seats if code not in other)
            recorded = trial.get(key)
            if not isinstance(recorded, (list, tuple)) or tuple(recorded) != codes:
                raise ValueError("d25_window_change_codes_mismatch")
            rows.extend(seats[code] for code in codes)
    slots = len(evaluation) * BASELINE_SEATS
    return {
        "slots": slots, "overall": _change_summary(tuple(incoming), tuple(outgoing), slots),
        "industries": [
            {"industry": industry, **_change_summary(
                tuple(row for row in incoming if row.industry == industry),
                tuple(row for row in outgoing if row.industry == industry),
                slots,
            )}
            for industry in sorted({row.industry for row in (*incoming, *outgoing)})
        ],
    }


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


def WindowSeatSummary(days: tuple[SelectionDay, ...], *, complete_window: bool = True) -> dict[str, object]:
    """Report observed slots and stock-days, reserving path-dependent costs for a complete window."""
    dates = tuple(day.trade_date for day in days)
    if dates != tuple(sorted(set(dates))):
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
        if day.turnover is None:
            streak = 0
        streak = 0 if day.selected.pending or day.selected.hits else streak + 1
        longest = max(longest, streak)
    costs = tuple(WindowCostSummary(days, i) for i in range(len(SELECTION_COST_BPS)))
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
        "turnover_at_6": fmean(turnovers) if complete_window and turnovers and len(turnovers) == len(days) - 1 else None,
        "costs": [
            asdict(cost if complete_window else replace(cost, max_cumulative_excess_drawdown_pct=None))
            for cost in costs
        ],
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
