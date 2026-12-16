"""Immutable current recommendation policies, scores, and selections."""

from __future__ import annotations

import math
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import date, datetime
from enum import Enum
from types import MappingProxyType
from typing import TYPE_CHECKING

from trader.recommendation.domain.evidence.review import DeepSeekReview, RiskFact
from trader.recommendation.domain.market.models import Board, FeatureSnapshot
from trader.recommendation.domain.publication.score_ledger import ScoreLedger

if TYPE_CHECKING:
    from trader.recommendation.domain.risk.downside import DownsideAssessment
    from trader.recommendation.domain.selection.scored_selection import ScoredCandidateStageCounts

_STRUCTURED_REASON = re.compile(r"^[a-z0-9_]{1,64}$")


class Strategy(str, Enum):
    TOMORROW = "tomorrow"
    D25 = "d25"
    LONG = "long"


@dataclass(frozen=True, slots=True)
class ScoredHeadGap:
    strategy: Strategy
    trade_date: date
    failed_at: datetime
    reason: str


class RecommendationAction(str, Enum):
    EXECUTABLE = "executable"
    OBSERVE = "observe"
    UNAVAILABLE = "unavailable"


class FusionMode(str, Enum):
    HYBRID = "hybrid"
    LOCAL_DEGRADED = "local_degraded"


@dataclass(frozen=True)
class FilterAudit:
    stock_code: str
    filter_code: str
    threshold: str
    actual: str | float | bool | None
    source: str
    observed_at: datetime

    @property
    def code(self) -> str:
        return self.filter_code


@dataclass(frozen=True)
class ScoreBreakdown:
    components: Mapping[str, float]
    base_score: float
    local_risk_penalty: float
    local_score: float
    deepseek_score: float | None
    confidence_coverage: float
    deepseek_risk_penalty: float
    final_score: float
    fusion_mode: FusionMode
    fusion_applied: bool

    def __post_init__(self) -> None:
        object.__setattr__(self, "components", MappingProxyType(dict(self.components)))


@dataclass(frozen=True)
class Recommendation:
    strategy: Strategy
    features: FeatureSnapshot
    score: ScoreBreakdown
    local_risk_facts: tuple[RiskFact, ...]
    deepseek_risk_facts: tuple[RiskFact, ...]
    review: DeepSeekReview | None
    action: RecommendationAction
    action_reason: str
    veto: bool
    rank: int = 0
    board_rank: int = 0
    target_price: float | None = None
    selection_skip_reason: str = ""
    competition_group_limit: int | None = None
    downside: DownsideAssessment | None = None


@dataclass(frozen=True)
class SelectionSkip:
    stock_code: str
    board: Board
    competition_group_id: str
    board_rank: int
    global_rank: int
    reason: str
    limit: int | None
    policy_version: str
    observed_at: datetime


class ScoredDisposition(str, Enum):
    PASS = "pass"
    OBSERVE_ONLY = "observe_only"
    REJECT = "reject"


@dataclass(frozen=True)
class ScoredStockEvaluation:
    features: FeatureSnapshot
    disposition: ScoredDisposition
    filter_reasons: tuple[FilterAudit, ...] = ()
    optional_flags: tuple[FilterAudit, ...] = ()
    candidate_missing_ratio: float | None = None
    candidate_components: Mapping[str, float] = field(default_factory=lambda: MappingProxyType({}))
    candidate_score: float | None = None
    candidate_input_position: int = 0
    candidate_audit_rank: int = 0
    candidate_audit_pruning_reason: str = ""
    local_components: Mapping[str, float] = field(default_factory=lambda: MappingProxyType({}))
    local_base_score: float | None = None
    local_risk_penalty: float | None = None
    local_score: float | None = None
    local_risk_facts: tuple[RiskFact, ...] = ()
    score_ledger: ScoreLedger | None = None
    board_rank: int = 0
    rank: int = 0
    selection_skip_reason: str = ""
    execution_gate_reason: str = ""
    ranking_score: float | None = None
    shadow_only: bool = False
    ranking_probability: float | None = field(default=None, kw_only=True)

    def __post_init__(self) -> None:
        if self.ranking_score is not None and (
            not math.isfinite(self.ranking_score) or not 0 <= self.ranking_score <= 100
        ):
            raise ValueError("ranking score must be finite and within [0, 100]")
        if self.ranking_probability is not None and (
            isinstance(self.ranking_probability, bool) or not 0.0 <= self.ranking_probability <= 1.0
            or self.ranking_score != self.ranking_probability * 100.0
        ):
            raise ValueError("probability ranking must match its percentage score")
        if self.execution_gate_reason and _STRUCTURED_REASON.fullmatch(self.execution_gate_reason) is None:
            raise ValueError("scored execution gate reason must be structured")
        object.__setattr__(self, "candidate_components", MappingProxyType(dict(self.candidate_components)))
        object.__setattr__(self, "local_components", MappingProxyType(dict(self.local_components)))

    @property
    def code(self) -> str:
        return self.features.quote.code


@dataclass(frozen=True)
class ScoredSelectionResult:
    evaluations: tuple[ScoredStockEvaluation, ...]
    scored_candidates: tuple[ScoredStockEvaluation, ...]
    observations: tuple[ScoredStockEvaluation, ...]
    population_versions: Mapping[Board, str]
    hard_filter_reason_counts: Mapping[str, int] = field(default_factory=lambda: MappingProxyType({}))
    population_rejected_count: int = 0
    population_filter_reason_counts: Mapping[str, int] = field(default_factory=lambda: MappingProxyType({}))
    stage_counts: ScoredCandidateStageCounts | None = None

    def __post_init__(self) -> None:
        if self.population_rejected_count < 0:
            raise ValueError("scored population rejected count cannot be negative")
        object.__setattr__(self, "population_versions", MappingProxyType(dict(self.population_versions)))
        for name in (
            "hard_filter_reason_counts",
            "population_filter_reason_counts",
        ):
            object.__setattr__(self, name, MappingProxyType(dict(getattr(self, name))))


@dataclass(frozen=True)
class BoardStrategyPolicy:
    policy_id: str
    version: str
    board: Board
    strategy: Strategy
    local_weights: Mapping[str, float]
    local_component_weights: Mapping[str, Mapping[str, float]]
    minimum_reliability: float = 0.85

    def __post_init__(self) -> None:
        object.__setattr__(self, "local_weights", _freeze_weight_vector("local", self.local_weights))
        object.__setattr__(
            self,
            "local_component_weights",
            _freeze_component_weights("local component", self.local_component_weights),
        )
        if not self.policy_id or not self.version:
            raise ValueError("board strategy policy identity must not be empty")
        if self.board is Board.UNSUPPORTED or self.strategy is Strategy.LONG:
            raise ValueError("board strategy policies only support scored strategies")
        if not math.isfinite(self.minimum_reliability) or not 0.0 <= self.minimum_reliability <= 1.0:
            raise ValueError("minimum reliability must be in [0, 1]")


def _freeze_component_weights(
    family_name: str,
    values: Mapping[str, Mapping[str, float]],
) -> Mapping[str, Mapping[str, float]]:
    if not values:
        raise ValueError(f"{family_name} weights must not be empty")
    return MappingProxyType(
        {
            component: _freeze_weight_vector(f"{family_name} {component}", weights)
            for component, weights in values.items()
        }
    )


def _freeze_weight_vector(name: str, values: Mapping[str, float]) -> Mapping[str, float]:
    weights = dict(values)
    if not weights or any(not math.isfinite(value) or value < 0.0 for value in weights.values()):
        raise ValueError(f"{name} weights must contain finite non-negative values")
    if abs(sum(weights.values()) - 1.0) > 1e-9:
        raise ValueError(f"{name} weights must sum to 1.0")
    return MappingProxyType(weights)


__all__ = [
    "BoardStrategyPolicy",
    "FilterAudit",
    "FusionMode",
    "Recommendation",
    "RecommendationAction",
    "ScoreBreakdown",
    "ScoredDisposition",
    "ScoredHeadGap",
    "ScoredSelectionResult",
    "ScoredStockEvaluation",
    "SelectionSkip",
    "Strategy",
]
