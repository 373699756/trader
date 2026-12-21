from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime

from trader.infra.workers import BoundedExecutor
from trader.recommendation.application.pipeline.freeze_publish.freeze_events import (
    FreezeCommitted,
    FreezeObservation,
)
from trader.recommendation.application.pipeline.freeze_publish.freeze_observers import (
    FreezeObserverRuntimePort,
)
from trader.recommendation.application.pipeline.freeze_publish.publication_io import (
    PublicationIoTracker,
)
from trader.recommendation.application.pipeline.freeze_publish.snapshot_publisher import UnifiedFreezeIndex
from trader.recommendation.application.ports.clock import ClockPort, TradingCalendarPort
from trader.recommendation.application.ports.long import LongRefreshPort
from trader.recommendation.application.ports.runtime import (
    DataRefreshPort,
    DeepSeekUpgradePort,
    FreezeBuilderPort,
    FreezePort,
    ResearchRuntimeFactoryPort,
    SettlementPort,
)
from trader.recommendation.application.runtime.cadence import (
    CadencePlanner,
)
from trader.recommendation.application.runtime.latency import LatencyWaterfall
from trader.recommendation.application.runtime.run_scope import RecommendationRunScope
from trader.recommendation.application.runtime.recommendation_round import RecommendationRounds
from trader.recommendation.domain.publication.models import Strategy


@dataclass(frozen=True)
class RuntimeDependencies:
    control_pool: BoundedExecutor
    clock: ClockPort
    calendar: TradingCalendarPort
    cadence: CadencePlanner
    market_refresh: DataRefreshPort
    freezes: FreezeBuilderPort
    reviews: DeepSeekUpgradePort
    index: UnifiedFreezeIndex
    observer: FreezeObserverRuntimePort[FreezeObservation]
    sealing: FreezePort
    settlement: SettlementPort
    research_factory: ResearchRuntimeFactoryPort
    publish_freeze: Callable[[FreezeCommitted], object]
    latency: LatencyWaterfall = field(default_factory=LatencyWaterfall)
    publication_io: PublicationIoTracker | None = None
    monotonic: Callable[[], float] = time.monotonic
    run_scope: RecommendationRunScope | None = None
    long_quotes: LongRefreshPort | None = None
    rounds: RecommendationRounds = field(default_factory=RecommendationRounds)
    round_profile: str = "default"
    prepare_publication: Callable[[], None] | None = None
    tomorrow_model_ready: bool = True
    d25_model_ready: bool = True
    tomorrow_settlement: Callable[[datetime], object] | None = None
    d25_settlement: Callable[[datetime], object] | None = None
    settlement_publication: Callable[[], str | None] | None = None
    settlement_scan_at_start: Callable[[Strategy], bool] | None = None
    formal_freeze_strategies: frozenset[Strategy] = frozenset({Strategy.TOMORROW, Strategy.D25})
    record_round_latency: Callable[[str, float], None] | None = None

    @property
    def scored_strategies(self) -> tuple[Strategy, ...]:
        return tuple(
            strategy
            for strategy, ready in (
                (Strategy.TOMORROW, self.tomorrow_model_ready),
                (Strategy.D25, self.d25_model_ready),
            )
            if ready
        )
