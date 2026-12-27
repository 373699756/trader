"""Compare pre-cap D25 ranks and equal-size portfolios on the sealed validation dates."""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from fractions import Fraction
from math import fsum

from scripts.training.models.d25_industry_metrics import IndustryRanking, IndustryScores
from trader.recommendation.domain.outcomes.prediction_target import (
    ComparableCloseReturn,
    EvaluatePredictionTarget,
    PredictionTarget,
)
from trader.recommendation.domain.outcomes.target_outcome import TargetOutcome
from trader.recommendation.domain.publication.models import Strategy
from trader.recommendation.domain.selection.execution_cost import ExecutionCostScenario
from trader.training.domain.evaluation.frozen_baseline import BASELINE_SEATS
from trader.training.infra.d25.labels import VerifiedD25Close
from trader.training.infra.history.aligned_training_rows import AlignTrainingRows
from trader.training.infra.sample_builder import TrainingHistorySourcePort

_Rows = tuple[int, ...]
_Costs = tuple[ExecutionCostScenario, ...]
_DROP = Fraction(-1, 20)


class RankEvidenceError(ValueError):
    """A public reason for rejecting an inconsistent price or label comparison."""


@dataclass(frozen=True, slots=True)
class _Portfolio:
    seats: _Rows
    outgoing: _Rows
    incoming: _Rows
    unmatched: int


def _replace(scores: IndustryScores, day: IndustryRanking, *, diversify: bool) -> _Portfolio:
    """Keep each slot's board, never reusing an original seat or a previous replacement."""
    pool = [i for i in day.ordered[BASELINE_SEATS:20] if i not in day.selected]
    counts = Counter(scores.industries[i] for i in day.selected)
    seen: Counter[str] = Counter()
    seats = list(day.selected)
    outgoing: list[int] = []
    incoming: list[int] = []
    unmatched = 0
    for slot, old in enumerate(day.selected):
        industry = scores.industries[old]
        seen[industry] += 1
        if diversify and seen[industry] <= 2:
            continue
        new = next((
            i for i in pool if scores.boards[i] == scores.boards[old]
            and (not diversify or counts[scores.industries[i]] < 2)
        ), None)
        if new is None:
            unmatched += 1
            continue
        pool.remove(new)
        counts[industry] -= 1
        counts[scores.industries[new]] += 1
        seats[slot] = new
        outgoing.append(old)
        incoming.append(new)
    return _Portfolio(tuple(seats), tuple(outgoing), tuple(incoming), unmatched)


@dataclass(frozen=True, slots=True)
class _Outcome:
    gain: Fraction | None
    adverse: float | None


def _outcomes(
    scores: IndustryScores, history: TrainingHistorySourcePort, target: PredictionTarget, check: Callable[[], None],
) -> tuple[_Outcome, ...]:
    calendar = history.snapshot.calendar.open_dates
    first, last = calendar.index(min(scores.dates)), calendar.index(max(scores.dates))
    if target.strategy is not Strategy.D25 or last + 5 >= len(calendar):
        raise RankEvidenceError("industry_replay_return_window_invalid")
    dates = calendar[first:last + 6]
    offsets = {day: pos for pos, day in enumerate(dates)}
    closes: dict[tuple[str, date], Decimal] = {}
    lows: dict[tuple[str, date], Decimal] = {}
    observed: set[date] = set()
    source = history.iter_training_rows(frozenset(dates), lambda _: check())
    for row in AlignTrainingRows(source, dates, history.snapshot.listing_intervals):
        observed.add(row.trade_date)
        close = VerifiedD25Close(row)
        if close is None or close <= 0:
            continue
        key = row.code, row.trade_date
        closes[key] = Decimal(str(close))
        # Do not infer a tradable low from a carried or suspended close.
        if row.cell_status == "complete" and row.point is not None:
            low = row.point.qfq_low
            if low is not None and 0 < low <= close:
                lows[key] = Decimal(str(low))
    if observed != set(dates):
        raise RankEvidenceError("industry_replay_return_day_missing")

    outcomes: list[_Outcome] = []
    for i, (code, day) in enumerate(zip(scores.codes, scores.dates, strict=True)):
        if i % 1024 == 0:
            check()
        start = offsets[day]
        anchor = closes.get((code, day))
        future = tuple(closes.get((code, d)) for d in dates[start + 2:start + 6])
        result = EvaluatePredictionTarget(target, anchor, future)
        label = -1 if result is TargetOutcome.PENDING else int(result is TargetOutcome.HIT)
        if label != scores.labels[i]:
            raise RankEvidenceError("industry_replay_return_label_mismatch")
        gain = ComparableCloseReturn(anchor, future, sessions=4)
        path = [lows[code, d] for d in dates[start + 1:start + 6] if (code, d) in lows]
        adverse = float(min(anchor, *path) / anchor - 1) if anchor is not None and len(path) == 5 else None
        outcomes.append(_Outcome(gain, adverse))
    return tuple(outcomes)


@dataclass(frozen=True, slots=True)
class _Evidence:
    scores: IndustryScores
    outcomes: tuple[_Outcome, ...]
    costs: _Costs
    target_return: Fraction

    def mean(self, rows: _Rows) -> Fraction | None:
        gains = [g for i in rows if (g := self.outcomes[i].gain) is not None]
        return sum(gains, Fraction()) / len(rows) if rows and len(gains) == len(rows) else None

    def counts(self, rows: _Rows) -> dict[str, object]:
        labels = self.scores.labels[list(rows)]
        drops = [g for i in rows if (g := self.outcomes[i].gain) is not None and g <= _DROP]
        adverse = [m for i in rows if (m := self.outcomes[i].adverse) is not None]
        return {
            "count": len(rows), "pending": int((labels < 0).sum()), "hits": int((labels == 1).sum()),
            "settled": int((labels >= 0).sum()),
            "expected_hits_settled": (
                fsum(self.scores.probabilities[i] for i in rows if self.scores.labels[i] >= 0)
                if (labels >= 0).any() else None
            ),
            "drops": len(drops), "known_drop_sum": fsum(map(float, drops)) if (labels >= 0).any() else None,
            "mae_known": len(adverse), "worst_known_mae": min(adverse, default=None),
        }

    def summary(self, groups: Sequence[_Rows], width: int) -> dict[str, object]:
        rows = tuple(i for group in groups for i in group)
        daily = [self.mean(group) if len(group) == width else None for group in groups]
        complete = [value for value in daily if value is not None]
        full = len(complete) == len(groups)
        gross = fsum(complete) / len(groups) if full else None
        return {
            **self.counts(rows), "vacant": width * len(groups) - len(rows), "priced_days": len(complete),
            "expected_hits_all": fsum(self.scores.probabilities[i] for i in rows),
            "gross": gross, "net": self.net(gross),
            "at_target_days": sum(value >= self.target_return for value in complete) if full else None,
        }

    def net(self, gross: float | None) -> dict[str, float | None]:
        return {
            cost.scenario_id: gross - cost.round_trip_return if gross is not None else None for cost in self.costs
        }

    def describe(self, rows: _Rows) -> dict[str, object]:
        gross = self.mean(rows)
        return {**self.counts(rows), "gross": float(gross) if gross is not None else None}


@dataclass(frozen=True, slots=True)
class _PairedDays:
    indices: tuple[int, ...]
    differences: tuple[float, ...]

    def summary(self) -> dict[str, object]:
        count = len(self.indices)
        total = fsum(self.differences)
        return {
            "paired_days": count, "better": sum(value > 0 for value in self.differences),
            "worse": sum(value < 0 for value in self.differences),
            "paired_delta": total / count if count else None,
            "without_best_day": (total - max(self.differences)) / (count - 1) if count > 1 else None,
        }


def _contrast(
    evidence: _Evidence, original: Sequence[_Rows], trial: Sequence[_Rows], width: int,
) -> _PairedDays:
    indices: list[int] = []
    differences: list[float] = []
    for index, (left, right) in enumerate(zip(original, trial, strict=True)):
        if len(left) != BASELINE_SEATS or len(right) != width:
            continue
        before, after = evidence.mean(left), evidence.mean(right)
        if before is not None and after is not None:
            indices.append(index)
            differences.append(float(after - before))
    return _PairedDays(tuple(indices), tuple(differences))


def _comparison(
    evidence: _Evidence, rankings: tuple[IndustryRanking, ...], portfolios: tuple[_Portfolio, ...],
) -> dict[str, object]:
    original = [day.selected for day in rankings]
    trial = [item.seats for item in portfolios]
    paired = _contrast(evidence, original, trial, BASELINE_SEATS)
    incoming = tuple(i for day in paired.indices for i in portfolios[day].incoming)
    outgoing = tuple(i for day in paired.indices for i in portfolios[day].outgoing)
    slots = BASELINE_SEATS * len(paired.indices)
    industries = evidence.scores.industries
    changes = []
    contributions: dict[str, list[float]] = {cost.scenario_id: [] for cost in evidence.costs}
    for industry in sorted({industries[i] for i in incoming + outgoing}):
        added = tuple(i for i in incoming if industries[i] == industry)
        removed = tuple(i for i in outgoing if industries[i] == industry)
        net: dict[str, float] = {}
        # The paired-day mask guarantees that every changed slot is priced.
        delta = fsum(float(g) for i in added if (g := evidence.outcomes[i].gain) is not None)
        delta -= fsum(float(g) for i in removed if (g := evidence.outcomes[i].gain) is not None)
        for cost in evidence.costs:
            net[cost.scenario_id] = (delta - cost.round_trip_return * (len(added) - len(removed))) / slots
            contributions[cost.scenario_id].append(net[cost.scenario_id])
        changes.append({
            "industry": industry, "incoming": evidence.counts(added), "outgoing": evidence.counts(removed),
            "fixed_net_contribution": net,
        })
    return {
        **evidence.summary(trial, BASELINE_SEATS), **paired.summary(),
        "changed_days": sum(bool(item.incoming) for item in portfolios),
        "unmatched": sum(item.unmatched for item in portfolios),
        "incoming": evidence.counts(tuple(i for item in portfolios for i in item.incoming)),
        "outgoing": evidence.counts(tuple(i for item in portfolios for i in item.outgoing)),
        "paired_industries": changes,
        "without_best_industry": {
            key: fsum(values) - max(values) if values else None for key, values in contributions.items()
        },
    }


def RankReturnDiagnostics(
    scores: IndustryScores, rankings: tuple[IndustryRanking, ...], history: TrainingHistorySourcePort,
    target: PredictionTarget, costs: _Costs, check: Callable[[], None],
) -> dict[str, object]:
    """Lock same-board swaps before reading outcomes. All return fields are fractions of the signal close."""
    heads = [day.ordered[:BASELINE_SEATS] for day in rankings]
    next_rows = [day.ordered[BASELINE_SEATS:20] for day in rankings]
    original = [day.selected for day in rankings]
    matched = tuple(_replace(scores, day, diversify=False) for day in rankings)
    diversified = tuple(_replace(scores, day, diversify=True) for day in rankings)
    evidence = _Evidence(scores, _outcomes(scores, history, target, check), costs, Fraction(target.threshold_bps, 10_000))
    daily = []
    for day, head, rest, control, candidate in zip(rankings, heads, next_rows, matched, diversified, strict=True):
        positions = {i: rank for rank, i in enumerate(day.ordered, 1)}

        def describe(rows: _Rows) -> dict[str, object]:
            return {**evidence.describe(rows), "ranks": [positions[i] for i in rows]}

        known = tuple(i for i in day.ordered if evidence.outcomes[i].gain is not None)
        daily.append({
            "trade_date": day.trade_date.isoformat(), "tied_6_7": day.tied_6_7, "tied_20_21": day.tied_20_21,
            "scored": len(day.ordered), "settled_scored": len(known),
            "settled_scored_hits": int(scores.labels[list(known)].sum()),
            "settled_scored_gross": (
                fsum(float(g) for i in known if (g := evidence.outcomes[i].gain) is not None) / len(known)
                if known else None
            ),
            "selected_from_7_20": len(set(rest).intersection(day.selected)),
            "selected_after_20": sum(positions[i] > 20 for i in day.selected),
            "first_six": describe(head), "next_fourteen": describe(rest), "selected": describe(day.selected),
            "same_board": describe(control.seats), "diversified": describe(candidate.seats),
        })
    selected = tuple(i for rows in original for i in rows)
    return {
        "scope": "validation_close_scenario", "target_bps": target.threshold_bps, "verified_rows": len(scores.codes),
        "first_six": evidence.summary(heads, BASELINE_SEATS),
        "next_fourteen": evidence.summary(next_rows, 20 - BASELINE_SEATS),
        "next_minus_first": _contrast(evidence, heads, next_rows, 20 - BASELINE_SEATS).summary(),
        "selected": evidence.summary(original, BASELINE_SEATS),
        "selected_industries": [
            {"industry": key, **evidence.describe(tuple(i for i in selected if scores.industries[i] == key))}
            for key in sorted({scores.industries[i] for i in selected})
        ],
        "same_board": _comparison(evidence, rankings, matched),
        "diversified": _comparison(evidence, rankings, diversified),
        "daily": daily,
    }
