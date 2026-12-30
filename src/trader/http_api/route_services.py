"""Injected read-only services used by Flask."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import date
from types import MappingProxyType
from typing import Protocol

from trader.recommendation.application.history_quotes import HistoryQuotes
from trader.recommendation.application.pipeline.freeze_publish.event_stream import UnifiedFreezeEventStream
from trader.recommendation.application.pipeline.freeze_publish.read_only_queries import FreezeView, UnifiedFreezeQueries
from trader.recommendation.application.research_boards import ResearchBoards
from trader.recommendation.domain.outcomes.prediction_target import PredictionTarget, PredictionTargets
from trader.recommendation.domain.publication.model_overview import ModelOverviewRow
from trader.recommendation.domain.publication.models import Strategy
from trader.recommendation.domain.scoring.profile_identity import SCORING_PROFILE_IDS

StatusProvider = Callable[[], dict[str, object]]


@dataclass(frozen=True)
class WebApiConfig:
    heartbeat_seconds: float = 15.0
    snapshot_retention_seconds: float = 0.0


@dataclass(frozen=True)
class UnifiedWebServices:
    queries: UnifiedFreezeQueries
    events: UnifiedFreezeEventStream
    status_provider: StatusProvider
    config: WebApiConfig = WebApiConfig()
    profile_id: str = "v2"
    model_overview: Callable[[], tuple[ModelOverviewRow, ...]] | None = None

    def __post_init__(self) -> None:
        if self.profile_id not in SCORING_PROFILE_IDS:
            raise ValueError("web scoring profile is invalid")


class BoardHistoryReader(Protocol):
    def dates(
        self, profile: str, strategy: Strategy, month: tuple[int, int] | None = None,
    ) -> tuple[date, ...]: ...

    def history(
        self, profile: str, strategy: Strategy, day: date, owner: HistoryQuotes | None,
    ) -> FreezeView | None: ...


@dataclass(frozen=True)
class ProfiledWebServices:
    """Read-only profile lanes exposed by one HTTP process."""

    profiles: Mapping[str, UnifiedWebServices]
    default_profile: str
    config: WebApiConfig = WebApiConfig()
    long_profile: str = "v2"
    history_quotes: HistoryQuotes | None = None
    prediction_targets: PredictionTargets | None = None
    boards: Callable[[Strategy], ResearchBoards] | None = None
    board_history: BoardHistoryReader | None = None

    def __post_init__(self) -> None:
        profiles = dict(self.profiles)
        if (
            not profiles
            or self.default_profile not in profiles
            or self.long_profile not in profiles
            or set(profiles) - set(SCORING_PROFILE_IDS)
        ):
            raise ValueError("profiled web services contain invalid profile identities")
        object.__setattr__(self, "profiles", MappingProxyType(profiles))

    def select(self, profile: str | None) -> tuple[str, UnifiedWebServices]:
        selected = profile or self.default_profile
        services = self.profiles.get(selected)
        if services is None:
            raise ValueError("scoring profile is not available in this process")
        return selected, services

    def select_long(self) -> tuple[str, UnifiedWebServices]:
        return self.long_profile, self.profiles[self.long_profile]

    def configured_target(self, profile: str, strategy: Strategy) -> PredictionTarget | None:
        if self.prediction_targets is None or strategy is Strategy.LONG:
            return None
        return self.prediction_targets.for_profile(SCORING_PROFILE_IDS[SCORING_PROFILE_IDS.index(profile)], strategy)


WebServices = UnifiedWebServices | ProfiledWebServices


__all__ = ["ProfiledWebServices", "StatusProvider", "UnifiedWebServices", "WebApiConfig", "WebServices"]
