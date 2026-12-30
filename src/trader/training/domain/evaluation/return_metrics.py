"""Close-to-close diagnostics on locked study seats. All returns are percentage points."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import date
from math import fsum, isfinite
from typing import TypeAlias

from trader.recommendation.domain.outcomes.prediction_target import PredictionTarget
from trader.recommendation.domain.publication.models import Strategy
from trader.recommendation.domain.scoring.profile_identity import ScoringProfileId
from trader.training.domain.evaluation.frozen_baseline import BASELINE_SEATS
from trader.training.domain.evaluation.return_study import ReturnRanking
from trader.training.domain.evaluation.selection_experiment import SELECTION_COST_BPS
from trader.training.domain.evaluation.study_selection import StudyRealization

ReturnOutcomes: TypeAlias = tuple[tuple[date, tuple[StudyRealization, ...]], ...]


@dataclass(frozen=True, slots=True)
class ReturnCostMetrics:
    bps: int
    selected_mean_pct: float | None
    fixed_six_mean_pct: float | None
    known_selected_mean_pct: float | None


@dataclass(frozen=True, slots=True)
class ReturnSummary:
    """Universe and scored count stock-days. Downside counts refer to priced seats only."""

    slots: int
    selected: int
    empty_days: int
    complete_days: int
    universe: int
    scored: int
    hits: int
    pending: int
    priced: int
    negative: int
    losses_at_least_five_pct: int
    hit_rate: float | None
    known_mean_pct: float | None
    mean_pct: float | None
    fixed_six_mean_pct: float | None
    costs: tuple[ReturnCostMetrics, ...]


@dataclass(frozen=True, slots=True)
class ReturnDayMetrics:
    trade_date: date
    selected: tuple[str, ...]
    probabilities: tuple[float, ...]
    hits: tuple[bool | None, ...]
    returns_pct: tuple[float | None, ...]
    summary: ReturnSummary


@dataclass(frozen=True, slots=True)
class ReturnMetrics:
    days: tuple[ReturnDayMetrics, ...]
    total: ReturnSummary


@dataclass(frozen=True, slots=True)
class ReturnReport:
    """A single model and its same-pool controls. No independent acceptance decision."""

    profile: ScoringProfileId
    strategy: Strategy
    model: str
    factors: tuple[str, ...]
    scope: str
    hit_rows: int
    return_rows: int
    calibration_rows: int
    calibration_method: str
    raw_slope: float | None
    slope: float | None
    constant: bool
    grouping_issue: str | None
    candidate: ReturnMetrics
    matched_original_days: int
    matched_original: ReturnMetrics | None
    matched_local: ReturnMetrics | None
    matched_local_proxy: ReturnMetrics | None


def ValidateReturnOutcomes(target: PredictionTarget, outcomes: ReturnOutcomes) -> None:
    """A confirmed suspension can settle Tomorrow's binary miss without a closing price."""
    for _, rows in outcomes:
        if len({row.code for row in rows}) != len(rows):
            raise ValueError("return_outcome_duplicate_code")
        for row in rows:
            value = row.return_pct
            if value is None:
                if row.hit is None or target.strategy is Strategy.TOMORROW and row.hit is False:
                    continue
            elif isfinite(value) and value >= -100 and row.hit is (value >= target.threshold_bps / 100):
                continue
            raise ValueError("return_outcome_invalid")


def _summary(
    hits: tuple[bool | None, ...], prices: tuple[float | None, ...], *,
    universe: int, scored: int, days: int, empty_days: int, complete_days: int,
) -> ReturnSummary:
    slots = BASELINE_SEATS * days
    selected = len(prices)
    pending = hits.count(None)
    known = selected - pending
    positives = hits.count(True)
    priced = tuple(value for value in prices if value is not None)
    complete = len(priced) == selected
    gross = fsum(priced)
    observed = gross / len(priced) if priced else None
    # A D25 observation already averages its four horizons. Each selected seat pays one round trip.
    costs = tuple(
        ReturnCostMetrics(
            bps,
            (gross - selected * bps / 100) / selected if complete and selected else None,
            (gross - selected * bps / 100) / slots if complete else None,
            observed - bps / 100 if observed is not None else None,
        )
        for bps in SELECTION_COST_BPS[:2]
    )
    return ReturnSummary(
        slots, selected, empty_days, complete_days, universe, scored, positives, pending, len(priced),
        sum(value < 0 for value in priced), sum(value <= -5 for value in priced),
        positives / known if known else None, observed, observed if complete else None,
        gross / slots if complete else None, costs,
    )


def MeasureReturnRankings(
    rankings: tuple[ReturnRanking, ...], outcomes: ReturnOutcomes, check: Callable[[], None],
) -> ReturnMetrics:
    """Join by signal date and security after selection, without reranking on available outcomes."""
    if not rankings:
        raise ValueError("return_evaluation_missing")
    days = []
    for ranking, (day, rows) in zip(rankings, outcomes, strict=True):
        check()
        results = {row.code: row for row in rows}
        selected = ranking.seats.selected
        if ranking.trade_date != day or not results.keys() >= set(ranking.seats.ordered):
            raise ValueError("return_outcome_population_mismatch")
        hits = tuple(results[code].hit for code in selected)
        prices = tuple(results[code].return_pct for code in selected)
        probability = {row.code: row.probability for row in ranking.signals if row.code in selected}
        summary = _summary(
            hits, prices, universe=len(rows), scored=len(ranking.signals), days=1,
            empty_days=int(not selected), complete_days=int(None not in prices),
        )
        days.append(ReturnDayMetrics(day, selected, tuple(probability[code] for code in selected), hits, prices, summary))
    total = _summary(
        tuple(value for item in days for value in item.hits),
        tuple(value for item in days for value in item.returns_pct),
        universe=sum(item.summary.universe for item in days), scored=sum(item.summary.scored for item in days),
        days=len(days), empty_days=sum(item.summary.empty_days for item in days),
        complete_days=sum(item.summary.complete_days for item in days),
    )
    return ReturnMetrics(tuple(days), total)
