"""Compute V1 probability over the fixed D25 population."""

from __future__ import annotations

import math
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import replace
from typing import cast

from trader.recommendation.application.ports.loaded_profile import (
    LoadedScoringProfile,
    ModelComputationStageStatus,
    ModelComputationStatus,
    ModelDiagnostics,
    ModelInput,
    ModelScoreBatch,
    ModelScoringContext,
    ModelScoringDeadlineError,
    ScoringHeadRuntimeStatus,
)
from trader.recommendation.application.runtime.schedule import ShanghaiNow
from trader.recommendation.domain.market.models import FeatureSnapshot
from trader.recommendation.domain.market.v1.features import LEARNED_RANK_FEATURE_IDS, LEARNED_RANK_HISTORY_SESSIONS
from trader.recommendation.domain.outcomes.prediction_target import PredictionTarget
from trader.recommendation.domain.publication.models import Strategy
from trader.recommendation.domain.scoring.profile_identity import D25ScoreScale


class V1ScoringService:
    """Provide model admission diagnostics while D25 seats use local scores."""

    history_required_sessions = LEARNED_RANK_HISTORY_SESSIONS

    def __init__(
        self,
        profile: LoadedScoringProfile,
        strategy: Strategy,
        *,
        content_hash: Callable[[object], str],
        monotonic: Callable[[], float] = time.monotonic,
        prediction_target: PredictionTarget | None = None,
    ) -> None:
        if profile.profile_id != "v1" or strategy not in profile.heads:
            raise ValueError("V1 requires its own complete profile head")
        self._head = profile.heads[strategy]
        self._predictor = self._head.predictor
        if (
            not self._predictor.model_id or len(self._predictor.model_hash) != 64
            or self._predictor.feature_ids != LEARNED_RANK_FEATURE_IDS
        ):
            raise ValueError("D25 V1 model identity or input features are invalid")
        self._prediction_target = prediction_target
        self._score_scale = D25ScoreScale(profile.profile_id)
        self._monotonic = monotonic
        self._request_count = 0
        self._predictor_batch_count = 0
        self._prediction_inflight_count = 0
        self._candidate_count = 0
        self._lock = threading.RLock()
        self._status_lock = threading.Lock()
        self._prediction_ms = 0.0
        self._cumulative_prediction_ms = 0.0
        self._contract_hash = content_hash(
            (
                "completed_daily_251",
                self._predictor.model_hash,
                self._predictor.feature_ids,
                self._score_scale,
            )
        )
        self._status_snapshot = self._status_locked()

    @property
    def model_version(self) -> str:
        return f"{self._predictor.model_id}:{self._predictor.model_hash}"

    def is_input_eligible(self, feature: FeatureSnapshot) -> bool:
        if feature.model_history_quality is not None and feature.model_history_quality.failure:
            return False
        market_day = (
            feature.preview_context.market_trade_date
            if feature.preview_context is not None
            else ShanghaiNow(feature.observed_at).date()
        )
        if feature.model_industry is None or feature.model_industry.effective_date > market_day:
            return False
        return (
            feature.history_days >= self.history_required_sessions
            and all(
                isinstance(value := feature.values.get(name), (float, int))
                and not isinstance(value, bool)
                and math.isfinite(value)
                for name in self._predictor.feature_ids
            )
        )

    def score(
        self, features: Sequence[FeatureSnapshot], *, context: ModelScoringContext | None = None
    ) -> ModelScoreBatch:
        deadline = (
            self._monotonic() + context.time_budget_seconds
            if context is not None and context.time_budget_seconds is not None
            else None
        )
        with self._lock:
            try:
                return self._score_locked(features, context=context, deadline=deadline)
            finally:
                # Publish attempts and failures together after calculation settles
                # its counters; readers keep the last complete head.
                snapshot = self._status_locked()
                with self._status_lock:
                    self._status_snapshot = snapshot

    def _score_locked(
        self,
        features: Sequence[FeatureSnapshot],
        *,
        context: ModelScoringContext | None,
        deadline: float | None,
    ) -> ModelScoreBatch:
        self._request_count += 1
        self._candidate_count = len(features)
        if deadline is not None and self._monotonic() >= deadline:
            raise ModelScoringDeadlineError("v1_deadline_exceeded")
        source = (
            context.population_features if context is not None and context.population_features is not None else features
        )
        population = tuple(
            sorted((item for item in source if self.is_input_eligible(item)), key=lambda item: item.quote.code)
        )
        population_codes = tuple(item.quote.code for item in population)
        requested_codes = tuple(item.quote.code for item in features)
        if len(set(population_codes)) != len(population_codes) or len(set(requested_codes)) != len(requested_codes):
            raise ValueError("V1 population must contain unique codes")
        if not set(requested_codes) <= {item.quote.code for item in source}:
            raise ValueError("V1 requests must belong to the fixed population")
        inputs = tuple(
            ModelInput(
                item.quote.code, tuple(float(cast(float, item.values[name])) for name in self._predictor.feature_ids)
            )
            for item in population
        )
        if deadline is not None and self._monotonic() >= deadline:
            raise ModelScoringDeadlineError("v1_deadline_exceeded")
        if inputs:
            self._predictor_batch_count += 1
        started = self._monotonic()
        if inputs:
            with self._status_lock:
                self._prediction_inflight_count += 1
        try:
            predictions = self._predictor.predict(inputs) if inputs else ()
        finally:
            if inputs:
                with self._status_lock:
                    self._prediction_inflight_count -= 1
            self._prediction_ms = max(0.0, (self._monotonic() - started) * 1000.0) if inputs else 0.0
            self._cumulative_prediction_ms += self._prediction_ms
        if deadline is not None and self._monotonic() >= deadline:
            raise ModelScoringDeadlineError("v1_deadline_exceeded")
        if tuple(item.code for item in predictions) != population_codes:
            raise ValueError("V1 predictor returned an incomplete population")
        requested = frozenset(requested_codes)
        selected = tuple(item for item in predictions if item.code in requested and item.has_valid_probability)
        diagnostics = {
            item.code: ModelDiagnostics(
                cast(float, item.target_probability),
                downside_probability=cast(float, item.downside_probability),
                neutral_probability=cast(float, item.neutral_probability),
            )
            for item in selected
        }
        batch = ModelScoreBatch(
            self.model_version,
            diagnostics,
            selected,
            tuple(sorted(requested - diagnostics.keys())),
            score_scale=self._score_scale,
            score_model_id=self._predictor.model_id,
            score_contract_hash=self._contract_hash,
            production_authority=self._head.evidence.production_authority,
            prediction_target=self._prediction_target,
        )
        if deadline is not None and self._monotonic() >= deadline:
            raise ModelScoringDeadlineError("v1_deadline_exceeded")
        return batch

    def status(self) -> ScoringHeadRuntimeStatus:
        with self._status_lock:
            return replace(self._status_snapshot, prediction_inflight_count=self._prediction_inflight_count)

    def _status_locked(self) -> ScoringHeadRuntimeStatus:
        evidence = self._head.evidence
        return ScoringHeadRuntimeStatus(
            is_enabled=True,
            profile_id="v1",
            model_id=self._predictor.model_id,
            model_hash=self._predictor.model_hash,
            scoring_version=self.model_version,
            activation_basis=evidence.activation_basis,
            historical_status=evidence.historical_status,
            historical_failure_reasons=evidence.historical_failure_reasons,
            monitoring_mode=evidence.monitoring_mode,
            automatic_model_update=False,
            loss_probability_status="not_modeled",
            training_anchor=evidence.training_anchor,
            runtime_anchor=evidence.runtime_anchor,
            point_in_time_parity=evidence.point_in_time_parity,
            score_scale=self._score_scale,
            production_authority=evidence.production_authority,
            prediction_target=self._prediction_target,
            training_label_cutoff=evidence.training_label_cutoff,
            computation=ModelComputationStatus(
                candidate_count=self._candidate_count,
                request_count=self._request_count,
                predictor_batch_count=self._predictor_batch_count,
                stage_durations=(
                    ModelComputationStageStatus(
                        "prediction",
                        self._predictor_batch_count,
                        self._prediction_ms,
                        self._cumulative_prediction_ms,
                    ),
                )
                if self._predictor_batch_count
                else (),
            ),
        )


__all__ = ["V1ScoringService"]
