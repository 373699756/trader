"""Published-model capability boundary used by live recommendation runs.

This module accepts a model-scoring port only.  Training, artifact fitting,
history downloading, and model publication remain outside the application
recommendation package.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from datetime import date, datetime

from trader.recommendation.application.ports.loaded_profile import (
    ModelScoreBatch,
    ModelScoringContext,
    ModelScoringPort,
    ScoringProfileRuntimeStatus,
)
from trader.recommendation.domain.market.models import FeatureSnapshot
from trader.recommendation.application.ports.runtime import TradingCalendarUnavailableError
from trader.recommendation.domain.publication.model_overview import BuildModelOverview, ModelOverviewRow
from trader.recommendation.domain.publication.models import Strategy
from trader.training.domain.model_publication import HeadTrainingStatus


def ReadModelOverview(
    heads: Callable[[], tuple[HeadTrainingStatus, ...]], local_cutoff: Callable[[], date | None],
    open_dates: Callable[[], tuple[date, ...]], now: Callable[[], datetime],
) -> tuple[ModelOverviewRow, ...]:
    try:
        dates = open_dates()
    except TradingCalendarUnavailableError:
        dates = ()
    return BuildModelOverview(heads(), local_cutoff(), dates, now().date())


@dataclass(frozen=True)
class PublishedModelScoringService:
    """Delegate live scoring to already-loaded, immutable model capabilities."""

    capability: ModelScoringPort
    maintenance: Callable[[], tuple[HeadTrainingStatus, ...]] | None = None

    def uses_model(self, strategy: Strategy) -> bool:
        """Report whether a published head is available for ``strategy``."""

        return self.capability.uses_model(strategy)

    def history_required_sessions(self, strategy: Strategy) -> int:
        """Return the history window required by the published head."""

        return self.capability.history_required_sessions(strategy)

    def is_input_eligible(self, strategy: Strategy, feature: FeatureSnapshot) -> bool:
        """Apply the published head's input contract without fitting a model."""

        return self.capability.is_input_eligible(strategy, feature)

    def score(
        self,
        strategy: Strategy,
        features: Sequence[FeatureSnapshot],
        *,
        context: ModelScoringContext | None = None,
    ) -> ModelScoreBatch | None:
        return self.capability.score(strategy, features, context=context)

    def status(self) -> ScoringProfileRuntimeStatus | None:
        status = self.capability.status()
        return replace(status, maintenance=self.maintenance()) if status is not None and self.maintenance else status


__all__ = ["PublishedModelScoringService", "ReadModelOverview"]
