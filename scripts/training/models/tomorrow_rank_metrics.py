"""Measure Tomorrow seat changes, first exclusions and V3 ranking ties."""

from __future__ import annotations

import json
from collections import Counter
from collections.abc import Callable, Collection
from dataclasses import asdict, dataclass, replace
from datetime import date
from itertools import groupby
from math import fsum, isfinite
from statistics import fmean

from scripts.training.models.d25_market_metrics import WindowCostSummary
from trader.recommendation.domain.market.models import Board
from trader.recommendation.domain.publication.models import Strategy
from trader.training.domain.evaluation.baseline import ReturnNdcgAtSix
from trader.training.domain.evaluation.frozen_baseline import BASELINE_SEATS
from trader.training.domain.evaluation.research_identity import CanonicalResearchHash
from trader.training.domain.evaluation.selection_experiment import SELECTION_COST_BPS
from trader.training.domain.evaluation.study_inference import MINIMUM_REGIME_DAYS, EvaluateStudyFamily
from trader.training.domain.evaluation.study_metrics import MeasureCandidate
from trader.training.domain.evaluation.study_run import StudyRun
from trader.training.domain.evaluation.study_schedule import StudyCandidate, StudySplit
from trader.training.domain.evaluation.study_selection import (
    CountLabels,
    RankStudySignals,
    SelectionDay,
    StudyCount,
    StudyForecast,
    StudyRanking,
    StudySignal,
)
from trader.training.entrypoints.study_inference_projection import ProjectStudyInference

_BOARDS = (Board.MAIN, Board.CHINEXT, Board.STAR)


@dataclass(frozen=True, slots=True)
class RankAdmission:
    trade_date: date
    retained: tuple[str, ...]
    vetoes: tuple[str, ...]
    missing_changes: tuple[str, ...] = ()


def AdmitStudyDay(day: StudyForecast, gate: RankAdmission) -> StudyForecast:
    """Apply the recorded gates to a forecast over all eligible securities."""
    retained = frozenset(gate.retained)
    eligible = frozenset(day.eligible)
    missing = frozenset(day.missing_factors)
    population = {code: (board, industry) for code, board, industry in day.model_population}
    if (
        day.trade_date != gate.trade_date or tuple(row[0] for row in day.model_population) != day.eligible
        or day.company_vetoes or len(eligible) != len(day.eligible)
        or len(retained) != len(gate.retained) or not retained <= eligible
        or len(set(gate.vetoes)) != len(gate.vetoes) or not set(gate.vetoes) <= eligible - retained
        or len(set(gate.missing_changes)) != len(gate.missing_changes)
        or not set(gate.missing_changes) <= eligible - retained - set(gate.vetoes)
        or len(missing) != len(day.missing_factors) or not missing <= eligible
        or any(item.code in missing or population.get(item.code) != (item.board, item.industry) for item in day.signals)
    ):
        raise ValueError("tomorrow_rank_admission_invalid")
    return replace(
        day, signals=tuple(item for item in day.signals if item.code in retained),
        model_population=tuple(row for row in day.model_population if row[0] in retained),
        missing_factors=tuple(code for code in day.missing_factors if code in retained),
        company_vetoes=gate.vetoes,
        weak_structure=tuple(code for code in day.weak_structure if code in retained),
        valuation_restored=tuple(code for code in day.valuation_restored if code in retained),
    )


def FullPopulationNdcg(
    day: StudyForecast, ordered: tuple[str, ...], benchmark: float | None, cost: float,
) -> tuple[float | None, str | None]:
    """Use the actual unfiltered order, including research-only ranking rules."""
    if not ordered or len(ordered) != len(day.eligible) or set(ordered) != set(day.eligible):
        return None, "prediction_incomplete"
    if benchmark is None:
        return None, "benchmark_or_price_missing"
    actuals = {
        row.code: (row.return_pct - benchmark) / 100 - cost
        for row in day.outcomes if row.return_pct is not None
    }
    if len(actuals) != len(ordered):
        return None, "benchmark_or_price_missing"
    score = ReturnNdcgAtSix(tuple(actuals[code] for code in ordered))
    return score, "ideal_zero" if score is None else None


@dataclass(frozen=True, slots=True)
class _StageOutcomes:
    stage: str
    labels: StudyCount
    unpriced: int
    losses: int


def StudyStageMembers(
    day: StudyForecast, ranking: StudyRanking, gate: RankAdmission,
) -> tuple[tuple[str, Collection[str]], ...]:
    """Assign one first exit per eligible stock, before attaching any realized outcomes."""
    retained = set(gate.retained)
    heat = set(day.eligible) - retained - set(gate.vetoes) - set(gate.missing_changes)
    unavailable = retained - set(day.missing_factors) - set(ranking.ordered)
    groups: tuple[tuple[str, Collection[str]], ...] = (
        ("missing_change", gate.missing_changes),
        ("heat", heat),
        ("company_veto", gate.vetoes),
        ("missing_features", day.missing_factors),
        ("model_unavailable", unavailable),
        ("board_cap", ranking.board_exclusions),
        ("lower_rank", ranking.rank_exclusions),
        ("selected", ranking.selected),
    )
    assigned = {code for _, codes in groups for code in codes}
    if assigned != set(day.eligible) or len(assigned) != sum(len(codes) for _, codes in groups):
        raise ValueError("tomorrow_selection_stage_mismatch")
    return groups


def SeatChanges(
    control: StudyForecast,
    candidate: StudyForecast,
    original: StudyRanking,
    proposed: StudyRanking,
    gate: RankAdmission,
) -> list[dict[str, object]]:
    """Explain the opposite arm's exclusion of each replacement, without pairing unrelated stocks."""
    changed = set(original.selected) ^ set(proposed.selected)
    if not changed:
        return []
    stages = tuple(
        {code: stage for stage, codes in StudyStageMembers(day, ranking, gate) for code in codes if code in changed}
        for day, ranking in ((control, original), (candidate, proposed))
    )
    results = {item.code: item for item in control.outcomes}
    return [
        {
            "code": code,
            "change": "incoming" if code in proposed.selected else "outgoing",
            "control_stage": stages[0][code],
            "candidate_stage": stages[1][code],
            "control_rank": original.ordered.index(code) + 1 if code in original.ordered else None,
            "candidate_rank": proposed.ordered.index(code) + 1 if code in proposed.ordered else None,
            "hit": results[code].hit,
            "return_pct": results[code].return_pct,
        }
        for code in (*proposed.selected, *original.selected) if code in changed
    ]


def _stage_outcomes(
    day: StudyForecast, ranking: StudyRanking, gate: RankAdmission,
) -> tuple[_StageOutcomes, ...]:
    results = {item.code: item for item in day.outcomes}
    stages = []
    for stage, codes in StudyStageMembers(day, ranking, gate):
        prices = tuple(price for code in codes if (price := results[code].return_pct) is not None)
        stages.append(_StageOutcomes(
            stage, CountLabels(tuple(results[code].hit for code in codes)),
            len(codes) - len(prices), sum(price <= -5.0 for price in prices),
        ))
    return tuple(stages)


@dataclass(frozen=True, slots=True)
class SeatDay:
    metrics: SelectionDay
    eligible: StudyCount
    settled_probability_sum: float
    stages: tuple[_StageOutcomes, ...]


def ObserveSeats(day: StudyForecast, ranking: StudyRanking, metrics: SelectionDay, gate: RankAdmission) -> SeatDay:
    """Match the sum of original target probabilities to precisely the seats with known labels."""
    settled = {row.code for row in day.outcomes if row.hit is not None}.intersection(ranking.selected)
    predicted = tuple(item.probability for item in day.signals if item.code in settled)
    if len(predicted) != metrics.selected.mature:
        raise ValueError("tomorrow_seat_probability_mismatch")
    return SeatDay(
        metrics, CountLabels(tuple(item.hit for item in day.outcomes)), fsum(predicted),
        _stage_outcomes(day, ranking, gate),
    )


def SeatSummary(days: tuple[SeatDay, ...]) -> dict[str, object]:
    """Separate actual and fixed denominators, breaking miss streaks on omitted or unsettled dates."""
    selected = tuple(item.metrics.selected for item in days)
    known = sum(item.mature for item in selected)
    hits = sum(item.hits for item in selected)
    pending = sum(item.pending for item in selected)
    expected = fsum(item.settled_probability_sum for item in days)
    eligible = sum(item.eligible.mature for item in days)
    eligible_hits = sum(item.eligible.hits for item in days)
    slots = len(days) * BASELINE_SEATS
    return {
        "first_exit_or_selected": {
            group[0].stage: {
                "count": sum(item.labels.count for item in group),
                "hits": sum(item.labels.hits for item in group),
                "pending": sum(item.labels.pending for item in group),
                "unpriced": sum(item.unpriced for item in group),
                "close_losses_at_least_5pct": sum(item.losses for item in group),
            }
            for group in zip(*(day.stages for day in days), strict=True)
        },
        "days": len(days), "fixed_slots": slots, "selected": known + pending, "pending": pending,
        "settled": known, "hits": hits, "settled_probability_sum": expected if known else None,
        "expected_minus_observed": expected - hits if known else None,
        "eligible_settled": eligible, "eligible_hits": eligible_hits,
        "eligible_pending": sum(item.eligible.pending for item in days),
        "eligible_settled_hit_rate": eligible_hits / eligible if eligible else None,
        "fixed_hit_rate": hits / slots if slots and not pending else None,
        "fixed_hit_rate_bounds": (hits / slots, (hits + pending) / slots) if slots else None,
        "settled_hit_rate": hits / known if known else None,
        "settled_days": sum(not item.pending for item in selected),
        "days_with_hits": sum(not item.pending and item.hits > 0 for item in selected),
        "priced": sum(item.metrics.priced for item in days),
        "close_losses_at_least_5pct": sum(item.metrics.severe_losses for item in days),
    }


def SeatDiagnostics(days: tuple[SeatDay, ...], calendar: tuple[date, ...]) -> dict[str, object]:
    """Keep incomplete windows visible in the six-slot and market-state diagnostics."""
    positions = {day: i for i, day in enumerate(calendar)}
    previous = None
    streak = longest = 0
    for row in days:
        position = positions[row.metrics.trade_date]
        if previous is None or position != previous + 1:
            streak = 0
        selected = row.metrics.selected
        streak = 0 if selected.pending or selected.hits else streak + 1
        longest = max(streak, longest)
        previous = position
    turnover = tuple(row.metrics.turnover for row in days if row.metrics.turnover is not None)
    measures = tuple(row.metrics for row in days)
    priced = tuple(day for day in measures if day.net_excess_pct)
    invested = sum(day.selected.count for day in priced)
    costs = []
    for i in range(len(SELECTION_COST_BPS)):
        summary = WindowCostSummary(measures, i)
        costs.append({
            "cost_bps": summary.cost_bps, "stress_only": summary.stress_only,
            "priced_excess_days": len(priced), "priced_excess_seats": invested,
            "fixed_mean_net_pct": summary.mean_six_slot_net_pct,
            "selected_mean_net_pct": summary.mean_selected_net_pct,
            "fixed_mean_excess_pct": summary.mean_six_slot_net_excess_pct,
            "selected_mean_excess_pct": summary.mean_selected_net_excess_pct,
            "fixed_max_drawdown_pct": summary.max_cumulative_excess_drawdown_pct,
        })
    regimes = {
        str(regime): tuple(row for row in days if row.metrics.regime == regime) for regime in (-1, 0, 1)
    }
    return {
        "overall": SeatSummary(days),
        "longest_no_hit_streak": longest if any(not row.metrics.selected.pending for row in days) else None,
        "turnover_pairs": len(turnover), "mean_turnover": fmean(turnover) if turnover else None,
        "costs": costs, "regimes": {key: SeatSummary(group) for key, group in regimes.items()},
        "regime_sample_sufficient": all(len(group) >= MINIMUM_REGIME_DAYS for group in regimes.values()),
    }


def FixedSeatInference(
    control: tuple[SelectionDay, ...],
    candidate: tuple[SelectionDay, ...],
    calendar: tuple[date, ...],
    *,
    identity: str,
    challenger: str,
    challengers: tuple[str, ...],
    check: Callable[[], None],
) -> dict[str, object]:
    """Use all six slots and keep unrun alternatives in the registered testing family."""
    if (
        not identity or challenger not in challengers or len(challengers) > 3 or not all(challengers)
        or len(set(challengers)) != len(challengers) or not control or len(control) != len(candidate)
    ):
        raise ValueError("tomorrow_inference_family_invalid")
    positions = {day: index for index, day in enumerate(calendar)}
    if any(
        a.trade_date != b.trade_date or a.trade_date not in positions
        for a, b in zip(control, candidate, strict=True)
    ):
        raise ValueError("tomorrow_inference_dates_invalid")
    # Resampling across a calendar gap would turn disjoint observations into adjacent sessions.
    if any(positions[b.trade_date] != positions[a.trade_date] + 1 for a, b in zip(control, control[1:])):
        return {"unavailable": "nonconsecutive_sessions", "terminal_eligible": False}
    trials = tuple((name, candidate if name == challenger else ()) for name in challengers)
    family = EvaluateStudyFamily(identity, Strategy.TOMORROW, control, trials, check=check)
    result = family[challengers.index(challenger)]
    return {
        **ProjectStudyInference(result),
        "registered_challengers": challengers,
        "not_evaluated_in_this_run": tuple(name for name in challengers if name != challenger),
    }


@dataclass(frozen=True, slots=True)
class _TieGroup:
    probability: float
    group_size: int
    raw_values: int
    slots_before: int
    main_before: int
    chinext_before: int
    star_before: int
    selected: int
    competing_rejections: int
    competing_codes: tuple[str, ...]


def BoundaryTies(signals: tuple[StudySignal, ...], ranking: StudyRanking) -> tuple[_TieGroup, ...]:
    """A tied reject can compete only if both quotas were open when its group began."""
    by_code = {signal.code: signal for signal in signals}
    selected = frozenset(ranking.selected)
    used: Counter[Board] = Counter()
    groups = []
    for probability, codes in groupby(ranking.ordered, key=lambda code: by_code[code].probability):
        remaining = 6 - used.total()
        if not remaining:
            break
        rows = tuple(by_code[code] for code in codes)
        winners = tuple(item for item in rows if item.code in selected)
        if len(rows) > 1 and winners:
            competing = tuple(item.code for item in rows if item.code not in selected and used[item.board] < 4)
            groups.append(_TieGroup(
                probability,
                len(rows),
                len({item.raw for item in rows}),
                remaining,
                4 - used[Board.MAIN],
                4 - used[Board.CHINEXT],
                4 - used[Board.STAR],
                len(winners),
                len(competing),
                competing,
            ))
        used.update(item.board for item in winners)
    return tuple(groups)


@dataclass(frozen=True, slots=True)
class _Head:
    counts: StudyCount
    return_pct: float | None


def _head(day: StudyForecast, codes: tuple[str, ...]) -> _Head:
    results = {item.code: item for item in day.outcomes}
    outcomes = tuple(results[code] for code in codes)
    priced = tuple(row.return_pct for row in outcomes if row.return_pct is not None)
    return _Head(
        CountLabels(tuple(row.hit for row in outcomes)),
        fmean(priced) if priced and len(priced) == len(outcomes) else None,
    )


def _paired_head(
    pairs: list[tuple[_Head, _Head]], size: int,
) -> dict[str, object]:
    settled = [
        pair for pair in pairs if all(item.counts.count == size and not item.counts.pending for item in pair)
    ]
    priced = [pair for pair in settled if all(item.return_pct is not None for item in pair)]
    hits = [sum(pair[i].counts.hits for pair in settled) for i in (0, 1)]
    changes = [trial.counts.hits - base.counts.hits for base, trial in settled]
    return {
        "settled_days": len(settled), "priced_days": len(priced), "slots_per_arm": len(settled) * size,
        "hits": hits if settled else None,
        "mean_return_pct": [
            fmean(value for pair in priced if (value := pair[i].return_pct) is not None) for i in (0, 1)
        ] if priced else None,
        "challenger_wins": sum(value > 0 for value in changes), "ties": changes.count(0),
        "challenger_losses": sum(value < 0 for value in changes),
        "days_with_hits": [sum(pair[i].counts.hits > 0 for pair in settled) for i in (0, 1)],
    }


def RankComparison(
    arms: tuple[StudyCandidate, StudyCandidate],
    runs: tuple[StudyRun, StudyRun],
    split: StudySplit,
    calendar: tuple[date, ...],
    costs: tuple[float, ...],
    admissions: tuple[RankAdmission, ...],
    write_day: Callable[[bytes], None],
    *,
    identity: str,
    check: Callable[[], None],
    challengers: tuple[str, ...],
) -> dict[str, object]:
    """Compare a fixed population. Missing prices never enter the head-return denominator."""
    names = tuple(arm.algorithm for arm in arms)
    if names[0] in challengers or names[1] not in challengers:
        raise ValueError("tomorrow_inference_family_invalid")
    if costs != tuple(bps / 10_000 for bps in SELECTION_COST_BPS):
        raise ValueError("tomorrow_rank_primary_cost_changed")
    complete_scores: dict[str, list[float]] = {name: [] for name in names}
    filtered = tuple(
        replace(run, forecasts=tuple(
            AdmitStudyDay(day, gate) for day, gate in zip(run.forecasts, admissions, strict=True)
        )) for run in runs
    )
    report: dict[str, object] = {}
    seats_by_arm: dict[str, list[SeatDay]] = {name: [] for name in names}
    heads: dict[int, list[tuple[_Head, _Head]]] = {1: [], 3: [], 6: []}
    changed = swaps = 0
    daily: list[dict[str, object]] = []
    measured = tuple(
        MeasureCandidate(arm, run, arms[0], filtered[0] if index else None, (split,), calendar, costs)
        for index, (arm, run) in enumerate(zip(arms, filtered, strict=True))
    )
    for name, metrics in zip(names, measured, strict=True):
        report[name] = {
            "issues": metrics.issues,
            "calibration": asdict(metrics.receipts[0]),
            "probabilities": [
                asdict(item) for item in metrics.segments if item.dimension in ("population", "board", "regime")
            ],
            "raw_ties": metrics.raw_score_ties,
            "probability_ties": metrics.probability_ties,
        }
    for index, (original, trial) in enumerate(zip(filtered[0].forecasts, filtered[1].forecasts, strict=True)):
        full = tuple(run.forecasts[index] for run in runs)
        if (
            original.eligible != trial.eligible or original.model_population != trial.model_population
            or original.missing_factors != trial.missing_factors or original.regime != trial.regime
            or original.outcomes != trial.outcomes
            or tuple(s.code for s in original.signals) != tuple(s.code for s in trial.signals)
            or full[0].model_population != full[1].model_population
            or tuple(s.code for s in full[0].signals) != tuple(s.code for s in full[1].signals)
        ):
            raise ValueError("tomorrow_rank_population_changed")
        row: dict[str, object] = {
            "date": original.trade_date.isoformat(), "regime": original.regime, "eligible": len(original.eligible),
            "model_population": len(original.model_population), "predicted": len(original.signals),
        }
        rankings = []
        for arm, day, metrics, before in zip(arms, (original, trial), measured, full, strict=True):
            ranking = RankStudySignals(arm, day.signals)
            if len(ranking.ordered) != len(day.signals) or any(
                not isfinite(item.raw) or item.board not in _BOARDS for item in day.signals
            ):
                raise ValueError("tomorrow_rank_signal_invalid")
            rankings.append(ranking)
            selected = metrics.days[index]
            ties = BoundaryTies(day.signals, ranking)
            ordered = RankStudySignals(arm, before.signals).ordered
            score, issue = FullPopulationNdcg(before, ordered, selected.benchmark_pct, costs[0])
            observed = ObserveSeats(day, ranking, selected, admissions[index])
            seats_by_arm[arm.algorithm].append(observed)
            if score is not None:
                complete_scores[arm.algorithm].append(score)
            signals = {item.code: item for item in before.signals}
            positions = {code: rank for rank, code in enumerate(ranking.ordered, 1)}
            seats = {code: rank for rank, code in enumerate(ranking.selected, 1)}
            rows = []
            for code, board, _ in before.model_population:
                signal = signals.get(code)
                rows.append((
                    code, board.value, signal.raw if signal else None, signal.probability if signal else None,
                    positions.get(code), seats.get(code),
                ))
            write_day((json.dumps({
                "date": row["date"], "algorithm": arm.algorithm,
                "columns": ("code", "board", "raw", "probability", "admitted_rank", "seat"),
                "rows": rows, "competing_codes": [code for group in ties for code in group.competing_codes],
            }, allow_nan=False, separators=(",", ":")) + "\n").encode())
            detail = {
                "seat_summary": SeatSummary((observed,)),
                "signals_hash": CanonicalResearchHash(tuple((s.code, s.raw, s.probability) for s in day.signals)),
                "unique_raw": len({item.raw for item in day.signals}),
                "unique_probabilities": len({item.probability for item in day.signals}),
                "competing_rejections": sum(group.competing_rejections for group in ties),
                "selected_tie_groups": [
                    {key: value for key, value in asdict(group).items() if key != "competing_codes"} for group in ties
                ],
                "seats": ranking.selected, "full_population_net_return_ndcg_at_6": score,
                "full_population_gap": issue,
                "close_losses_at_least_5pct": selected.severe_losses, "turnover": selected.turnover,
                "binary_ndcg_at_6": selected.ndcg, "net_excess_pct": selected.net_excess_pct or None,
                "heads": {str(size): asdict(_head(day, ranking.selected[:size])) for size in heads},
            }
            row[arm.algorithm] = detail
        base, test = rankings
        for size in heads:
            heads[size].append((_head(original, base.selected[:size]), _head(trial, test.selected[:size])))
        incoming = tuple(code for code in test.selected if code not in base.selected)
        outgoing = tuple(code for code in base.selected if code not in test.selected)
        row["incoming"] = asdict(_head(trial, incoming))
        row["outgoing"] = asdict(_head(original, outgoing))
        row["incoming_codes"] = incoming
        row["outgoing_codes"] = outgoing
        row["seat_changes"] = SeatChanges(original, trial, base, test, admissions[index])
        changed += bool(incoming or outgoing)
        swaps += len(incoming)
        daily.append(row)
    comparable = bool(daily) and all(len(values) == len(daily) for values in complete_scores.values())
    means = [fmean(complete_scores[name]) for name in names] if comparable else None
    return {
        "order": names, "arms": report, "daily": daily, "replacement_days": changed, "incoming_seats": swaps,
        "paired": {str(size): _paired_head(pairs, size) for size, pairs in heads.items()},
        "fixed_six_inference": FixedSeatInference(
            measured[0].days,
            measured[1].days,
            calendar,
            identity=identity,
            challenger=names[1],
            challengers=challengers,
            check=check,
        ),
        "seat_diagnostics": {name: SeatDiagnostics(tuple(rows), calendar) for name, rows in seats_by_arm.items()},
        "full_population_net_return_ndcg_at_6": means,
        "full_population_improved": means[1] > means[0] if means else None,
        "ranking_population": "daily_eligible_before_heat_and_veto", "ranking_cost_bp": 20,
    }


__all__ = [
    "AdmitStudyDay",
    "BoundaryTies",
    "FixedSeatInference",
    "FullPopulationNdcg",
    "ObserveSeats",
    "RankAdmission",
    "RankComparison",
    "SeatChanges",
    "SeatDay",
    "SeatDiagnostics",
    "SeatSummary",
    "StudyStageMembers",
]
