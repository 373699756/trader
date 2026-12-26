"""Explain same-day ties and seat changes for the two Tomorrow V3 development arms."""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable
from dataclasses import asdict, dataclass, replace
from datetime import date
from itertools import groupby
import json
from math import isfinite
from statistics import fmean

from trader.recommendation.domain.market.models import Board
from trader.training.domain.evaluation.baseline import ReturnNdcgAtSix
from trader.training.domain.evaluation.research_identity import CanonicalResearchHash
from trader.training.domain.evaluation.study_metrics import MeasureCandidate
from trader.training.domain.evaluation.study_run import StudyRun
from trader.training.domain.evaluation.study_schedule import StudyCandidate, StudySplit
from trader.training.domain.evaluation.study_selection import (
    CountLabels,
    RankStudySignals,
    StudyCount,
    StudyForecast,
    StudyRanking,
    StudySignal,
)

_BOARDS = (Board.MAIN, Board.CHINEXT, Board.STAR)


@dataclass(frozen=True, slots=True)
class RankAdmission:
    trade_date: date
    retained: tuple[str, ...]
    vetoes: tuple[str, ...]


def _admit(day: StudyForecast, gate: RankAdmission) -> StudyForecast:
    retained = frozenset(gate.retained)
    if (
        day.trade_date != gate.trade_date or tuple(row[0] for row in day.model_population) != day.eligible
        or len(retained) != len(gate.retained) or not retained.issubset(day.eligible)
    ):
        raise ValueError("tomorrow_rank_admission_invalid")
    return replace(
        day, signals=tuple(item for item in day.signals if item.code in retained),
        model_population=tuple(row for row in day.model_population if row[0] in retained),
        missing_factors=tuple(code for code in day.missing_factors if code in retained),
        company_vetoes=gate.vetoes,
    )


def _net_ndcg(
    day: StudyForecast, arm: StudyCandidate, benchmark: float | None, cost: float,
) -> tuple[float | None, str | None]:
    ordered = RankStudySignals(arm, day.signals).ordered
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
) -> dict[str, object]:
    """Compare a fixed population. Missing prices never enter the head-return denominator."""
    names = tuple(arm.algorithm for arm in arms)
    if not costs or costs[0] != 0.002:
        raise ValueError("tomorrow_rank_primary_cost_changed")
    complete_scores: dict[str, list[float]] = {name: [] for name in names}
    filtered = tuple(
        replace(run, forecasts=tuple(
            _admit(day, gate) for day, gate in zip(run.forecasts, admissions, strict=True)
        )) for run in runs
    )
    report: dict[str, object] = {}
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
            score, issue = _net_ndcg(before, arm, selected.benchmark_pct, costs[0])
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
        changed += bool(incoming or outgoing)
        swaps += len(incoming)
        daily.append(row)
    comparable = bool(daily) and all(len(values) == len(daily) for values in complete_scores.values())
    means = [fmean(complete_scores[name]) for name in names] if comparable else None
    return {
        "order": names, "arms": report, "daily": daily, "replacement_days": changed, "incoming_seats": swaps,
        "paired": {str(size): _paired_head(pairs, size) for size, pairs in heads.items()},
        "full_population_net_return_ndcg_at_6": means,
        "full_population_improved": means[1] > means[0] if means else None,
        "ranking_population": "daily_eligible_before_heat_and_veto", "ranking_cost_bp": 20,
    }


__all__ = ["BoundaryTies", "RankAdmission", "RankComparison"]
