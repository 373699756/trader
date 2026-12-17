"""One signal date at a time. Price transforms use the same owners as the trained heads."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import date
from math import fsum, isfinite
from statistics import fmean

from trader.recommendation.domain.market.feature_contracts import CalculateProfileQfqAlpha, QfqPriceAnchors
from trader.recommendation.domain.market.tomorrow_probability import BuildTomorrowFeatures
from trader.recommendation.domain.market.v1.features import (
    LEARNED_RANK_HISTORY_SESSIONS,
    CalculateLearnedRankFeatures,
    LearnedRankDailyPoint,
)
from trader.recommendation.domain.market.v5.features import SEQUENCE_STEPS, CalculatePriceVolumeSequence
from trader.recommendation.domain.publication.models import Strategy
from trader.training.domain.evaluation.study_factors import ComputeStudyFactors
from trader.training.domain.evaluation.study_inputs import StudyDay, StudyHeatPasses, StudySecurity
from trader.training.domain.evaluation.study_local import LocalStudyScores, LocalWeights
from trader.training.domain.evaluation.study_schedule import StudyCandidate
from trader.training.infra.d25.contracts import StandardD25Profile
from trader.training.infra.price_volume import ProjectSequencePoint
from trader.training.infra.sample_builder import ResidualizeSampleDay


@dataclass(frozen=True, slots=True)
class StudyFeatureRow:
    security: StudySecurity
    features: tuple[float, ...] | None
    local_score: float | None
    valuation_restored: bool = False
    short_listing: bool = False


@dataclass(frozen=True, slots=True)
class StudyPopulation:
    rows: tuple[StudyFeatureRow, ...]
    regime: int
    company_vetoes: tuple[str, ...]


def _sequence(row: StudySecurity, calendar: tuple[date, ...]) -> tuple[float, ...] | None:
    current = row.history[-1]
    if len(calendar) != 61 or current is None or calendar[-1] >= current.trade_date:
        return None
    observed = []
    for point in row.model_history()[-62:-1]:
        if point is None or (price := ProjectSequencePoint(point)) is None:
            return None
        observed.append(price)
    if tuple(item.trade_date for item in observed) != calendar:
        return None
    return CalculatePriceVolumeSequence(
        row.code, tuple(observed), expected_dates=calendar, source_identity="published_history",
    ).values


def _d25_input_available(row: StudySecurity) -> bool:
    current = row.history[-1]
    return bool(row.industry and current and current.qfq_close_price and current.qfq_amount)


def _d25_features(
    rows: tuple[StudySecurity, ...], candidate: StudyCandidate, check: Callable[[], None],
) -> dict[str, tuple[float, ...]]:
    if candidate.profile == "v1":
        result = {}
        for index, row in enumerate(rows):
            if index % 128 == 0:
                check()
            if len(row.history) < LEARNED_RANK_HISTORY_SESSIONS + 1:
                continue
            current = row.history[-1]
            assert current is not None
            points = tuple(
                LearnedRankDailyPoint(p.trade_date, p.qfq_close_price, p.qfq_amount)
                for p in row.model_history()[-LEARNED_RANK_HISTORY_SESSIONS - 1:-1]
                if p is not None and p.trade_date < current.trade_date and p.qfq_close_price and p.qfq_amount is not None
            )
            if (features := CalculateLearnedRankFeatures(points)) is not None:
                result[row.code] = features
        return result

    profile = StandardD25Profile(candidate.profile)
    raw = []
    horizons = (1, 3, 5, *profile.momentum_horizons)
    for index, row in enumerate(rows):
        if index % 128 == 0:
            check()
        current = row.history[-1]
        assert current is not None and row.industry
        history = row.model_history()
        if (len(history) < profile.history_sessions
                or any(point is None for point in history[-profile.history_sessions:])):
            continue
        amounts = tuple(point.qfq_amount for point in history[-21:-1] if point and point.qfq_amount is not None)
        if len(amounts) != 20 or fsum(amounts) <= 0:
            continue
        anchors = tuple((h, point.qfq_close_price) for h in horizons if (point := history[-h - 1]) is not None)
        values = profile.raw_feature_manifest.bind(CalculateProfileQfqAlpha(
            QfqPriceAnchors(current.qfq_close_price, anchors), profile.momentum_horizons,
        ))
        if not any(values.missing_mask):
            raw.append((row.code, row.board.value, row.industry, fmean(amounts), values.require_complete()))
    if not raw:
        return {}
    residuals = ResidualizeSampleDay(
        tuple(item[4][3:] for item in raw), tuple(item[1] for item in raw),
        tuple(item[2] for item in raw), tuple(item[3] for item in raw),
    )
    market = tuple(
        fmean(item[4][3 + profile.momentum_horizons.index(h)] for item in raw)
        for h in profile.market_state_momentum_horizons
    )
    return {
        item[0]: (*item[4][1:3], *(column[i] for column in residuals), *market)
        for i, item in enumerate(raw)
    }


def _required_sessions(candidate: StudyCandidate) -> int:
    if candidate.profile == "v5":
        return SEQUENCE_STEPS + 2  # Sequence base close, completed steps and signal day.
    if candidate.target.strategy is Strategy.TOMORROW:
        return 1
    if candidate.profile == "v1":
        return LEARNED_RANK_HISTORY_SESSIONS + 1
    return StandardD25Profile(candidate.profile).history_sessions


def BuildStudyPopulation(
    day: StudyDay, candidate: StudyCandidate, preceding: tuple[date, ...], check: Callable[[], None],
    *, local_weights: LocalWeights | None = None,
) -> StudyPopulation:
    check()
    population = day.population(candidate.target.strategy)
    passed = tuple(i for i, row in enumerate(population) if StudyHeatPasses(row, candidate.group))
    vetoes = tuple(population[i].code for i in passed if any(
        key in {"financial_fraud_history", "forced_delisting_risk"} and value > 0 for key, value in population[i].company
    ))
    excluded = frozenset(vetoes)
    positions = tuple(i for i in passed if population[i].code not in excluded)
    rows = tuple(population[i] for i in positions)
    regime = day.regime
    if not rows:
        return StudyPopulation((), regime, vetoes)
    d25 = candidate.target.strategy is Strategy.D25
    sequences: dict[str, tuple[float, ...]] = {}
    if candidate.profile == "v5":
        for index, row in enumerate(rows):
            if index % 128 == 0:
                check()
            if (sequence := _sequence(row, preceding)) is not None:
                sequences[row.code] = sequence
    # Match the D25 sampler: incomplete sequence rows cannot affect other rows' residuals.
    base = _d25_features(tuple(
        row for row in rows if _d25_input_available(row) and (candidate.profile != "v5" or row.code in sequences)
    ), candidate, check) if d25 else {}
    extras: list[list[float | None]] = [[] for _ in rows]
    for start in range(0, len(candidate.factors), 4):
        check()
        computed = ComputeStudyFactors(population, candidate.factors[start:start + 4], positions=positions)
        for dest, factor_values in zip(extras, computed, strict=True):
            dest.extend(factor_values)
    # Rank retained stocks using the same pre-heat industry context as the model.
    extra = {"with_industry": "industry_strength", "with_financial": "roe_pct"}.get(candidate.local_rule)
    supplement = None
    if extra is not None:
        if extra in candidate.factors:
            column = candidate.factors.index(extra)
            supplement = tuple(values[column] for values in extras)
        else:
            supplement = tuple(value for (value,) in ComputeStudyFactors(population, (extra,), positions=positions))
    local = dict(LocalStudyScores(rows, candidate, local_weights, supplement))
    sessions = _required_sessions(candidate)
    result = []
    for index, (row, additions) in enumerate(zip(rows, extras, strict=True)):
        if index % 128 == 0:
            check()
        point = row.history[-1]
        assert point is not None
        values = base.get(row.code) if d25 else BuildTomorrowFeatures(
            point.raw_open, point.raw_high, point.raw_low, point.raw_close_price, point.raw_volume, row.board,
        )
        sequence = sequences.get(row.code) if candidate.profile == "v5" else ()
        features = None
        if values is not None and sequence is not None and all(item is not None and isfinite(item) for item in additions):
            features = (*values, *(item for item in additions if item is not None), *sequence)
            if len(features) != candidate.width:
                raise ValueError("study_feature_width_invalid")
        restored = features is not None and bool(row.valuations) and row.valuations[-1][0] >= len(row.history) - sessions
        result.append(StudyFeatureRow(
            row,
            features,
            local.get(row.code),
            valuation_restored=restored,
            short_listing=row.listed_sessions is not None and row.listed_sessions < sessions,
        ))
    return StudyPopulation(tuple(result), regime, vetoes)
