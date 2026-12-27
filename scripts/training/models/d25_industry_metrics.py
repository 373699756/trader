"""Measure D25 cross-industry calibration and ranking on two disjoint diagnostic partitions."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Collection
from dataclasses import dataclass
from datetime import date
from math import exp, fsum, log
from typing import TypeVar

import numpy as np
from numpy.typing import NDArray

from trader.recommendation.domain.market.factors import AverageRankPercentiles, RoundScore
from trader.recommendation.domain.market.models import Board
from trader.training.domain.evaluation.frozen_baseline import BASELINE_SEATS
from trader.training.domain.evaluation.study_selection import SelectStudySeats

_PRIOR_DAYS = 20
_Key = TypeVar("_Key", date, str)
_Indices = NDArray[np.intp]
_Probabilities = NDArray[np.float64]


@dataclass(frozen=True, slots=True)
class IndustryScores:
    """One model's scored population, including rows with pending labels (-1)."""

    dates: tuple[date, ...]
    codes: tuple[str, ...]
    industries: tuple[str, ...]
    boards: tuple[str, ...]
    probabilities: _Probabilities
    labels: NDArray[np.int8]
    rank_raw: NDArray[np.float64] | None = None

    def __post_init__(self) -> None:
        size = len(self.dates)
        if (
            not size
            or any(not isinstance(col, tuple) or len(col) != size for col in (
                self.dates, self.codes, self.industries, self.boards,
            ))
            or any(type(day) is not date for day in self.dates)
            or any(not isinstance(code, str) or len(code) != 6 or not code.isascii() or not code.isdigit()
                   for code in self.codes)
            or any(not isinstance(key, str) or not key or key.strip() != key for key in self.industries)
            or any(not isinstance(board, str) or board not in (Board.MAIN, Board.CHINEXT, Board.STAR)
                   for board in self.boards)
            or len(set(zip(self.dates, self.codes, strict=True))) != size
        ):
            raise ValueError("d25_industry_coordinates_invalid")
        if (
            not isinstance(self.probabilities, np.ndarray) or self.probabilities.shape != (size,)
            or self.probabilities.dtype != np.float64 or not np.isfinite(self.probabilities).all()
            or np.any((self.probabilities < 0) | (self.probabilities > 1))
            or not isinstance(self.labels, np.ndarray) or self.labels.shape != (size,)
            or self.labels.dtype != np.int8 or not np.isin(self.labels, (-1, 0, 1)).all()
        ):
            raise ValueError("d25_industry_scores_invalid")
        if self.rank_raw is not None:
            if (
                not isinstance(self.rank_raw, np.ndarray) or self.rank_raw.shape != (size,)
                or self.rank_raw.dtype != np.float64 or not np.isfinite(self.rank_raw).all()
            ):
                raise ValueError("d25_industry_rank_raw_invalid")
            rank_raw = self.rank_raw.copy()
            rank_raw.flags.writeable = False
            object.__setattr__(self, "rank_raw", rank_raw)
        probabilities = self.probabilities.copy()
        labels = self.labels.copy()
        probabilities.flags.writeable = labels.flags.writeable = False
        object.__setattr__(self, "probabilities", probabilities)
        object.__setattr__(self, "labels", labels)


def _groups(keys: tuple[_Key, ...], positions: _Indices) -> dict[_Key, _Indices]:
    groups: dict[_Key, list[int]] = defaultdict(list)
    for index in positions.tolist():
        groups[keys[index]].append(index)
    return {key: np.array(rows, dtype=np.intp) for key, rows in groups.items()}


@dataclass(frozen=True, slots=True)
class _Offset:
    days: int
    bias: float | None
    intercept: float


def _estimate(calibration: IndustryScores) -> tuple[float, dict[str, _Offset]]:
    """Shrink both daily rates towards the same global prior, then take their log-odds difference."""
    known = np.flatnonzero(calibration.labels >= 0)
    if not len(known):
        raise ValueError("d25_industry_calibration_empty")
    prior = (int(calibration.labels[known].sum()) + 0.5) / (len(known) + 1)
    offsets: dict[str, _Offset] = {}
    for industry, indices in _groups(calibration.industries, known).items():
        by_day = _groups(calibration.dates, indices)
        days = len(by_day)
        actual = sum(float(calibration.labels[group].mean()) for group in by_day.values())
        forecast = sum(float(calibration.probabilities[group].mean()) for group in by_day.values())

        def shrunk_log_odds(total: float) -> float:
            return log(total + _PRIOR_DAYS * prior) - log(days - total + _PRIOR_DAYS * (1 - prior))

        intercept = shrunk_log_odds(actual) - shrunk_log_odds(forecast)
        offsets[industry] = _Offset(days, (forecast - actual) / days, intercept)
    return prior, offsets


@dataclass(frozen=True, slots=True)
class IndustryRanking:
    trade_date: date
    ordered: tuple[int, ...]
    selected: tuple[int, ...]
    tied_6_7: bool | None
    tied_20_21: bool | None


def _rank(population: IndustryScores, signals: _Probabilities, rows: _Indices) -> IndustryRanking:
    percentiles = AverageRankPercentiles(signals[rows].tolist(), scale=100)
    scores = {i: RoundScore(rank) for i, rank in zip(rows.tolist(), percentiles, strict=True)}
    ordered = tuple(sorted(scores, key=lambda i: (-scores[i], population.codes[i])))
    result = SelectStudySeats(tuple((population.codes[i], Board(population.boards[i])) for i in ordered))
    positions = {population.codes[i]: i for i in ordered}

    def tied(at: int) -> bool | None:
        return scores[ordered[at - 1]] == scores[ordered[at]] if len(ordered) > at else None

    return IndustryRanking(
        population.dates[ordered[0]], ordered, tuple(positions[code] for code in result.selected),
        tied(BASELINE_SEATS), tied(20),
    )


def _concordance(probabilities: _Probabilities, labels: NDArray[np.int8]) -> tuple[int, int]:
    """Return twice the number of positive-over-negative wins (one for ties) and total pairs."""
    negative = np.sort(probabilities[labels == 0])
    positive = probabilities[labels == 1]
    left = np.searchsorted(negative, positive, side="left")
    right = np.searchsorted(negative, positive, side="right")
    return int((left + right).sum()), len(negative) * len(positive)


def _counts(labels: NDArray[np.int8], selected: Collection[int]) -> dict[str, int]:
    observed = labels[list(selected)]
    return {"count": len(selected), "hits": int((observed == 1).sum()), "pending": int((observed == -1).sum())}


def _metrics(
    validation: IndustryScores,
    probabilities: _Probabilities,
    days: dict[date, _Indices],
    selected: set[int],
) -> dict[str, object]:
    within_wins = within_pairs = all_wins = all_pairs = 0
    for rows in days.values():
        wins, pairs = _concordance(probabilities[rows], validation.labels[rows])
        all_wins += wins
        all_pairs += pairs
        for group in _groups(validation.industries, rows).values():
            wins, pairs = _concordance(probabilities[group], validation.labels[group])
            within_wins += wins
            within_pairs += pairs
    cross_pairs = all_pairs - within_pairs
    known = validation.labels >= 0
    return {
        "brier": float(np.square(probabilities[known] - validation.labels[known]).mean()) if known.any() else None,
        "within_industry_pairs": within_pairs,
        "within_industry_auc": within_wins / (2 * within_pairs) if within_pairs else None,
        "cross_industry_pairs": cross_pairs,
        "cross_industry_auc": (all_wins - within_wins) / (2 * cross_pairs) if cross_pairs else None,
        "seats": _counts(validation.labels, selected),
        "vacant": len(days) * BASELINE_SEATS - len(selected),
    }


def PublishedRankings(validation: IndustryScores) -> tuple[IndustryRanking, ...]:
    """Rank all scored names once, including pending labels, before evaluating any portfolios."""
    days = _groups(validation.dates, np.arange(len(validation.dates), dtype=np.intp))
    signals = validation.rank_raw if validation.rank_raw is not None else validation.probabilities
    return tuple(_rank(validation, signals, days[day]) for day in sorted(days))


def PublishedSeatDiagnostics(
    validation: IndustryScores, rankings: tuple[IndustryRanking, ...],
) -> dict[str, object]:
    """Compare probabilities with available labels on the original board-constrained seats."""
    daily = tuple((day.trade_date, day.selected) for day in rankings)
    selected = tuple(i for _, seats in daily for i in seats)
    settled_seats = tuple(i for i in selected if validation.labels[i] >= 0)
    known = validation.labels >= 0
    probabilities, labels = validation.probabilities[known], validation.labels[known]
    slots = len(daily) * BASELINE_SEATS
    return {
        "ranking": "rank_raw" if validation.rank_raw is not None else "probability",
        "days": len(daily),
        "rows": len(validation.dates),
        "settled": len(labels),
        "mean_probability": float(validation.probabilities.mean()),
        "settled_mean_probability": float(probabilities.mean()) if len(labels) else None,
        "actual_rate": float(labels.mean()) if len(labels) else None,
        "brier": float(np.square(probabilities - labels).mean()) if len(labels) else None,
        "fixed_seats": slots,
        "vacant": slots - len(selected),
        "seats": {
            **_counts(validation.labels, selected),
            "settled": len(settled_seats),
            "expected_hits": fsum(validation.probabilities[i] for i in settled_seats) if settled_seats else None,
        },
        "daily": [
            {"trade_date": day.isoformat(), **_counts(validation.labels, seats)} for day, seats in daily
        ],
    }


def IndustryDiagnostics(calibration: IndustryScores, validation: IndustryScores) -> dict[str, object]:
    """Compare original and adjusted probabilities. The caller checks the market-calendar embargo."""
    if calibration.rank_raw is not None or validation.rank_raw is not None:
        raise ValueError("d25_industry_offset_requires_probability_ranking")
    if max(calibration.dates) >= min(validation.dates):
        raise ValueError("d25_industry_partition_overlap")
    prior, offsets = _estimate(calibration)
    rows = np.arange(len(validation.codes), dtype=np.intp)
    days = _groups(validation.dates, rows)
    groups = _groups(validation.industries, rows)
    candidate = validation.probabilities.copy()
    for key, indices in groups.items():
        if key in offsets and offsets[key].intercept:
            probability = candidate[indices]
            # Apply a constant odds multiplier without taking log(0) or changing probabilities at 0 and 1.
            candidate[indices] = probability / (probability + (1.0 - probability) * exp(-offsets[key].intercept))

    # Freeze both rankings on *all* scored names before inspecting validation outcomes.
    before = {i for group in days.values() for i in _rank(validation, validation.probabilities, group).selected}
    after = {i for group in days.values() for i in _rank(validation, candidate, group).selected}
    industries: list[dict[str, object]] = []
    for key in sorted(set(calibration.industries) | groups.keys()):
        offset = offsets.get(key, _Offset(0, None, 0.0))
        indices = groups.get(key, rows[:0])
        known = indices[validation.labels[indices] >= 0]
        industries.append({
            "industry": key,
            "calibration_days": offset.days,
            "calibration_daily_bias": offset.bias,
            "log_odds_offset": offset.intercept,
            "rows": len(indices),
            "settled": len(known),
            "control_bias": (
                float((validation.probabilities[known] - validation.labels[known]).mean()) if len(known) else None
            ),
            "candidate_bias": float((candidate[known] - validation.labels[known]).mean()) if len(known) else None,
            "control_seats": sum(i in before for i in indices.tolist()),
            "candidate_seats": sum(i in after for i in indices.tolist()),
        })
    return {
        "prior_days": _PRIOR_DAYS,
        "global_prior": prior,
        "days": len(days),
        "rows": len(rows),
        "settled": int((validation.labels >= 0).sum()),
        "control": _metrics(validation, validation.probabilities, days, before),
        "candidate": _metrics(validation, candidate, days, after),
        "changes": {
            "entrants": _counts(validation.labels, after - before),
            "replaced": _counts(validation.labels, before - after),
            "changed_days": len({validation.dates[i] for i in after - before}),
        },
        "industries": industries,
    }


__all__ = [
    "IndustryDiagnostics",
    "IndustryRanking",
    "IndustryScores",
    "PublishedRankings",
    "PublishedSeatDiagnostics",
]
