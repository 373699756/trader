"""Explicit process-local sample experiments; production never imports this module."""

from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from decimal import Decimal
from functools import lru_cache
from hashlib import sha256
from math import lcm
from pathlib import Path
from threading import Lock, current_thread, main_thread
from types import MappingProxyType
from unittest.mock import patch

from scripts.training.resources.execution_selection import COMPUTATION_CANDIDATES, ComputationCandidate
from trader.recommendation.domain.market.feature_contracts import FeatureValue, QfqPriceAnchors
from trader.recommendation.domain.outcomes.prediction_target import PredictionTarget
from trader.recommendation.domain.outcomes.target_outcome import TargetOutcome
from trader.recommendation.domain.publication.models import Strategy
from trader.training.infra.sample_sequences import SampleSequenceLayout

_SCHEMA_CACHE_CAPACITY = 64


@dataclass(frozen=True)
class _IndexedPriceAnchors(QfqPriceAnchors):
    _prices: Mapping[int, float | None] = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        super().__post_init__()
        object.__setattr__(self, "_prices", MappingProxyType(dict(self.lagged_closes)))

    def lag(self, sessions: int) -> float | None:
        return self._prices.get(sessions)


@dataclass
class ComputationCandidateCounts:
    candidate: ComputationCandidate
    indexed_anchor_calls: int = 0
    schema_requests: int = 0
    schema_computations: int = 0
    d25_label_calls: int = 0
    candidate_source_hash: str | None = None


def _evaluate_d25_ratio(
    target: PredictionTarget, signal_close: Decimal | None, future_closes: tuple[Decimal | None, ...],
) -> TargetOutcome:
    """Compare a four-session mean with the target without rounding or intermediate fractions."""
    if target.strategy is not Strategy.D25:
        raise ValueError("d25_ratio_requires_d25_target")
    if signal_close is None or not signal_close.is_finite() or signal_close <= 0 or len(future_closes) != 4:
        return TargetOutcome.PENDING
    total, scale = 0, 1
    for close in future_closes:
        if close is None or not close.is_finite() or close <= 0:
            return TargetOutcome.PENDING
        units, denominator = close.as_integer_ratio()
        common = lcm(scale, denominator)
        total = total * (common // scale) + units * (common // denominator)
        scale = common
    # total/scale is the sum of the four closes. The positive basis preserves the inclusive comparison.
    signal, divisor = signal_close.as_integer_ratio()
    basis = 4 * signal * scale
    gain = total * divisor - basis
    return TargetOutcome.HIT if gain * 10_000 >= basis * target.threshold_bps else TargetOutcome.MISS


@contextmanager
def UseComputationCandidate(candidate: ComputationCandidate) -> Iterator[ComputationCandidateCounts]:
    """Install on the main thread; join owned workers before leaving this isolated scope."""
    from trader.training.infra import sample_builder, sample_index, sample_schema

    if candidate not in COMPUTATION_CANDIDATES:
        raise ValueError("training_computation_candidate_invalid")
    if current_thread() is not main_thread():
        raise ValueError("training_computation_candidate_requires_serial_worker")
    counts = ComputationCandidateCounts(candidate)
    counts_lock = Lock()
    if candidate == "d25_ratio":
        from trader.training.infra.d25 import labels

        def evaluate(
            target: PredictionTarget, signal_close: Decimal | None, future_closes: tuple[Decimal | None, ...],
        ) -> TargetOutcome:
            with counts_lock:
                counts.d25_label_calls += 1
            return _evaluate_d25_ratio(target, signal_close, future_closes)

        counts.candidate_source_hash = sha256(Path(__file__).read_bytes()).hexdigest()
        with patch.object(labels, "EvaluatePredictionTarget", evaluate):
            yield counts
        return

    calculate = sample_builder.CalculateProfileQfqAlpha
    schema_hash = sample_schema.SampleFeatureHash
    index_hash = sample_index.SampleFeatureHash

    def indexed(anchors: QfqPriceAnchors, momentum_horizons: tuple[int, ...]) -> tuple[FeatureValue, ...]:
        with counts_lock:
            counts.indexed_anchor_calls += 1
        return calculate(_IndexedPriceAnchors(anchors.current_close, anchors.lagged_closes), momentum_horizons)

    @lru_cache(maxsize=_SCHEMA_CACHE_CAPACITY)
    def cached_schema(
        names: tuple[str, ...], layout: SampleSequenceLayout | None, _layout_types: tuple[type, ...]
    ) -> bytes:
        with counts_lock:
            counts.schema_computations += 1
        return schema_hash(names, layout)

    def validated_schema(names: tuple[str, ...], layout: SampleSequenceLayout | None) -> bytes:
        with counts_lock:
            counts.schema_requests += 1
        # Dataclass equality treats 1, 1.0 and True alike; the codec preserves their JSON types.
        layout_types = () if layout is None else tuple(type(value) for value in (layout.auxiliary, layout.steps, layout.channels))
        return cached_schema(names, layout, layout_types)

    try:
        if candidate in {"indexed_anchors", "combined"}:
            sample_builder.CalculateProfileQfqAlpha = indexed
        if candidate in {"schema_cache", "combined"}:
            sample_schema.SampleFeatureHash = validated_schema
            sample_index.SampleFeatureHash = validated_schema
        yield counts
    finally:
        sample_builder.CalculateProfileQfqAlpha = calculate
        sample_schema.SampleFeatureHash = schema_hash
        sample_index.SampleFeatureHash = index_hash
        cached_schema.cache_clear()


def ProjectComputationCandidate(counts: ComputationCandidateCounts) -> dict[str, object]:
    """Project only after the isolated job and its workers have finished."""
    if counts.candidate == "d25_ratio":
        if counts.candidate_source_hash != sha256(Path(__file__).read_bytes()).hexdigest():
            raise ValueError("d25_ratio_candidate_changed")
        return {
            "name": counts.candidate, "d25_label_calls": counts.d25_label_calls,
            "candidate_source_hash": counts.candidate_source_hash,
            "production_enabled": False, "performance_evidence": False,
        }
    return {
        "name": counts.candidate, "indexed_anchor_calls": counts.indexed_anchor_calls,
        "schema_requests": counts.schema_requests, "schema_computations": counts.schema_computations,
        "schema_cache_capacity": _SCHEMA_CACHE_CAPACITY, "production_enabled": False, "performance_evidence": False,
    }
