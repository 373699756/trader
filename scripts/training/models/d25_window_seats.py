"""Keep the two D25 ranking populations separate and retain only the selected stocks in the report."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
from statistics import fmean
from typing import NamedTuple

from scripts.training.models.d25_market_metrics import MarketPairMetrics
from scripts.training.models.d25_window_metrics import WindowSeatSummary
from scripts.training.models.tomorrow_rank_metrics import FullPopulationNdcg, RankAdmission, SeatChanges
from trader.training.domain.evaluation.frozen_baseline import BASELINE_SEATS
from trader.training.domain.evaluation.selection_experiment import SELECTION_COST_BPS
from trader.training.domain.evaluation.study_metrics import CandidateMetrics
from trader.training.domain.evaluation.study_run import StudyRun
from trader.training.domain.evaluation.study_schedule import StudyCandidate
from trader.training.domain.evaluation.study_selection import (
    EvaluateStudyDay,
    RankStudySignals,
    SelectionDay,
    StudyForecast,
)


def _net_ranking(
    candidate: StudyCandidate, day: StudyForecast, benchmark_pct: float | None, cost: float,
) -> tuple[float | None, str | None]:
    signals = day.pre_filter_signals
    if signals is None:
        # Only identical populations can share the residuals used for selection.
        if tuple(code for code, _, _ in day.model_population) != day.eligible:
            raise ValueError("d25_window_ranking_population_missing")
        signals = day.signals
    ordered = RankStudySignals(candidate, signals).ordered
    return FullPopulationNdcg(day, ordered, benchmark_pct, cost)


def _common_day(
    arm: StudyCandidate,
    day: StudyForecast,
    common: frozenset[str],
    previous: frozenset[str] | None,
    costs: tuple[float, ...],
) -> tuple[SelectionDay, tuple[str, ...]]:
    # Recompute percentiles and board limits on the intersection. Preserve the original benchmark.
    shared = replace(day, signals=tuple(item for item in day.signals if item.code in common))
    ranking = RankStudySignals(arm, shared.signals)
    return EvaluateStudyDay(arm, shared, ranking, previous, costs, None, arm), ranking.selected


class _CoveragePath(NamedTuple):
    control: SelectionDay
    common_control: SelectionDay
    common_candidate: SelectionDay
    candidate: SelectionDay


def _coverage_attribution(common: tuple[_CoveragePath, ...], days: int) -> dict[str, object]:
    """Decompose the same six-slot change along a fixed path, keeping the original market benchmark."""
    settled = tuple(path for path in common if all(not arm.selected.pending for arm in path))
    priced = tuple(path for path in settled if all(arm.net_excess_pct for arm in path))

    def increments(
        rows: tuple[_CoveragePath, ...], value: Callable[[SelectionDay], float],
    ) -> dict[str, float] | None:
        if not rows or len(rows) != days:
            return None
        original, left, right, trial = (
            fmean(value(arm) for arm in column) for column in zip(*rows, strict=True)
        )
        return {
            "restrict_control_to_common": left - original,
            "rerank_common": right - left,
            "restore_candidate_coverage": trial - right,
            "candidate_minus_control": trial - original,
        }

    return {
        "days": days, "common_days": len(common),
        "settled_days": len(settled), "priced_excess_days": len(priced),
        "hit_rate_delta_pp": increments(settled, lambda arm: arm.selected.hits * 100 / BASELINE_SEATS),
        "costs": [
            {
                "cost_bps": bps, "stress_only": bps == 100,
                "net_excess_delta_pct": increments(priced, lambda arm: arm.net_excess_pct[index]),
            }
            for index, bps in enumerate(SELECTION_COST_BPS)
        ],
    }


def WindowSeats(
    candidate: StudyCandidate,
    run: StudyRun,
    base: StudyCandidate,
    control: StudyRun | None,
    metrics: CandidateMetrics,
    costs: tuple[float, ...],
    check: Callable[[], None],
) -> dict[str, object]:
    """Compare daily replacements and rerank the common coverage before releasing each challenger."""
    if costs != tuple(bps / 10_000 for bps in SELECTION_COST_BPS):
        raise ValueError("d25_window_primary_cost_changed")
    daily = []
    scores: list[float] = []
    baseline_scores: list[float] = []
    paths: list[_CoveragePath] = []
    no_overlap_dates: list[str] = []
    previous_base: frozenset[str] | None = None
    previous_trial: frozenset[str] | None = None
    heads: dict[int, list[tuple[int, float]]] = {1: [], 3: [], BASELINE_SEATS: []}
    for index, (day, measured) in enumerate(zip(run.forecasts, metrics.days, strict=True)):
        check()
        ranking = RankStudySignals(candidate, day.signals)
        outcomes = {item.code: item for item in day.outcomes}
        signals = {item.code: item for item in day.signals}
        for size, observations in heads.items():
            selected = tuple(outcomes[code] for code in ranking.selected[:size])
            prices = tuple(item.return_pct for item in selected if item.return_pct is not None)
            if len(prices) == size:
                observations.append((sum(item.hit is True for item in selected), fmean(prices)))
        score, gap = _net_ranking(candidate, day, measured.benchmark_pct, costs[0])
        if score is not None:
            scores.append(score)
        row: dict[str, object] = {
            "date": day.trade_date.isoformat(),
            "eligible": len(day.eligible),
            "model_population": len(day.model_population),
            "scored": len(ranking.ordered),
            "full_population_net_return_ndcg_at_6": score,
            "full_population_gap": gap,
            "seats": [
                {
                    "code": code, "industry": signals[code].industry, "board": signals[code].board.value,
                    "probability": signals[code].probability, "hit": outcomes[code].hit,
                    "return_pct": outcomes[code].return_pct,
                } for code in ranking.selected
            ],
        }
        if control is not None:
            reference = control.forecasts[index]
            if (
                day.trade_date != reference.trade_date or day.eligible != reference.eligible
                or day.model_population != reference.model_population or day.outcomes != reference.outcomes
                or day.missing_factors != reference.missing_factors or day.company_vetoes != reference.company_vetoes
            ):
                raise ValueError("d25_window_pair_changed")
            baseline, _ = _net_ranking(base, reference, measured.benchmark_pct, costs[0])
            if baseline is not None:
                baseline_scores.append(baseline)
            original = RankStudySignals(base, reference.signals)
            common = frozenset(original.ordered).intersection(ranking.ordered)
            if len(common) != measured.common_rows or (
                not common and (measured.common_hits is not None or measured.common_control_hits is not None)
            ):
                raise ValueError("d25_window_common_seats_changed")
            if common:
                old, old_codes = _common_day(base, reference, common, previous_base, costs)
                new, new_codes = _common_day(candidate, day, common, previous_trial, costs)
                if measured.common_hits is not None and (
                    new.selected.hits, old.selected.hits
                ) != (measured.common_hits, measured.common_control_hits):
                    raise ValueError("d25_window_common_seats_changed")
                original_day = EvaluateStudyDay(base, reference, original, None, costs, None, base)
                paths.append(_CoveragePath(original_day, old, new, measured))
                previous_base, previous_trial = frozenset(old_codes), frozenset(new_codes)
            else:
                # A missing comparison breaks the series of consecutive holdings.
                no_overlap_dates.append(day.trade_date.isoformat())
                previous_base = previous_trial = None
                old_codes = new_codes = ()
            # Both arms share the post-filter population, so a changed seat can only exit inside it.
            retained = tuple(code for code, _, _ in day.model_population)
            admission = RankAdmission(day.trade_date, retained, day.company_vetoes)
            row.update({
                "incoming": tuple(code for code in ranking.selected if code not in original.selected),
                "outgoing": tuple(code for code in original.selected if code not in ranking.selected),
                "seat_changes": SeatChanges(reference, day, original, ranking, admission),
                "common_rows": len(common), "common_control": old_codes, "common_candidate": new_codes,
            })
        daily.append(row)
    report: dict[str, object] = {
        "daily": daily, "ranking_cost_bp": 20, "ranking_days": len(scores),
        "ranking_population": "daily_eligible_before_heat_and_veto",
        "priced_heads": {
            str(size): {
                "days": len(observations),
                "hit_rate": fmean(hits / size for hits, _ in observations) if observations else None,
                "mean_return_pct": fmean(value for _, value in observations) if observations else None,
            } for size, observations in heads.items()
        },
    }
    if control is not None:
        complete = bool(daily) and len(scores) == len(baseline_scores) == len(daily)
        left = tuple(path.common_control for path in paths)
        right = tuple(path.common_candidate for path in paths)
        report["common_coverage"] = {
            "no_overlap_dates": no_overlap_dates,
            "control": WindowSeatSummary(left, complete_window=not no_overlap_dates),
            "candidate": WindowSeatSummary(right, complete_window=not no_overlap_dates),
            "paired": MarketPairMetrics(left, right),
            "fixed_six_attribution": _coverage_attribution(tuple(paths), len(daily)),
        }
        report["full_population_net_return_ndcg_at_6"] = {
            "control": fmean(baseline_scores) if complete else None,
            "candidate": fmean(scores) if complete else None,
            "improved": fmean(scores) > fmean(baseline_scores) if complete else None,
        }
    return report
