"""Immutable contracts shared by profile-owned daily-close model heads."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from trader.recommendation.domain.market.feature_contracts import FeatureVectorManifest
from trader.recommendation.domain.publication.models import Strategy
from trader.recommendation.domain.scoring.profile_identity import ScoringProfileId
from trader.training.domain.profile_training import UsesD25EventRanker

TrainedTargetColumn = Literal["target_t1", "target_d25_aggregate"]
TrainedAlgorithm = Literal["lightgbm", "ridge", "tcn"]


@dataclass(frozen=True)
class TrainedHeadContract:
    strategy: Strategy
    model_id: str
    feature_manifest: FeatureVectorManifest
    feature_positions: tuple[int, ...]
    target_column: TrainedTargetColumn
    maturity_sessions: int
    runtime_anchor: Literal["15:00"]
    label_target: Literal[
        "pre_cost_excess_return",
        "pre_cost_excess_return_t1",
        "pre_cost_mean_excess_return_t2_t5",
    ]

    @property
    def directory_name(self) -> str:
        return self.strategy.value


@dataclass(frozen=True)
class TrainedProfileContract:
    profile_id: ScoringProfileId
    output_directory: str
    history_sessions: int
    raw_feature_manifest: FeatureVectorManifest
    momentum_horizons: tuple[int, ...]
    market_state_momentum_horizons: tuple[int, ...]
    heads: tuple[TrainedHeadContract, ...]
    algorithm: TrainedAlgorithm

    def __post_init__(self) -> None:
        if (
            self.profile_id not in {"v2", "v3", "v5"}
            or self.output_directory != self.profile_id
            or self.history_sessions < 61
            or self.history_sessions != max(self.momentum_horizons) + 1
            or len(set(self.momentum_horizons)) != len(self.momentum_horizons)
            or not set(self.market_state_momentum_horizons).issubset(self.momentum_horizons)
            or tuple(head.strategy for head in self.heads) not in {(Strategy.TOMORROW, Strategy.D25), (Strategy.D25,)}
            or (self.profile_id, self.algorithm) not in {("v2", "lightgbm"), ("v3", "ridge"), ("v5", "tcn")}
        ):
            raise ValueError("trained profile contract is invalid")

    @property
    def has_event_ranker(self) -> bool:
        return UsesD25EventRanker(self.profile_id, tuple(head.strategy for head in self.heads))

    @property
    def dependency_names(self) -> tuple[str, ...]:
        if self.algorithm == "lightgbm" or self.has_event_ranker:
            return ("numpy", "lightgbm")
        if self.algorithm == "tcn":
            return ("numpy", "torch")
        return ("numpy",)

    def head_for_strategy(self, strategy: Strategy) -> TrainedHeadContract:
        try:
            return next(head for head in self.heads if head.strategy is strategy)
        except StopIteration as exc:
            raise ValueError(f"{strategy.value} has no trained model head") from exc


__all__ = [
    "TrainedHeadContract",
    "TrainedAlgorithm",
    "TrainedProfileContract",
    "TrainedTargetColumn",
]
