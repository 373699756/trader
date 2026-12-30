"""Paired daily selection diagnostics for the Tomorrow V1 and V2 studies."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import asdict, dataclass, replace
from datetime import date
from math import isfinite
from statistics import fmean

from scripts.training.models.d25_market_metrics import MarketPairMetrics
from scripts.training.models.tomorrow_failure_analysis import FailureStudy
from scripts.training.models.tomorrow_loss_weight import LOSS_WEIGHT_CHANGE
from scripts.training.models.tomorrow_rank_metrics import (
    AdmitStudyDay,
    FixedSeatInference,
    FullPopulationNdcg,
    ObserveSeats,
    RankAdmission,
    SeatChanges,
    SeatDay,
    SeatDiagnostics,
    SeatSummary,
)
from trader.recommendation.domain.publication.models import Strategy
from trader.training.domain.evaluation.baseline import QuantileBucket
from trader.training.domain.evaluation.frozen_baseline import BASELINE_SEATS
from trader.training.domain.evaluation.probability_errors import MeasureProbabilityErrors
from trader.training.domain.evaluation.selection_experiment import SELECTION_COST_BPS
from trader.training.domain.evaluation.study_run import StudyRun
from trader.training.domain.evaluation.study_schedule import StudyCandidate, StudySplit
from trader.training.domain.evaluation.study_selection import (
    CountLabels,
    EvaluateStudyDay,
    RankStudySignals,
    SelectionDay,
    SelectStudySeats,
    StudyForecast,
    StudyProbabilityMetrics,
    StudyRanking,
    StudyRealization,
    StudySignal,
    SumCounts,
)

_ORDER = ("control", "candidate")
_HIGH_VOLATILITY_PCT = 4.0


@dataclass(frozen=True, slots=True)
class VolatilityDay:
    """Completed returns only, aligned to the entire pre-filter population."""

    trade_date: date
    values: tuple[tuple[str, float | None], ...]


def _volatility_order(
    signals: tuple[StudySignal, ...], ranking: StudyRanking, values: dict[str, float | None],
) -> StudyRanking:
    """Stable partition of known positions only. Rerun board caps after changing the order."""
    boards = {item.code: item.board for item in signals}
    head = ranking.ordered[:20]
    known = [(code, value) for code in head if (value := values[code]) is not None]
    ordered = iter(code for code, _ in sorted(known, key=lambda pair: pair[1] >= _HIGH_VOLATILITY_PCT))
    revised = tuple(code if values[code] is None else next(ordered) for code in head) + ranking.ordered[20:]
    return SelectStudySeats(tuple((code, boards[code]) for code in revised))


@dataclass(frozen=True, slots=True)
class AdmittedLocal:
    """V1 local scores recalculated on the post-filter cross section."""

    full: tuple[tuple[str, float], ...]
    rolling: tuple[tuple[str, float], ...]


def _local_view(day: StudyForecast, values: tuple[tuple[str, float], ...]) -> StudyForecast:
    scores = dict(values)
    if (
        len(scores) != len(values) or any(not isfinite(value) for value in scores.values())
        or not scores.keys() <= {row[0] for row in day.model_population}
        or any(signal.code not in scores for signal in day.signals)
    ):
        raise ValueError("tomorrow_local_coverage_changed")
    return replace(day, signals=tuple(replace(item, local_score=scores[item.code]) for item in day.signals))


def _rank(
    arm: StudyCandidate, day: StudyForecast, downside: tuple[float, ...] | None,
) -> tuple[StudyRanking, dict[str, float]]:
    ranking = RankStudySignals(arm, day.signals)
    if downside is None:
        return ranking, {}
    if len(day.signals) != len(downside) or any(
        isinstance(value, bool) or not isfinite(value) or not 0 <= value <= 1 for value in downside
    ):
        raise ValueError("tomorrow_downside_alignment_invalid")
    losses = {signal.code: value for signal, value in zip(day.signals, downside, strict=True)}
    by_code = {signal.code: signal for signal in day.signals}
    ordered = sorted(ranking.ordered, key=lambda code: (losses[code] - by_code[code].probability, code))
    return SelectStudySeats(tuple((code, by_code[code].board) for code in ordered)), losses


def _restrict_order(day: StudyForecast, ranking: StudyRanking, allowed: set[str]) -> StudyRanking:
    boards = {signal.code: signal.board for signal in day.signals}
    return SelectStudySeats(tuple((code, boards[code]) for code in ranking.ordered if code in allowed))


def _score_buckets(day: StudyForecast, ranking: StudyRanking) -> dict[str, object]:
    scores = {item.code: item.local_score for item in day.signals if item.local_score is not None}
    buckets = QuantileBucket(tuple((code, scores[code]) for code in ranking.ordered))
    outcomes = {item.code: item.hit for item in day.outcomes}
    return {
        str(group): {
            stage: asdict(CountLabels(tuple(outcomes[code] for code in codes if buckets[code] == group)))
            for stage, codes in (
                ("selected", ranking.selected), ("board_limited", ranking.board_exclusions),
                ("lower_rank", ranking.rank_exclusions),
            )
        }
        for group in range(1, 6)
    }


def _outcome_summary(
    selected: tuple[StudyRealization, ...], size: int | None = None, metrics: SelectionDay | None = None,
) -> dict[str, object]:
    prices = tuple(item.return_pct for item in selected if item.return_pct is not None)
    mean = fmean(prices) if prices and len(prices) == len(selected) else None
    summary: dict[str, object] = {
        **asdict(CountLabels(tuple(item.hit for item in selected))),
        "close_losses_at_least_5pct": sum(price <= -5 for price in prices),
        "unpriced": len(selected) - len(prices),
        "mean_return_pct": mean,
    }
    if metrics is not None:
        net = tuple(mean - bps / 100 for bps in SELECTION_COST_BPS) if mean is not None and len(prices) == size else ()
        excess = metrics.net_excess_pct if size == BASELINE_SEATS and net else ()
        if size != BASELINE_SEATS and metrics.benchmark_pct is not None:
            excess = tuple(value - metrics.benchmark_pct for value in net)
        summary.update(net_return_pct=net or None, net_excess_pct=excess or None)
    return summary


def _day(
    day: StudyForecast,
    ranking: StudyRanking,
    losses: dict[str, float],
    metrics: SelectionDay,
    results: dict[str, StudyRealization],
) -> dict[str, object]:
    signals = {row.code: row for row in day.signals}
    return {
        "rankable": len(ranking.ordered),
        "missing_factors": asdict(metrics.missing_features),
        "model_unavailable": asdict(metrics.model_unavailable),
        "board_limited": asdict(metrics.board_limited),
        "lower_rank": asdict(metrics.lower_rank),
        "seats": ranking.selected,
        "seat_details": [
            {
                "code": code,
                "target_probability": signals[code].probability,
                "local_score": signals[code].local_score,
                "downside_probability": losses.get(code),
                "research_probability_difference": signals[code].probability - losses[code] if losses else None,
                "hit": results[code].hit,
                "return_pct": results[code].return_pct,
            }
            for code in ranking.selected
        ],
        "heads": {
            str(size): _outcome_summary(tuple(results[code] for code in ranking.selected[:size]), size, metrics)
            for size in (1, 3, BASELINE_SEATS)
        },
        "turnover": metrics.turnover,
        "benchmark_pct": metrics.benchmark_pct,
        "net_excess_pct": (metrics.net_excess_pct or None) if metrics.selected.count == BASELINE_SEATS else None,
    }


def _rank_bands(
    day: StudyForecast,
    original: StudyRanking,
    revised: StudyRanking,
    values: dict[str, float | None],
    results: dict[str, StudyRealization],
) -> dict[str, object]:
    signals = {row.code: row for row in day.signals}
    positions = {code: i for i, code in enumerate(revised.ordered, 1)}
    union = set(original.ordered[:20]) | set(original.selected) | set(revised.selected)
    return {
        "first_six": _outcome_summary(tuple(results[c] for c in original.ordered[:6])),
        "seven_to_twenty": _outcome_summary(tuple(results[c] for c in original.ordered[6:20])),
        "rankable_unknown_volatility": sum(values[c] is None for c in original.ordered),
        "top20_unknown_volatility": sum(values[c] is None for c in original.ordered[:20]),
        "threshold_pct": _HIGH_VOLATILITY_PCT,
        "observations": [
            {
                "code": code, "board": signals[code].board.value, "industry": signals[code].industry,
                "original_rank": rank, "revised_rank": positions[code],
                "original_seat": code in original.selected, "revised_seat": code in revised.selected,
                "volatility_20d": values[code], "target_probability": signals[code].probability,
                "hit": results[code].hit, "return_pct": results[code].return_pct,
            }
            for rank, code in enumerate(original.ordered, 1) if code in union
        ],
    }


def SelectionComparison(
    arms: tuple[StudyCandidate, StudyCandidate],
    runs: tuple[StudyRun, StudyRun],
    split: StudySplit,
    calendar: tuple[date, ...],
    costs: tuple[float, ...],
    downside: tuple[tuple[float, ...], ...] | None = None,
    *,
    admissions: tuple[RankAdmission, ...],
    identity: str,
    check: Callable[[], None],
    admitted_local: tuple[AdmittedLocal, ...] | None = None,
    volatility: tuple[VolatilityDay, ...] | None = None,
) -> dict[str, object]:
    """Keep the original target probabilities, including when only the selection order changes."""
    control, candidate = arms
    dates = split.evaluation
    weighted = candidate.change == LOSS_WEIGHT_CHANGE
    if (
        control.profile not in {"v1", "v2"} or control.profile != candidate.profile
        or control.target.strategy is not Strategy.TOMORROW or control.target != candidate.target
        or control.target.threshold_bps != 500 or control.group != candidate.group
        or any(arm.local_rule == "probability" for arm in arms)
        or (control.profile == "v1") != (admitted_local is not None)
        or admitted_local is not None and len(admitted_local) != len(dates)
        or (control.profile == "v2") != (downside is not None or volatility is not None or weighted)
        or weighted and (
            downside is not None or volatility is not None
            or control != StudyCandidate("v2", control.target, "lightgbm", len(split.fitting), ())
            or candidate != replace(control, change=LOSS_WEIGHT_CHANGE)
        )
        or downside is not None and volatility is not None
        or (candidate.change == "volatility_top20") != (volatility is not None)
        or volatility is not None and (
            tuple(item.trade_date for item in volatility) != dates or runs[0] != runs[1]
            or candidate != replace(control, change="volatility_top20")
        )
        or downside is not None and (len(downside) != len(dates) or runs[0] != runs[1])
        or costs != tuple(bps / 10_000 for bps in SELECTION_COST_BPS)
    ):
        raise ValueError("tomorrow_selection_arms_invalid")
    if (
        not dates or dates != tuple(sorted(set(dates))) or calendar != tuple(sorted(set(calendar)))
        or not set(dates) <= set(calendar)
        or tuple(item.trade_date for item in admissions) != dates
        or any(run.unavailable is not None or len(run.receipts) != 1
               or tuple(day.trade_date for day in run.forecasts) != dates for run in runs)
    ):
        raise ValueError("tomorrow_selection_dates_invalid")

    positions = {day: i for i, day in enumerate(calendar)}
    daily = []
    measures: tuple[list[SelectionDay], list[SelectionDay]] = ([], [])
    summaries: tuple[list[SeatDay], list[SeatDay]] = ([], [])
    full_scores: tuple[list[float], list[float]] = ([], [])
    common_probabilities: tuple[list[tuple[float, float, float]], list[tuple[float, float, float]]] = ([], [])
    downside_observations: list[tuple[float, float]] = []
    swaps: dict[int, tuple[list[StudyRealization], list[StudyRealization]]] = {
        regime: ([], []) for regime in (-1, 0, 1)
    }
    previous: list[frozenset[str] | None] = [None, None]
    replacements = incoming_seats = 0
    study = FailureStudy()
    for index, (original, proposed) in enumerate(zip(runs[0].forecasts, runs[1].forecasts, strict=True)):
        check()
        if (
            original.eligible != proposed.eligible or original.outcomes != proposed.outcomes
            or original.regime not in swaps or original.regime != proposed.regime
            or original.model_population != proposed.model_population
            or original.company_exclusions != proposed.company_exclusions
        ):
            raise ValueError("tomorrow_selection_population_changed")
        gate = admissions[index]
        base, trial = AdmitStudyDay(original, gate), AdmitStudyDay(proposed, gate)
        if admitted_local is not None:
            local = admitted_local[index]
            base, trial = _local_view(base, local.full), _local_view(trial, local.rolling)
        consecutive = index > 0 and positions[dates[index]] == positions[dates[index - 1]] + 1
        row: dict[str, object] = {
            "date": base.trade_date.isoformat(), "regime": base.regime,
            "eligible": len(base.eligible), "model_population": len(base.model_population),
            "company_vetoes": len(base.company_vetoes),
        }
        # Neither order depends on the realized labels or prices.
        full = (_rank(control, original, None), _rank(candidate, proposed, downside[index] if downside is not None else None))
        if admitted_local is not None:
            ranked = RankStudySignals(control, base.signals), RankStudySignals(candidate, trial.signals)
        else:
            retained = set(gate.retained)
            ranked = _restrict_order(base, full[0][0], retained), _restrict_order(trial, full[1][0], retained)
        if volatility is not None:
            observed_values = volatility[index].values
            if (
                tuple(code for code, _ in observed_values) != original.eligible
                or any(value is not None and (isinstance(value, bool) or not isfinite(value) or value < 0)
                       for _, value in observed_values)
            ):
                raise ValueError("tomorrow_volatility_alignment_invalid")
            values = dict(observed_values)
            # Heat exclusions can move new names into the first twenty. Partition each pool separately.
            full = full[0], (_volatility_order(original.signals, full[0][0], values), full[1][1])
            ranked = ranked[0], _volatility_order(base.signals, ranked[0], values)
        left, right = ranked
        if weighted and set(full[0][0].ordered) != set(full[1][0].ordered):
            raise ValueError("tomorrow_weighted_coverage_changed")
        common = set(left.ordered).intersection(right.ordered)
        results = {item.code: item for item in base.outcomes}
        common_hits: list[int | None] = []
        for i, (day, before) in enumerate(((base, original), (trial, proposed))):
            ranking = ranked[i]
            unfiltered, losses = full[i]
            metrics = EvaluateStudyDay(
                arms[i],
                day,
                ranking,
                previous[i] if consecutive else None,
                costs,
                None,
                control,
            )
            measures[i].append(metrics)
            previous[i] = frozenset(ranking.selected)
            score, issue = FullPopulationNdcg(before, unfiltered.ordered, metrics.benchmark_pct, costs[0])
            if score is not None:
                full_scores[i].append(score)
            observed = ObserveSeats(day, ranking, metrics, gate)
            summaries[i].append(observed)
            detail = _day(day, ranking, losses, metrics, results)
            detail.update(
                full_population_net_return_ndcg_at_6=score, full_population_gap=issue,
                pre_filter_rankable=len(unfiltered.ordered), seat_summary=SeatSummary((observed,)),
                fixed_six_net_excess_pct=metrics.net_excess_pct or None,
            )
            if admitted_local is not None:
                detail["local_score_quintiles"] = _score_buckets(day, ranking)
            shared = _restrict_order(day, ranking, common)
            shared_results = tuple(results[c] for c in shared.selected)
            shared_count = CountLabels(tuple(result.hit for result in shared_results))
            common_hits.append(shared_count.hits if shared_count.count and not shared_count.pending else None)
            detail["common_seats"] = shared.selected
            detail["common_outcomes"] = _outcome_summary(shared_results) if common else None
            common_probabilities[i].extend(
                (item.probability, float(hit), runs[i].receipts[0].training_prevalence)
                for item in day.signals if item.code in common and (hit := results[item.code].hit) is not None
            )
            if losses:
                downside_observations.extend(
                    (losses[code], float(price <= -5)) for code in ranking.ordered
                    if (price := results[code].return_pct) is not None
                )
            row[_ORDER[i]] = detail
        if volatility is not None:
            row["rank_bands"] = _rank_bands(base, left, right, values, results)
        incoming = tuple(code for code in right.selected if code not in left.selected)
        outgoing = tuple(code for code in left.selected if code not in right.selected)
        row["common_rankable"] = len(common)
        row["common_paired_hits"] = common_hits if None not in common_hits else None
        row["incoming_codes"], row["outgoing_codes"] = incoming, outgoing
        row["seat_changes"] = SeatChanges(base, trial, left, right, gate)
        row["swap_hit_delta"] = (
            sum(results[c].hit is True for c in incoming) - sum(results[c].hit is True for c in outgoing)
            if all(results[c].hit is not None for c in incoming + outgoing) else None
        )
        for i, (name, codes) in enumerate((("incoming", incoming), ("outgoing", outgoing))):
            outcomes = tuple(results[c] for c in codes)
            row[name] = _outcome_summary(outcomes)
            swaps[base.regime][i].extend(outcomes)
        replacements += bool(incoming or outgoing)
        incoming_seats += len(incoming)
        study.add(original, base, gate, full[0][0], left)
        daily.append(row)

    complete = all(len(values) == len(dates) for values in full_scores)
    means = [fmean(values) for values in full_scores] if complete else None
    probability = tuple(StudyProbabilityMetrics(tuple(values)) for values in common_probabilities)
    return {
        "order": _ORDER,
        "failure_analysis": study.report(),
        "arms": {
            name: {
                "id": arm.identifier,
                "ranking": "volatility_top20" if i and volatility is not None else (
                    "probability_minus_downside" if i and downside is not None else
                    "local_score" if arm.profile == "v1" else "target_probability"
                ),
                "calibration": asdict(runs[i].receipts[0]),
                "common_probabilities": asdict(probability[i]),
                "selected": asdict(SumCounts(tuple(day.selected for day in measures[i]))),
                "close_losses_at_least_5pct": sum(day.severe_losses for day in measures[i]),
                "unpriced": sum(day.selected.count - day.priced for day in measures[i]),
            }
            for i, (name, arm) in enumerate(zip(_ORDER, arms, strict=True))
        },
        "daily": daily,
        "replacement_days": replacements,
        "incoming_seats": incoming_seats,
        "seat_diagnostics": {name: SeatDiagnostics(tuple(summaries[i]), calendar) for i, name in enumerate(_ORDER)},
        "swaps_by_regime": {
            str(regime): {
                "incoming": _outcome_summary(tuple(items[0])), "outgoing": _outcome_summary(tuple(items[1])),
            }
            for regime, items in swaps.items()
        },
        "common_brier_delta": (
            probability[1].brier - probability[0].brier
            if probability[1].brier is not None and probability[0].brier is not None else None
        ),
        "rankable_downside_errors": {
            "priced": len(downside_observations),
            **asdict(MeasureProbabilityErrors(tuple(downside_observations))),
        } if downside is not None else None,
        "paired": MarketPairMetrics(tuple(measures[0]), tuple(measures[1])),
        "fixed_six_inference": FixedSeatInference(
            tuple(measures[0]),
            tuple(measures[1]),
            calendar,
            identity=identity,
            challenger=candidate.identifier,
            challengers=(candidate.identifier,),
            check=check,
        ),
        "cost_bps": SELECTION_COST_BPS,
        "ranking_population": "daily_eligible_before_heat_and_veto", "ranking_cost_bp": SELECTION_COST_BPS[0],
        "full_population_net_return_ndcg_at_6": means,
        "full_population_improved": means[1] > means[0] if means else None,
        "full_population_gap": None if complete else "incomplete_daily_comparisons",
    }


__all__ = [
    "AdmittedLocal",
    "SelectionComparison",
    "VolatilityDay",
]
