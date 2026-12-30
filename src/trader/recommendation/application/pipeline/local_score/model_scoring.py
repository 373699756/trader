"""Cross-sectional model diagnostics for one configured strategy head."""

from __future__ import annotations

import hashlib
import math
import threading
import time
from collections import OrderedDict
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import date
from typing import TypeVar, cast

from trader.recommendation.application.pipeline.static_standardize.static_feature_builder import (
    AffectedFeatureStages,
    BuildFeatureComputationPlan,
    FeatureComputationPlan,
    FeatureFactRevision,
    FeatureFactValue,
)
from trader.recommendation.application.ports.loaded_profile import (
    LoadedScoringProfile,
    ModelComputationStageStatus,
    ModelComputationStatus,
    ModelDiagnostics,
    ModelInput,
    ModelPrediction,
    ModelScoreBatch,
    ModelScoringContext,
    ModelScoringDeadlineError,
    ScoringHeadRuntimeStatus,
)
from trader.recommendation.application.runtime.schedule import ShanghaiNow
from trader.recommendation.domain.candidate.filters import BoardForSnapshot
from trader.recommendation.domain.market.factors import AverageRankPercentiles, RoundScore
from trader.recommendation.domain.market.feature_contracts import (
    FEATURE_SPEC_CATALOG,
    TOMORROW_MODEL_FEATURE_MANIFEST,
    V2_FEATURE_SPEC_CATALOG,
    V2_TOMORROW_MODEL_FEATURE_MANIFEST,
)
from trader.recommendation.domain.market.models import Board, FeatureSnapshot, ModelIndustryReference
from trader.recommendation.domain.outcomes.prediction_target import PredictionTarget
from trader.recommendation.domain.publication.models import Strategy
from trader.recommendation.domain.scoring.profile_identity import (
    LEARNED_RANK_SCORE_SCALE,
    D25ScoreScale,
    ScoringProfileId,
)
from trader.recommendation.domain.scoring.residualization import ExposureContract, ResidualizeExposure

_AMOUNT_FIELD = "qfq_average_amount_20d"
_DEFAULT_RETURN_HORIZONS = (1, 3, 5)
_DEFAULT_MOMENTUM_HORIZONS = (20, 40, 60)
_PREDICTION_BATCH_SIZE = 256
_TStage = TypeVar("_TStage")


@dataclass(frozen=True)
class CrossSectionalScoringPlan:
    """Input requirements and execution choices for a cross-sectional head."""

    profile_id: ScoringProfileId
    supports_extended_momentum: bool = False
    sequence_eligible: Callable[[FeatureSnapshot], bool] | None = None
    parallel_industries: bool = False


@dataclass(frozen=True)
class _RuntimeFeatureContract:
    computation_plan: FeatureComputationPlan
    return_horizons: tuple[int, ...]
    momentum_horizons: tuple[int, ...]
    market_state_horizons: tuple[int, ...]


@dataclass(frozen=True, slots=True)
class _SharedFeatureMatrices:
    daily_returns: tuple[tuple[float | None, ...], ...]
    momenta: tuple[tuple[float | None, ...], ...]
    residuals: tuple[tuple[float, ...], ...]
    market_state: tuple[float | None, ...]


@dataclass(frozen=True, slots=True)
class _RawRow:
    code: str
    board: str
    returns: tuple[float | None, ...]
    momentum: tuple[float | None, ...]
    average_amount_20d: float
    industry: str


@dataclass(frozen=True, slots=True)
class _ModelRowContract:
    return_horizons: tuple[int, ...]
    momentum_horizons: tuple[int, ...]
    exposure_contract: ExposureContract
    industry_ids: frozenset[str]
    history_required_sessions: int


@dataclass(frozen=True, slots=True)
class _ModelRowIdentity:
    code: str
    board: Board
    observed_day: date
    history_days: int
    displayed_industry: str
    model_industry: ModelIndustryReference | None
    history_failure: str | None
    values: tuple[float | None, ...]


@dataclass(frozen=True, slots=True)
class _PreparedModelRows:
    rows: tuple[_RawRow, ...]
    missing_codes: tuple[str, ...]


@dataclass(frozen=True)
class _ModelFeatureVectorContext:
    daily_returns: tuple[float | None, ...]
    momenta: tuple[float | None, ...]
    residuals: tuple[tuple[float, ...], ...]
    market_state: tuple[float | None, ...]
    return_horizons: tuple[int, ...]
    momentum_horizons: tuple[int, ...]
    market_state_horizons: tuple[int, ...]
    feature_ids: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class _ModelComputationState:
    fact_revisions: tuple[FeatureFactRevision, ...]
    daily_returns: tuple[tuple[float | None, ...], ...]
    momenta: tuple[tuple[float | None, ...], ...]
    residuals: tuple[tuple[float, ...], ...]
    market_state: tuple[float | None, ...]
    inputs: tuple[ModelInput, ...]
    predictions: tuple[ModelPrediction, ...]
    missing_codes: tuple[str, ...]
    batch: ModelScoreBatch


class SharedModelFeatureCache:
    """Retain only the current exact identity for cross-head feature calculations."""

    def __init__(self, capacity: int = 1) -> None:
        if capacity < 1:
            raise ValueError("shared model feature cache capacity must be positive")
        self._capacity = capacity
        self._lock = threading.RLock()
        self._values: OrderedDict[
            tuple[tuple[FeatureFactRevision, ...], ExposureContract],
            _SharedFeatureMatrices,
        ] = OrderedDict()
        self._rows: OrderedDict[tuple[_ModelRowContract, tuple[_ModelRowIdentity, ...]], _PreparedModelRows] = (
            OrderedDict()
        )

    def prepare_rows(self, features: tuple[FeatureSnapshot, ...], contract: _ModelRowContract) -> _PreparedModelRows:
        ordered = tuple(sorted(features, key=lambda feature: feature.quote.code))
        key = (contract, tuple(_row_identity(feature, contract) for feature in ordered))
        with self._lock:
            cached = self._rows.get(key)
            if cached is not None:
                self._rows.move_to_end(key)
                return cached
            rows, missing = _eligible_rows(ordered, contract)
            prepared = _PreparedModelRows(tuple(rows), missing)
            self._rows[key] = prepared
            while len(self._rows) > self._capacity:
                self._rows.popitem(last=False)
            return prepared

    def read(
        self,
        revisions: tuple[FeatureFactRevision, ...],
        exposure_contract: ExposureContract,
    ) -> _SharedFeatureMatrices | None:
        key = (revisions, exposure_contract)
        with self._lock:
            value = self._values.get(key)
            if value is not None:
                self._values.move_to_end(key)
            return value

    def publish(
        self,
        revisions: tuple[FeatureFactRevision, ...],
        exposure_contract: ExposureContract,
        value: _SharedFeatureMatrices,
    ) -> None:
        key = (revisions, exposure_contract)
        with self._lock:
            self._values[key] = value
            self._values.move_to_end(key)
            while len(self._values) > self._capacity:
                self._values.popitem(last=False)


class _ScoringDeadline:
    def __init__(
        self,
        context: ModelScoringContext,
        monotonic: Callable[[], float],
    ) -> None:
        self._context = context
        self._monotonic = monotonic
        self._started_at = monotonic()

    @property
    def elapsed_seconds(self) -> float:
        return max(0.0, self._monotonic() - self._started_at)

    @property
    def freeze_age_ms(self) -> float:
        return (self._context.input_age_seconds + self.elapsed_seconds) * 1000.0

    def require_time(self, reason: str) -> None:
        budget = self._context.time_budget_seconds
        if budget is not None and self.elapsed_seconds >= max(0.0, budget):
            raise ModelScoringDeadlineError(reason)


class ProductionModelScoringService:
    def __init__(
        self,
        profile: LoadedScoringProfile,
        strategy: Strategy,
        *,
        plan: CrossSectionalScoringPlan,
        monotonic: Callable[[], float] = time.perf_counter,
        shared_features: SharedModelFeatureCache | None = None,
        prediction_target: PredictionTarget | None = None,
    ) -> None:
        head = profile.heads.get(strategy)
        if head is None:
            raise ValueError(f"{strategy.value} production scoring requires its own head")
        predictor = head.predictor
        if profile.profile_id != predictor.profile_id or profile.profile_id != plan.profile_id:
            raise ValueError("scoring profile identity does not match its head")
        self._evidence = head.evidence
        if not predictor.model_id or len(predictor.model_hash) != 64:
            raise ValueError(f"{strategy.value} production model identity is invalid")
        try:
            self._runtime_features = _runtime_feature_contract(profile, plan)
            self._feature_ids = tuple(predictor.feature_ids)
            if (
                not self._feature_ids
                or len(set(self._feature_ids)) != len(self._feature_ids)
                or any(
                    feature_id not in self._runtime_features.computation_plan.output_names
                    for feature_id in self._feature_ids
                )
            ):
                raise ValueError("predictor feature identity is invalid")
        except (TypeError, ValueError) as exc:
            raise ValueError(f"{strategy.value} production model identity is invalid") from exc
        self._strategy = strategy
        self._plan = plan
        self._prediction_target = prediction_target
        self._score_scale = D25ScoreScale(plan.profile_id)
        self._predictor = predictor
        self._required_momentum_horizons = frozenset(
            _feature_horizon(feature_id, prefix)
            for feature_id in self._feature_ids
            for prefix in ("qfq_residual_momentum_", "market_qfq_momentum_")
            if feature_id.startswith(prefix)
        )
        self._history_required_sessions = max(
            61,
            max(self._required_momentum_horizons, default=60) + 1,
        )
        self._industry_ids = frozenset(predictor.industry_ids)
        self._exposure_contract = predictor.exposure_contract
        self._row_contract = _ModelRowContract(
            self._runtime_features.return_horizons,
            self._runtime_features.momentum_horizons,
            self._exposure_contract,
            self._industry_ids,
            self._history_required_sessions,
        )
        self._industry_models = self._exposure_contract.requires_industry and plan.profile_id != "v3"
        if self._industry_models and not self._industry_ids:
            raise ValueError(f"{strategy.value} production model industry coverage is missing")
        self._monotonic = monotonic
        self._shared_features = shared_features or SharedModelFeatureCache()
        self._lock = threading.RLock()
        self._status_lock = threading.Lock()
        self._state: _ModelComputationState | None = None
        self._request_count = 0
        self._cache_hit_count = 0
        self._predictor_batch_count = 0
        self._stage_metrics: dict[str, tuple[int, float, float]] = {}
        self._computation_status = ModelComputationStatus()
        self._prediction_inflight_count = 0

    @property
    def model_version(self) -> str:
        return f"{self._predictor.model_id}:{self._predictor.model_hash}"

    @property
    def history_required_sessions(self) -> int:
        return self._history_required_sessions

    def is_input_eligible(self, feature: FeatureSnapshot) -> bool:
        if feature.model_history_quality is not None and feature.model_history_quality.failure:
            return False
        sequence_eligible = self._plan.sequence_eligible
        if sequence_eligible is not None and not sequence_eligible(feature):
            return False
        row = _raw_row(feature, self._row_contract)
        return (
            row is not None
            and (not self._exposure_contract.requires_industry or bool(row.industry))
            and (not self._industry_models or row.industry in self._industry_ids)
        )

    def status(self) -> ScoringHeadRuntimeStatus:
        evidence = self._evidence
        with self._status_lock:
            computation = self._computation_status
            prediction_inflight_count = self._prediction_inflight_count
        return ScoringHeadRuntimeStatus(
            is_enabled=True,
            profile_id=self._predictor.profile_id,
            model_id=self._predictor.model_id,
            model_hash=self._predictor.model_hash,
            scoring_version=self.model_version,
            activation_basis=evidence.activation_basis,
            historical_status=evidence.historical_status,
            historical_failure_reasons=evidence.historical_failure_reasons,
            monitoring_mode=evidence.monitoring_mode,
            automatic_model_update=evidence.automatic_model_update,
            loss_probability_status=evidence.loss_probability_status,
            computation=computation,
            prediction_inflight_count=prediction_inflight_count,
            training_anchor=evidence.training_anchor,
            runtime_anchor=evidence.runtime_anchor,
            point_in_time_parity=evidence.point_in_time_parity,
            score_scale=self._score_scale,
            production_authority=evidence.production_authority,
            prediction_target=self._prediction_target,
        )

    def computation_status(self) -> ModelComputationStatus:
        with self._status_lock:
            return self._computation_status

    def score(
        self,
        features: Sequence[FeatureSnapshot],
        *,
        context: ModelScoringContext | None = None,
    ) -> ModelScoreBatch:
        scoring_context = context or ModelScoringContext()
        deadline = _ScoringDeadline(scoring_context, self._monotonic)
        with self._lock:
            self._request_count += 1
            try:
                return self._score_locked(tuple(features), scoring_context, deadline)
            except ModelScoringDeadlineError as exc:
                self._publish_computation_status(
                    candidate_count=len(features),
                    computed_groups=(),
                    deadline=deadline,
                    abandon_reason=str(exc),
                )
                raise

    def _score_locked(
        self,
        features: tuple[FeatureSnapshot, ...],
        context: ModelScoringContext,
        deadline: _ScoringDeadline,
    ) -> ModelScoreBatch:
        deadline.require_time("before_feature_computation")
        requested_codes = {feature.quote.code for feature in features}
        if len(requested_codes) != len(features):
            raise ValueError("model scoring candidates must be unique")
        reference_features = context.population_features if context.population_features is not None else features
        population = {feature.quote.code: feature for feature in reference_features}
        if len(population) != len(reference_features):
            raise ValueError("model reference population must contain unique codes")
        population.update((feature.quote.code, feature) for feature in features)
        rows_started = self._monotonic()
        prepared_rows = self._shared_features.prepare_rows(
            self._feature_population(tuple(population.values())),
            self._row_contract,
        )
        rows, missing_population_codes = prepared_rows.rows, prepared_rows.missing_codes
        self._record_stage("model_rows", rows_started)
        industry_model_missing_codes = frozenset(
            row.code for row in rows if self._industry_models and row.industry not in self._industry_ids
        )
        missing_codes = tuple(
            sorted(
                requested_codes.intersection(missing_population_codes)
                | requested_codes.intersection(industry_model_missing_codes)
            )
        )
        requested_codes.difference_update(missing_codes)
        if self._plan.sequence_eligible is not None:
            # The sequence gate ran before row preparation. Keep all residual
            # peers but reject requests that never entered that population.
            input_missing = requested_codes.difference(row.code for row in rows)
            missing_codes = tuple(sorted(set(missing_codes) | input_missing))
            requested_codes.difference_update(input_missing)
        codes = tuple(row.code for row in rows)
        if len(codes) != len(set(codes)):
            raise ValueError(f"{self._strategy.value} model scoring candidates must be unique")
        ordered_rows = tuple(rows)
        revisions = _fact_revisions(
            ordered_rows,
            self._runtime_features.momentum_horizons,
            self._runtime_features.computation_plan.required_fact_ids,
        )
        previous = self._state
        invalidation = AffectedFeatureStages(
            self._runtime_features.computation_plan,
            previous.fact_revisions if previous is not None else None,
            revisions,
        )
        affected = set(invalidation.affected_groups)
        shared = self._shared_features.read(revisions, self._exposure_contract)
        if shared is None:
            daily_returns = self._stage_value(
                "daily_return",
                affected,
                previous.daily_returns if previous is not None else None,
                lambda: tuple(row.returns for row in ordered_rows),
                deadline,
            )
            momenta = self._stage_value(
                "skip_recent_momentum",
                affected,
                previous.momenta if previous is not None else None,
                lambda: tuple(row.momentum for row in ordered_rows),
                deadline,
            )
            residuals = self._stage_value(
                "cross_section_residual",
                affected,
                previous.residuals if previous is not None else None,
                lambda: _residualize_rows(
                    ordered_rows,
                    momenta,
                    self._runtime_features.momentum_horizons,
                    self._exposure_contract,
                ),
                deadline,
            )
            market_state = (
                self._stage_value(
                    "market_state",
                    affected,
                    previous.market_state if previous is not None else None,
                    lambda: _market_state_values(
                        momenta,
                        self._runtime_features.momentum_horizons,
                        self._runtime_features.market_state_horizons,
                    ),
                    deadline,
                )
                if self._runtime_features.market_state_horizons
                else ()
            )
            self._shared_features.publish(
                revisions,
                self._exposure_contract,
                _SharedFeatureMatrices(daily_returns, momenta, residuals, market_state),
            )
        else:
            daily_returns, momenta, residuals, market_state = (
                shared.daily_returns,
                shared.momenta,
                shared.residuals,
                shared.market_state,
            )
            affected.clear()
        computed_groups = () if shared is not None else invalidation.affected_groups
        vector_started = self._monotonic()
        inputs_by_row: list[ModelInput] = []
        for index, row in enumerate(ordered_rows):
            if row.code not in requested_codes or (
                self._industry_models and row.industry not in self._industry_ids
            ):
                continue
            vector = _model_feature_vector(
                index,
                _ModelFeatureVectorContext(
                    daily_returns[index],
                    momenta[index],
                    residuals,
                    market_state,
                    self._runtime_features.return_horizons,
                    self._runtime_features.momentum_horizons,
                    self._runtime_features.market_state_horizons,
                    self._feature_ids,
                ),
            )
            inputs_by_row.append(
                ModelInput(
                    row.code,
                    tuple(vector[feature_id] for feature_id in self._feature_ids),
                    row.industry,
                    population[row.code].model_sequence if self._plan.sequence_eligible is not None else None,
                )
            )
        inputs = tuple(inputs_by_row)
        self._record_stage("model_input_vectors", vector_started)
        deadline.require_time("after_model_input_vectors")
        matching = previous if previous is not None and inputs == previous.inputs else None
        predictions = matching.predictions if matching is not None else None
        if not inputs:
            predictions = ()
        elif predictions is None:
            deadline.require_time("before_batch_prediction")
            started_at = self._monotonic()
            by_industry: dict[str, list[ModelInput]] = {}
            for item in inputs:
                by_industry.setdefault(item.industry if self._industry_models else "", []).append(item)
            predicted: dict[str, ModelPrediction] = {}
            prediction_count_lock = threading.Lock()

            def predict_industry(industry_inputs: tuple[ModelInput, ...]) -> tuple[ModelPrediction, ...]:
                result: list[ModelPrediction] = []
                for start in range(0, len(industry_inputs), _PREDICTION_BATCH_SIZE):
                    deadline.require_time("before_batch_prediction")
                    batch_inputs = tuple(industry_inputs[start : start + _PREDICTION_BATCH_SIZE])
                    with self._status_lock:
                        self._prediction_inflight_count += 1
                    try:
                        batch_predictions = self._predictor.predict(batch_inputs)
                    finally:
                        with self._status_lock:
                            self._prediction_inflight_count -= 1
                    with prediction_count_lock:
                        self._predictor_batch_count += 1
                    deadline.require_time("completed_after_batch_prediction_deadline")
                    if tuple(item.code for item in batch_predictions) != tuple(item.code for item in batch_inputs):
                        raise ValueError(
                            f"{self._strategy.value} production model returned a mismatched prediction batch"
                        )
                    result.extend(batch_predictions)
                return tuple(result)

            groups = tuple(tuple(values) for values in by_industry.values())
            results = (
                context.industry_prediction.predict(predict_industry, groups)
                if self._plan.parallel_industries and context.industry_prediction is not None
                else tuple(predict_industry(group) for group in groups)
            )
            if len(results) != len(groups) or any(
                tuple(item.code for item in result) != tuple(item.code for item in group)
                for result, group in zip(results, groups, strict=True)
            ):
                raise ValueError("industry_prediction_groups_mismatch")
            for result in results:
                predicted.update((item.code, item) for item in result)
            predictions = tuple(predicted[item.code] for item in inputs)
            self._record_stage("batch_prediction", started_at)
            deadline.require_time("completed_after_batch_prediction_deadline")
        if tuple(item.code for item in predictions) != tuple(item.code for item in inputs):
            raise ValueError(f"{self._strategy.value} production model returned a mismatched prediction batch")
        if (
            matching is not None
            and missing_codes == matching.missing_codes
            and industry_model_missing_codes == matching.batch.industry_model_missing_codes
        ):
            self._cache_hit_count += 1
            self._publish_computation_status(
                candidate_count=len(features),
                computed_groups=computed_groups,
                deadline=deadline,
            )
            return matching.batch
        deadline.require_time("before_score_projection")
        batch = _score_predictions(
            self.model_version,
            predictions,
            missing_codes,
            industry_model_missing_codes=industry_model_missing_codes,
            score_scale=self._score_scale,
            production_authority=self._evidence.production_authority,
            prediction_target=self._prediction_target,
        )
        deadline.require_time("completed_after_score_projection_deadline")
        self._state = _ModelComputationState(
            revisions,
            daily_returns,
            momenta,
            residuals,
            market_state,
            inputs,
            predictions,
            missing_codes,
            batch,
        )
        self._publish_computation_status(
            candidate_count=len(features),
            computed_groups=computed_groups,
            deadline=deadline,
        )
        return batch

    def _feature_population(self, features: tuple[FeatureSnapshot, ...]) -> tuple[FeatureSnapshot, ...]:
        sequence_eligible = self._plan.sequence_eligible
        if sequence_eligible is None:
            return features
        # Match the training reference before industry fitting qualifies model coverage.
        # Raw-field, history-quality and point-in-time industry checks belong to prepare_rows.
        return tuple(feature for feature in features if sequence_eligible(feature))

    def _stage_value(
        self,
        group: str,
        affected: set[str],
        previous: _TStage | None,
        calculate: Callable[[], _TStage],
        deadline: _ScoringDeadline,
    ) -> _TStage:
        if group not in affected and previous is not None:
            return previous
        deadline.require_time(f"before_{group}")
        started_at = self._monotonic()
        result = calculate()
        self._record_stage(group, started_at)
        deadline.require_time(f"after_{group}")
        return result

    def _record_stage(self, stage: str, started_at: float) -> None:
        duration_ms = max(0.0, (self._monotonic() - started_at) * 1000.0)
        count, _last, total = self._stage_metrics.get(stage, (0, 0.0, 0.0))
        self._stage_metrics[stage] = (count + 1, duration_ms, total + duration_ms)

    def _publish_computation_status(
        self,
        *,
        candidate_count: int,
        computed_groups: tuple[str, ...],
        deadline: _ScoringDeadline,
        abandon_reason: str | None = None,
    ) -> None:
        all_groups = tuple(stage.calculator_group for stage in self._runtime_features.computation_plan.stages)
        computed = set(computed_groups)
        snapshot = ModelComputationStatus(
            candidate_count=candidate_count,
            request_count=self._request_count,
            cache_hit_count=self._cache_hit_count,
            predictor_batch_count=self._predictor_batch_count,
            computed_groups=computed_groups,
            reused_groups=tuple(group for group in all_groups if group not in computed),
            stage_durations=tuple(
                ModelComputationStageStatus(stage, count, last, total)
                for stage, (count, last, total) in sorted(self._stage_metrics.items())
            ),
            freeze_age_ms=deadline.freeze_age_ms,
            deadline_abandon_reason=abandon_reason,
        )
        with self._status_lock:
            self._computation_status = snapshot


def _score_predictions(
    model_version: str,
    predictions: tuple[ModelPrediction, ...],
    missing_codes: tuple[str, ...],
    *,
    score_scale: str,
    industry_model_missing_codes: frozenset[str] = frozenset(),
    production_authority: bool = True,
    prediction_target: PredictionTarget | None = None,
) -> ModelScoreBatch:
    use_raw_rank = score_scale == LEARNED_RANK_SCORE_SCALE
    valid = tuple(
        item for item in predictions if item.has_valid_probability and (not use_raw_rank or item.has_valid_rank)
    )
    signals = tuple(cast(float, item.rank_raw if use_raw_rank else item.target_probability) for item in valid)
    ranks = AverageRankPercentiles(signals, scale=100.0)
    diagnostics = {
        item.code: ModelDiagnostics(
            cast(float, item.target_probability), RoundScore(rank),
            downside_probability=cast(float, item.downside_probability),
            neutral_probability=cast(float, item.neutral_probability),
        )
        for item, rank in zip(valid, ranks, strict=True)
    }
    missing = set(missing_codes) | {item.code for item in predictions if item.code not in diagnostics}
    population = tuple((item.code, signal) for item, signal in zip(valid, signals, strict=True))
    return ModelScoreBatch(
        model_version,
        diagnostics,
        valid,
        tuple(sorted(missing)),
        industry_model_missing_codes=industry_model_missing_codes,
        score_scale=score_scale,
        production_authority=production_authority,
        prediction_target=prediction_target,
        eligible_input_codes=(
            frozenset(item.code for item in predictions)
            if prediction_target is not None and prediction_target.strategy is Strategy.D25 else None
        ),
        score_model_id=model_version.split(":", 1)[0],
        score_contract_hash=hashlib.sha256(repr((score_scale, model_version)).encode()).hexdigest(),
        rank_population_version="model-prediction-population:"
        + hashlib.sha256(repr(population).encode()).hexdigest(),
    )


def _market_day(feature: FeatureSnapshot) -> date:
    return (
        feature.preview_context.market_trade_date
        if feature.preview_context is not None
        else ShanghaiNow(feature.observed_at).date()
    )


def _row_identity(feature: FeatureSnapshot, contract: _ModelRowContract) -> _ModelRowIdentity:
    fields = (
        *(f"qfq_return_{horizon}d" for horizon in contract.return_horizons),
        *(f"qfq_momentum_{horizon}d_skip5" for horizon in contract.momentum_horizons),
        _AMOUNT_FIELD,
    )
    return _ModelRowIdentity(
        feature.quote.code,
        BoardForSnapshot(feature),
        _market_day(feature),
        feature.history_days,
        feature.quote.industry,
        feature.model_industry,
        feature.model_history_quality.failure if feature.model_history_quality is not None else None,
        tuple(_optional_finite(feature.values.get(name)) for name in fields),
    )


def _eligible_rows(
    features: tuple[FeatureSnapshot, ...],
    contract: _ModelRowContract,
) -> tuple[list[_RawRow], tuple[str, ...]]:
    rows: list[_RawRow] = []
    missing: list[str] = []
    for feature in sorted(features, key=lambda item: item.quote.code):
        if feature.model_history_quality is not None and feature.model_history_quality.failure:
            missing.append(feature.quote.code)
            continue
        row = _raw_row(feature, contract)
        if row is None or (contract.exposure_contract.requires_industry and not row.industry):
            missing.append(feature.quote.code)
        else:
            rows.append(row)
    return rows, tuple(missing)


def _residualize_rows(
    rows: tuple[_RawRow, ...],
    momenta: tuple[tuple[float | None, ...], ...],
    momentum_horizons: tuple[int, ...],
    exposure_contract: ExposureContract,
) -> tuple[tuple[float, ...], ...]:
    if not rows:
        return tuple(() for _ in momentum_horizons)
    residuals: list[tuple[float, ...]] = []
    for index in range(len(momentum_horizons)):
        values = tuple(row[index] for row in momenta)
        if any(value is None for value in values):
            residuals.append(())
            continue
        residuals.append(
            ResidualizeExposure(
                tuple(cast(float, value) for value in values),
                tuple(item.board for item in rows),
                tuple(item.average_amount_20d for item in rows),
                industries=tuple(item.industry for item in rows),
                contract=exposure_contract,
            )
        )
    return tuple(residuals)


def _fact_revisions(
    rows: tuple[_RawRow, ...],
    momentum_horizons: tuple[int, ...],
    required_fact_ids: tuple[str, ...],
) -> tuple[FeatureFactRevision, ...]:
    values: dict[str, object] = {
        "qfq_close_current": tuple((row.code, *row.returns) for row in rows),
        "market_cross_section": tuple(row.code for row in rows),
        "board_cross_section": tuple((row.code, row.board) for row in rows),
        "industry_cross_section": tuple((row.code, row.industry) for row in rows),
        "qfq_average_amount_20d": tuple((row.code, row.average_amount_20d) for row in rows),
    }
    return_by_horizon = {
        horizon: tuple(row.returns[index] for row in rows) for index, horizon in enumerate(_DEFAULT_RETURN_HORIZONS)
    }
    momentum_by_horizon = {
        horizon: tuple(row.momentum[index] for row in rows) for index, horizon in enumerate(momentum_horizons)
    }
    for horizon in (*_DEFAULT_RETURN_HORIZONS, *momentum_horizons):
        values[f"qfq_close_lag_{horizon}"] = tuple(
            (
                row.code,
                return_by_horizon[horizon][index] if horizon in return_by_horizon else None,
                momentum_by_horizon[horizon][index] if horizon in momentum_by_horizon else None,
            )
            for index, row in enumerate(rows)
        )
    return tuple(
        FeatureFactRevision(
            fact_id,
            cast(tuple[FeatureFactValue, ...], _fact_value(values, fact_id)),
        )
        for fact_id in required_fact_ids
    )


def _model_feature_vector(
    index: int,
    context: _ModelFeatureVectorContext,
) -> dict[str, float]:
    values: dict[str, float] = {}
    for horizon, value in zip(context.return_horizons, context.daily_returns, strict=True):
        if value is not None:
            values[f"qfq_return_{horizon}d"] = value
    for horizon, value in zip(context.momentum_horizons, context.momenta, strict=True):
        if value is not None:
            values[f"qfq_momentum_{horizon}d_skip5"] = value
    for horizon, row_values in zip(context.momentum_horizons, context.residuals, strict=True):
        if row_values:
            values[f"qfq_residual_momentum_{horizon}d_skip5"] = row_values[index]
    for horizon, value in zip(context.market_state_horizons, context.market_state, strict=True):
        if value is not None:
            values[f"market_qfq_momentum_{horizon}d_skip5"] = value
    try:
        return {feature_id: values[feature_id] for feature_id in context.feature_ids}
    except KeyError as exc:
        raise ValueError("model feature vector contains a missing value") from exc


def _raw_row(
    feature: FeatureSnapshot,
    contract: _ModelRowContract,
) -> _RawRow | None:
    board = BoardForSnapshot(feature)
    if board not in {Board.MAIN, Board.CHINEXT, Board.STAR}:
        return None
    return_values = tuple(
        _optional_finite(feature.values.get(f"qfq_return_{horizon}d")) for horizon in contract.return_horizons
    )
    momentum_values = tuple(
        _optional_finite(feature.values.get(f"qfq_momentum_{horizon}d_skip5")) for horizon in contract.momentum_horizons
    )
    required = (
        *return_values,
        *momentum_values,
        _optional_finite(feature.values.get(_AMOUNT_FIELD)),
    )
    if any(value is None for value in required):
        return None
    amount = cast(float, _optional_finite(feature.values.get(_AMOUNT_FIELD)))
    if feature.history_days < contract.history_required_sessions or amount <= 0.0:
        return None
    model_industry = feature.model_industry
    if model_industry is not None and model_industry.effective_date > _market_day(feature):
        model_industry = None
    industry = (
        model_industry.industry_id.strip()
        if contract.exposure_contract.requires_industry and model_industry is not None
        else ""
        if contract.exposure_contract.requires_industry
        else feature.quote.industry.strip()
    )
    return _RawRow(
        code=feature.quote.code,
        board=board.value,
        returns=return_values,
        momentum=momentum_values,
        average_amount_20d=amount,
        industry=industry,
    )


def _optional_finite(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    numeric = float(value)
    return numeric if math.isfinite(numeric) else None


def _runtime_feature_contract(profile: LoadedScoringProfile, plan: CrossSectionalScoringPlan) -> _RuntimeFeatureContract:
    profile_feature_ids = tuple(
        feature_id
        for head in profile.heads.values()
        for feature_id in head.predictor.feature_ids
    )
    uses_extended_momentum = plan.supports_extended_momentum and any(
        horizon in feature_id for feature_id in profile_feature_ids for horizon in ("120d", "250d")
    )
    momentum_horizons: tuple[int, ...]
    market_state_horizons: tuple[int, ...]
    if uses_extended_momentum:
        manifest = V2_TOMORROW_MODEL_FEATURE_MANIFEST
        catalog = V2_FEATURE_SPEC_CATALOG
        momentum_horizons = (20, 40, 60, 120, 250)
        market_state_horizons = (120, 250)
    else:
        manifest = TOMORROW_MODEL_FEATURE_MANIFEST
        catalog = FEATURE_SPEC_CATALOG
        momentum_horizons = _DEFAULT_MOMENTUM_HORIZONS
        market_state_horizons = ()
    return _RuntimeFeatureContract(
        BuildFeatureComputationPlan(manifest, catalog),
        _DEFAULT_RETURN_HORIZONS,
        momentum_horizons,
        market_state_horizons,
    )


def _feature_horizon(feature_id: str, prefix: str) -> int:
    suffix = feature_id.removeprefix(prefix).removesuffix("d_skip5").removesuffix("d")
    if not suffix.isdigit() or int(suffix) < 1:
        raise ValueError("model feature horizon is invalid")
    return int(suffix)


def _fact_value(values: dict[str, object], fact_id: str) -> object:
    try:
        return values[fact_id]
    except KeyError as exc:
        raise ValueError(f"model feature fact is unsupported: {fact_id}") from exc


def _market_state_values(
    momenta: tuple[tuple[float | None, ...], ...],
    momentum_horizons: tuple[int, ...],
    market_state_horizons: tuple[int, ...],
) -> tuple[float | None, ...]:
    if not market_state_horizons:
        return ()
    result: list[float | None] = []
    for horizon in market_state_horizons:
        index = momentum_horizons.index(horizon)
        values = tuple(row[index] for row in momenta)
        result.append(
            math.fsum(cast(float, value) for value in values) / len(values) if values and None not in values else None
        )
    return tuple(result)


__all__ = [
    "CrossSectionalScoringPlan",
    "ProductionModelScoringService",
    "SharedModelFeatureCache",
]
