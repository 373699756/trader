"""One signal date at a time. Price transforms use the same owners as the trained heads."""

from __future__ import annotations

from array import array
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date
from math import fsum, isfinite
from statistics import fmean

from trader.download.domain.history_revision import HistoryTrainingPoint
from trader.recommendation.domain.market.feature_contracts import CalculateProfileQfqAlpha, QfqPriceAnchors
from trader.recommendation.domain.market.history_alignment import ValidTradingValues
from trader.recommendation.domain.market.tomorrow_probability import BuildTomorrowFeatures
from trader.recommendation.domain.market.v1.features import (
    LEARNED_RANK_HISTORY_SESSIONS,
    CalculateLearnedRankFeatures,
    LearnedRankDailyPoint,
    LearnedRankWindow,
)
from trader.recommendation.domain.market.v5.features import (
    SEQUENCE_CHANNELS,
    SEQUENCE_STEPS,
    CalculatePriceVolumeSequence,
    CalculatePriceVolumeStep,
    ModelPriceVolumeSequence,
    PriceVolumePoint,
)
from trader.recommendation.domain.publication.models import Strategy
from trader.training.domain.evaluation.research_identity import CanonicalResearchHash
from trader.training.domain.evaluation.study_factors import ComputeStudyFactors
from trader.training.domain.evaluation.study_inputs import StudyDay, StudyHeatPasses, StudySecurity
from trader.training.domain.evaluation.study_local import LocalStudyScores, LocalWeights
from trader.training.domain.evaluation.study_run import StudyHistoryWindowAudit
from trader.training.domain.evaluation.study_schedule import StudyCandidate
from trader.training.infra.d25.contracts import StandardD25Profile
from trader.training.infra.model_bundles.contracts import TrainedProfileContract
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


@dataclass(frozen=True, slots=True)
class _SequenceTail:
    points: tuple[HistoryTrainingPoint | None, ...]
    last: PriceVolumePoint
    sequence: ModelPriceVolumeSequence


class StudySequenceCache:
    """Share only verified windows from the immediately preceding signal day of one scan."""

    def __init__(self) -> None:
        self._dates: tuple[date, ...] = ()
        self._previous: dict[str, _SequenceTail] = {}
        self._current: dict[str, _SequenceTail] = {}

    def advance(self, preceding: tuple[date, ...]) -> None:
        consecutive = len(preceding) == SEQUENCE_STEPS + 1 and self._dates[1:] == preceding[:-1]
        self._previous = self._current if consecutive else {}
        self._current = {}
        self._dates = preceding

    def take(self, code: str, calendar: tuple[date, ...]) -> _SequenceTail | None:
        return self._previous.pop(code, None) if calendar == self._dates else None

    def remember(self, tail: _SequenceTail) -> None:
        if tail.sequence.dates == self._dates:
            self._current[tail.sequence.code] = tail


def _sequence(
    row: StudySecurity, calendar: tuple[date, ...], cache: StudySequenceCache | None = None,
) -> tuple[float, ...] | None:
    current = row.history[-1]
    if len(calendar) != SEQUENCE_STEPS + 1 or current is None or calendar[-1] >= current.trade_date:
        return None
    points = row.model_history()[-SEQUENCE_STEPS - 2:-1]
    if len(points) != len(calendar):
        return None
    prior = cache.take(row.code, calendar) if cache is not None else None
    if prior is not None and all(a is b for a, b in zip(prior.points[1:], points[:-1], strict=True)):
        point = points[-1]
        if point is None or (last := ProjectSequencePoint(point)) is None or last.trade_date != calendar[-1]:
            return None
        values = prior.sequence.values[len(SEQUENCE_CHANNELS):] + CalculatePriceVolumeStep(prior.last, last)
        sequence = ModelPriceVolumeSequence(row.code, calendar, values, prior.sequence.source_identity)
    else:
        observed = []
        for point in points:
            if point is None or (price := ProjectSequencePoint(point)) is None:
                return None
            observed.append(price)
        if tuple(item.trade_date for item in observed) != calendar:
            return None
        last = observed[-1]
        sequence = CalculatePriceVolumeSequence(
            row.code, tuple(observed), expected_dates=calendar, source_identity="published_history",
        )
    # Valuations are projected anew by model_history. Keep only immutable points owned by the rolling scan.
    if cache is not None and (not row.valuations or row.valuations[-1][0] < len(row.history) - len(points) - 1):
        cache.remember(_SequenceTail(points, last, sequence))
    return sequence.values


def _d25_input_available(row: StudySecurity) -> bool:
    current = row.history[-1]
    return bool(row.industry and current and current.qfq_close_price and current.qfq_amount)


@dataclass(frozen=True, slots=True)
class _RankTail:
    points: tuple[HistoryTrainingPoint | None, ...]
    window: LearnedRankWindow


class StudyRankCache:
    """Carry one complete V1 window per code between adjacent signal days of a fold."""

    def __init__(self) -> None:
        self._previous: dict[str, _RankTail] = {}
        self._current: dict[str, _RankTail] = {}

    def advance(self) -> None:
        self._previous, self._current = self._current, {}

    def take(self, row: StudySecurity) -> LearnedRankWindow | None:
        previous = self._previous.pop(row.code, None)
        # Match all 250 overlapping observations and the previous signal, dates included.
        if previous is None or previous.points != row.history[:-1]:
            return None
        return previous.window

    def remember(self, row: StudySecurity, window: LearnedRankWindow) -> None:
        self._current[row.code] = _RankTail(row.history[1:], window)


def _d25_features(
    rows: tuple[StudySecurity, ...], candidate: StudyCandidate, check: Callable[[], None],
    cache: StudyRankCache | None = None,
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
            reuse = cache if not row.valuations else None
            window = reuse.take(row) if reuse is not None else None
            history = row.history[-2:-1] if window is not None else row.model_history()[-LEARNED_RANK_HISTORY_SESSIONS - 1:-1]
            points = tuple(
                LearnedRankDailyPoint(p.trade_date, p.qfq_close_price, p.qfq_amount)
                for p in history
                if p is not None and p.trade_date < current.trade_date and p.qfq_close_price and p.qfq_amount is not None
            )
            if reuse is None or len(points) != len(history):
                features = CalculateLearnedRankFeatures(points)
            else:
                if window is None:
                    window = LearnedRankWindow()
                for rank_point in points:
                    window.append(rank_point)
                reuse.remember(row, window)
                features = window.features()
            if features is not None:
                result[row.code] = features
        return result

    profile = _study_profile(candidate)
    return _d25_cross_section(rows, profile, profile.history_sessions, check)


def _study_profile(candidate: StudyCandidate) -> TrainedProfileContract:
    return StandardD25Profile(
        candidate.profile, history_sessions=candidate.v2_history_sessions if candidate.profile == "v2" else None,
    )


def _d25_cross_section(
    rows: tuple[StudySecurity, ...], profile: TrainedProfileContract, prior: int, check: Callable[[], None],
) -> dict[str, tuple[float, ...]]:
    raw = []
    horizons = (1, 3, 5, *profile.momentum_horizons)
    for index, row in enumerate(rows):
        if index % 128 == 0:
            check()
        current = row.history[-1]
        assert current is not None and row.industry
        history = row.model_history()
        if (
            len(history) <= prior or row.listed_sessions is not None and row.listed_sessions <= prior
            or any(point is None for point in history[-prior - 1:])
        ):
            continue
        first = history[-prior - 1]
        if first is None or not ValidTradingValues(
            first.qfq_close_price, first.qfq_amount, first.qfq_open, first.qfq_high, first.qfq_low, first.raw_volume,
        ):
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


def CompareD25HistoryWindows(
    rows: tuple[StudyFeatureRow, ...], candidate: StudyCandidate, dates: tuple[date, ...], check: Callable[[], None],
) -> StudyHistoryWindowAudit | None:
    """Compare the admitted population to a one-day-shorter diagnostic before reading labels."""
    if (
        candidate.target.strategy is not Strategy.D25 or candidate.profile not in ("v2", "v3")
        or candidate.change != "control" or candidate.factors
    ):
        return None
    profile = _study_profile(candidate)
    prior = profile.history_sessions
    if len(dates) <= prior:
        return None
    expected = dates[-prior - 1:]
    original = _d25_cross_section(
        tuple(item.security for item in rows if _d25_input_available(item.security)), profile, prior - 1, check,
    )
    rebuilt: dict[str, tuple[float, ...]] = {}
    common: list[StudySecurity] = []
    removed: list[StudySecurity] = []
    short = 0
    for index, item in enumerate(rows):
        if index % 128 == 0:
            check()
        row = item.security
        if item.features is None:
            if row.code in original:
                removed.append(row)
                short += row.listed_sessions is not None and row.listed_sessions <= prior
            continue
        if row.code not in original:
            raise ValueError("study_history_window_population_changed")
        history = row.model_history()[-prior - 1:]
        if len(history) < len(expected) or any(
            point is None or point.trade_date != day or not ValidTradingValues(
                point.qfq_close_price, point.qfq_amount, point.qfq_open, point.qfq_high, point.qfq_low, point.raw_volume,
            )
            for point, day in zip(history[:-1], expected[:-1], strict=True)
        ):
            raise ValueError("study_history_window_population_changed")
        common.append(row)
        rebuilt[row.code] = item.features
    residual_end = 2 + len(profile.momentum_horizons)
    has_market = bool(profile.market_state_momentum_horizons)
    residual_changed = market_changed = 0
    max_residual = max_market = 0.0
    for index, row in enumerate(common):
        if index % 128 == 0:
            check()
        before, after = original[row.code], rebuilt[row.code]
        if before[:2] != after[:2] or len(before) != candidate.width or len(after) != candidate.width:
            raise ValueError("study_history_window_anchors_changed")
        # Compare at the study matrix precision. Count each stock once per group of columns.
        left, right = array("f", before), array("f", after)
        changes = tuple(abs(a - b) for a, b in zip(left, right, strict=True))
        if not all(map(isfinite, changes)):
            raise ValueError("study_history_window_nonfinite")
        residual = max(changes[2:residual_end])
        market = max(changes[residual_end:], default=0.0)
        residual_changed += residual > 0
        market_changed += market > 0
        max_residual = max(max_residual, residual)
        max_market = max(max_market, market)

    labels = tuple(row.hit(candidate.target) for row in removed)
    return StudyHistoryWindowAudit(
        trade_date=expected[-1], required_prior=prior, common_rows=len(common),
        removed_short_listing=short, removed_gaps=len(removed) - short,
        removed_hits=labels.count(True), removed_pending=labels.count(None),
        residual_changed=residual_changed, market_changed=market_changed if has_market else None,
        max_residual_delta=max_residual if common else None,
        max_market_delta=max_market if common and has_market else None,
        membership_hash=CanonicalResearchHash((candidate.profile, expected[-1], tuple(original), tuple(rebuilt))),
    )


def _required_sessions(candidate: StudyCandidate) -> int:
    if candidate.profile == "v5":
        return SEQUENCE_STEPS + 2  # Sequence base close, completed steps and signal day.
    if candidate.target.strategy is Strategy.TOMORROW:
        return 1
    if candidate.profile == "v1":
        return LEARNED_RANK_HISTORY_SESSIONS + 1
    return _study_profile(candidate).history_sessions + 1


def StudyFitLookback(candidate: StudyCandidate) -> int:
    """Count sessions before the signal, retaining the previous bar even for same-day features."""
    if candidate.factors or candidate.local_rule != "full":
        return candidate.lookback
    if candidate.target.strategy is Strategy.TOMORROW and candidate.profile == "v1":
        return 21  # Twenty completed returns for the local volatility rank.
    return max(1, _required_sessions(candidate) - 1)


def StudyAdmission(
    population: tuple[StudySecurity, ...], candidate: StudyCandidate,
) -> tuple[tuple[int, ...], tuple[str, ...]]:
    """Return eligible positions after heat and company vetoes, preserving the original order."""
    passed = tuple(i for i, row in enumerate(population) if StudyHeatPasses(row, candidate.group))
    vetoes = tuple(population[i].code for i in passed if any(
        key in {"financial_fraud_history", "forced_delisting_risk"} and value > 0 for key, value in population[i].company
    ))
    excluded = frozenset(vetoes)
    return tuple(i for i in passed if population[i].code not in excluded), vetoes


def BuildV5RankingRows(
    day: StudyDay,
    candidate: StudyCandidate,
    preceding: tuple[date, ...],
    admitted: StudyPopulation,
    check: Callable[[], None],
) -> tuple[StudyFeatureRow, ...]:
    """Build a separate D25 cross-section only when a full pre-filter ranking is possible."""
    if candidate.profile != "v5" or candidate.target.strategy is not Strategy.D25 or candidate.factors:
        raise ValueError("study_v5_ranking_candidate_invalid")
    # A missing sequence or raw input cannot be fixed by changing the residual population.
    if any(item.features is None for item in admitted.rows):
        return ()
    rows = day.population(Strategy.D25)
    known = {item.security.code: item.features for item in admitted.rows}
    width = SEQUENCE_STEPS * len(SEQUENCE_CHANNELS)
    sequences = []
    for index, row in enumerate(rows):
        if index % 128 == 0:
            check()
        if not _d25_input_available(row):
            return ()
        features = known.get(row.code)
        sequence = features[-width:] if features is not None else _sequence(row, preceding)
        if sequence is None:
            return ()
        sequences.append(sequence)
    # Reusing the admitted residuals would let heat and vetoes change this diagnostic.
    auxiliary = _d25_features(rows, candidate, check)
    if len(auxiliary) != len(rows):
        return ()
    return tuple(
        StudyFeatureRow(row, (*auxiliary[row.code], *sequence), None)
        for row, sequence in zip(rows, sequences, strict=True)
    )


def BuildStudyPopulation(
    day: StudyDay, candidate: StudyCandidate, preceding: tuple[date, ...], check: Callable[[], None],
    *, local_weights: LocalWeights | None = None, include_local: bool = True,
    sequence_cache: StudySequenceCache | None = None, rank_cache: StudyRankCache | None = None,
    before_filters: bool = False,
) -> StudyPopulation:
    check()
    if sequence_cache is not None:
        sequence_cache.advance(preceding)
    if rank_cache is not None:
        rank_cache.advance()
    population = day.population(candidate.target.strategy)
    positions: tuple[int, ...]
    vetoes: tuple[str, ...]
    if before_filters:
        # Tomorrow's six columns and per-stock V5 sequence are independent of admission.
        # V1 local ranks must be calculated separately on each population.
        if (
            candidate.profile not in ("v2", "v3", "v5")
            or candidate.target.strategy is not Strategy.TOMORROW
            or candidate.factors or candidate.local_rule != "full"
        ):
            raise ValueError("study_pre_filter_features_not_independent")
        positions, vetoes = tuple(range(len(population))), ()
    else:
        positions, vetoes = StudyAdmission(population, candidate)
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
            if (sequence := _sequence(row, preceding, sequence_cache)) is not None:
                sequences[row.code] = sequence
    # Match the D25 sampler: incomplete sequence rows cannot affect other rows' residuals.
    base = _d25_features(tuple(
        row for row in rows if _d25_input_available(row) and (candidate.profile != "v5" or row.code in sequences)
    ), candidate, check, rank_cache) if d25 else {}
    extras: list[list[float | None]] = [[] for _ in rows]
    for start in range(0, len(candidate.factors), 4):
        check()
        computed = ComputeStudyFactors(population, candidate.factors[start:start + 4], positions=positions)
        for dest, factor_values in zip(extras, computed, strict=True):
            dest.extend(factor_values)
    # Rank retained stocks using the same pre-heat industry context as the model.
    extra = {"with_industry": "industry_strength", "with_financial": "roe_pct"}.get(candidate.local_rule)
    supplement = None
    if include_local and extra is not None:
        if extra in candidate.factors:
            column = candidate.factors.index(extra)
            supplement = tuple(values[column] for values in extras)
        else:
            supplement = tuple(value for (value,) in ComputeStudyFactors(population, (extra,), positions=positions))
    local = dict(LocalStudyScores(rows, candidate, local_weights, supplement)) if include_local else {}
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
