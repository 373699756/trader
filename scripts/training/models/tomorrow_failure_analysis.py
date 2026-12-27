"""Explain missed hits and large losses on a fixed, out-of-sample Tomorrow control."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from math import fsum, isfinite

from scripts.training.models.tomorrow_rank_metrics import RankAdmission, StudyStageMembers
from trader.training.domain.evaluation.study_selection import StudyForecast, StudyRanking

# Descriptive cut used in the original frozen-board review. Never used to admit a stock.
_HIGH = 0.20


@dataclass(frozen=True, slots=True)
class _Observation:
    code: str
    stage: str
    probability: float | None
    hit: bool | None
    change: float | None


@dataclass(frozen=True, slots=True)
class _Counts:
    rows: int
    labels: int
    hits: int
    priced: int
    losses: int
    total_pct: float
    expected: float
    calibrated: int
    observed: int


def _count(rows: list[_Observation]) -> _Counts:
    changes = [r.change for r in rows if r.change is not None]
    paired = [r for r in rows if r.hit is not None and r.probability is not None]
    return _Counts(
        len(rows), sum(r.hit is not None for r in rows), sum(r.hit is True for r in rows),
        len(changes), sum(change <= -5 for change in changes), fsum(changes),
        fsum(r.probability for r in paired if r.probability is not None), len(paired), sum(r.hit is True for r in paired),
    )


def _summary(parts: list[_Counts]) -> dict[str, object]:
    rows, labels, hits = sum(p.rows for p in parts), sum(p.labels for p in parts), sum(p.hits for p in parts)
    priced, losses = sum(p.priced for p in parts), sum(p.losses for p in parts)
    paired = sum(p.calibrated for p in parts)
    return {
        "rows": rows, "known_labels": labels, "hits": hits, "unknown_labels": rows - labels,
        "hit_rate": hits / labels if labels else None,
        "priced": priced, "unpriced": rows - priced, "down_five": losses,
        "down_five_rate": losses / priced if priced else None,
        "mean_return_pct": fsum(p.total_pct for p in parts) / priced if priced else None,
        "paired": paired, "paired_expected_hits": fsum(p.expected for p in parts) if paired else None,
        "paired_observed_hits": sum(p.observed for p in parts) if paired else None,
    }


@dataclass(frozen=True, slots=True)
class _Day:
    day: date
    regime: int
    stages: tuple[tuple[str, _Counts], ...]
    high: _Counts
    low: _Counts
    missed: _Counts
    first_twenty_missed: _Counts


def _group(days: list[_Day]) -> dict[str, object]:
    stages = tuple(name for name, _ in days[0].stages) if days else ()
    missed = sum(day.missed.hits for day in days)
    selected_hits = sum(count.hits for day in days for name, count in day.stages if name == "selected")
    return {
        "sessions": len(days),
        "selected_high": _summary([day.high for day in days]),
        "selected_low": _summary([day.low for day in days]),
        "not_selected": _summary([day.missed for day in days]),
        "not_selected_in_first_twenty_before_filters": _summary([day.first_twenty_missed for day in days]),
        "known_hit_recall": selected_hits / (selected_hits + missed) if selected_hits + missed else None,
        "first_exit_or_selected": {
            key: _summary([count for day in days for name, count in day.stages if name == key]) for key in stages
        },
    }


class FailureStudy:
    """Accumulate only counts and bounded examples after the control ranking is fixed."""

    def __init__(self) -> None:
        self._days: list[_Day] = []
        self._cases: list[dict[str, object]] = []

    def add(
        self, original: StudyForecast, base: StudyForecast, gate: RankAdmission, full: StudyRanking, left: StudyRanking,
    ) -> None:
        if (
            original.trade_date != gate.trade_date or base.trade_date != original.trade_date
            or original.regime not in (-1, 0, 1) or base.regime != original.regime
            or self._days and original.trade_date <= self._days[-1].day
        ):
            raise ValueError("failure_study_day_invalid")
        groups = StudyStageMembers(base, left, gate)
        probabilities = {row.code: row.probability for row in original.signals}
        ranks = {code: rank for rank, code in enumerate(full.ordered, 1)}
        seats = {code: seat for seat, code in enumerate(left.selected, 1)}
        results = {row.code: row for row in original.outcomes}
        if (
            len(results) != len(original.outcomes) or set(results) != set(original.eligible)
            or len(probabilities) != len(original.signals) or not set(seats) <= ranks.keys() <= probabilities.keys()
            or any(not isfinite(p) or not 0 <= p <= 1 for p in probabilities.values())
            or any(r.return_pct is not None and not isfinite(r.return_pct) for r in original.outcomes)
        ):
            raise ValueError("failure_study_population_invalid")
        observations = [
            _Observation(code, stage, probabilities.get(code), results[code].hit, results[code].return_pct)
            for stage, members in groups for code in sorted(members)
        ]
        chosen = [row for row in observations if row.stage == "selected"]
        missed = [row for row in observations if row.stage != "selected"]
        high = [row for row in chosen if row.probability is not None and row.probability >= _HIGH]
        low = [row for row in chosen if row.probability is not None and row.probability < _HIGH]
        near = [row for row in missed if ranks.get(row.code, 21) <= 20]
        self._days.append(_Day(
            original.trade_date, original.regime,
            tuple((key, _count([row for row in observations if row.stage == key])) for key, _ in groups),
            _count(high), _count(low), _count(missed), _count(near),
        ))
        # Keep unranked hits in the examples only after ranked names, without assigning them a fictitious rank.
        misses = sorted((r for r in missed if r.hit), key=lambda r: (ranks.get(r.code, len(ranks) + 1), r.code))
        for item in [r for r in high if r.change is not None and r.change <= -5] + misses[:3]:
            self._cases.append({
                "date": original.trade_date.isoformat(), "regime": original.regime, "code": item.code,
                "stage": item.stage, "rank_before_filters": ranks.get(item.code), "seat": seats.get(item.code),
                "probability": item.probability, "hit": item.hit, "return_pct": item.change,
            })

    def report(self) -> dict[str, object]:
        return {
            "probability_cut": _HIGH, "down_five_cut_pct": -5, "control_only": True,
            "production_authority": False, "terminal_holdout_opened": False,
            "overall": _group(self._days),
            "by_regime": {str(key): _group([d for d in self._days if d.regime == key]) for key in (-1, 0, 1)},
            "case_policy": "all_selected_high_losses_and_up_to_three_missed_hits_per_day_rank_then_unranked_by_code",
            "cases": self._cases.copy(),
        }
