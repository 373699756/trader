"""Current market-input and freeze adapters used by the production scheduler."""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import date, datetime
from functools import partial
from itertools import chain

from trader.recommendation.application.pipeline.data_source.input_assembly import (
    BuildModelScoringContext as _model_scoring_context,
)
from trader.recommendation.application.pipeline.data_source.input_assembly import (
    FreezeObservedAt as _freeze_observed_at,
)
from trader.recommendation.application.pipeline.data_source.input_assembly import (
    MergeOverlayQuote as _merge_overlay_quote,
)
from trader.recommendation.application.pipeline.data_source.input_assembly import (
    OverlayObservedAt as _overlay_observed_at,
)
from trader.recommendation.application.pipeline.data_source.input_assembly import (
    SelectedQuoteFeatures as _selected_quote_features,
)
from trader.recommendation.application.pipeline.data_source.source_quality import (
    FreezeFailureCode as _freeze_failure_code,
)
from trader.recommendation.application.pipeline.final_selection.freeze_projection import (
    PrepareScoredReviewDraft,
    ScoredLocalProjection,
    ScoredReviewDraft,
    ScoredReviewProjection,
)
from trader.recommendation.application.pipeline.freeze_publish.draft_index import UnifiedFreezeDraftIndex
from trader.recommendation.application.pipeline.local_score.base_scoring import (
    LocalScoringContext,
    LocalScoringPort,
    LocalScoringService,
)
from trader.recommendation.application.pipeline.policy import RecommendationPolicy
from trader.recommendation.application.pipeline.quality_check.input_quality_service import (
    AssessCandidateInputStage,
    QualityScoringBatch,
)
from trader.recommendation.application.pipeline.quality_check.pipeline_status import (
    BuildSupplyStatus,
    UpdateSupplyStatusFreeze,
)
from trader.recommendation.application.pipeline.stage_output import MeasuredOutput
from trader.recommendation.application.ports.loaded_profile import ModelScoringPort
from trader.recommendation.application.ports.read_only_queries import InputQualityStatus, ResearchAuditIdentity
from trader.recommendation.application.ports.runtime import (
    CycleRequest,
    FreezeBuilderPort,
    FreezeUnavailableError,
    ResearchIntent,
    TradingCalendarUnavailableError,
)
from trader.recommendation.application.ports.scoring import D25NativeInput, TomorrowNativeInput
from trader.recommendation.application.ports.scoring_inputs import AcceptedScoringInputsPort, ScoringInputIdentity
from trader.recommendation.application.runtime.schedule import ShanghaiNow
from trader.recommendation.application.runtime.trading_session import SessionGuard, SessionLease, StaleSessionError
from trader.recommendation.domain.publication.freeze_identity import (
    DisplayQuoteCodes,
    FreezeIdentity,
    FreezeOverlay,
    IdentityCodes,
    ScoredFreeze,
)
from trader.recommendation.domain.publication.model_use import LoadedForecastModel, ModelUse, PredictionDates
from trader.recommendation.domain.publication.models import Strategy

_BuildResearchAudit = Callable[[ScoredFreeze], ResearchAuditIdentity | None]


@dataclass(frozen=True)
class FreezeBuildDependencies:
    policy: RecommendationPolicy
    draft_index: UnifiedFreezeDraftIndex
    now: Callable[[], datetime]
    next_sequence: Callable[[], int] = field(kw_only=True)
    monotonic: Callable[[], float] = field(default=time.monotonic, kw_only=True)
    model_scoring: ModelScoringPort | None = None
    local_scoring: LocalScoringPort | None = None
    research_audit_preparer: Callable[[ScoredLocalProjection], _BuildResearchAudit] | None = None
    loaded_models: tuple[LoadedForecastModel, ...] = field(default=(), kw_only=True)
    model_adopted_at: Callable[[Strategy, str], datetime | None] = field(default=lambda strategy, model_hash: None, kw_only=True)
    open_dates: Callable[[], tuple[date, ...]] | None = field(default=None, kw_only=True)
    project_order: Callable[[ScoredFreeze, ScoredLocalProjection, RecommendationPolicy], ScoredFreeze] | None = field(
        default=None, kw_only=True,
    )


@dataclass(frozen=True)
class _ReviewInput:
    identity: ScoringInputIdentity
    session: SessionLease | None
    deadline: datetime


@dataclass(frozen=True)
class _RetainedDraft:
    review: ScoredReviewDraft
    freeze: ScoredFreeze
    build_audit: _BuildResearchAudit | None
    parent: _ReviewInput | None = None


class LocalFreezeBuilder(FreezeBuilderPort):
    """Own scoring, review parentage and research projections independently of input caches."""

    def __init__(
        self,
        inputs: AcceptedScoringInputsPort,
        *,
        config_version: str,
        dependencies: FreezeBuildDependencies,
    ) -> None:
        self._inputs = inputs
        self._config_version = config_version
        self._policy = dependencies.policy
        self._draft_index = dependencies.draft_index
        self._now = dependencies.now
        self._monotonic = dependencies.monotonic
        self._prepare_research_audit = dependencies.research_audit_preparer
        self._model_scoring = dependencies.model_scoring
        self._local_scoring = dependencies.local_scoring or LocalScoringService(self._model_scoring)
        self._lock = threading.RLock()
        self._drafts: dict[str, _RetainedDraft] = {}
        self._next_sequence = dependencies.next_sequence
        self._publications = {item.strategy: item for item in dependencies.loaded_models}
        self._model_adopted_at = dependencies.model_adopted_at
        self._open_dates = dependencies.open_dates
        self._project_order = dependencies.project_order

    def has_local_draft(self, strategy: Strategy, trade_date: date) -> bool:
        draft = self._draft_index.snapshot(strategy)
        return draft is not None and draft.trade_date == trade_date

    def build_local(self, request: CycleRequest) -> FreezeIdentity | None:
        if request.strategy is Strategy.LONG:
            return None
        batch = self._inputs.batch(request)
        expected_quality = self._inputs.quality(request.strategy)
        sequence = self._next_sequence()
        if batch is None:
            raise FreezeUnavailableError("current native input is unavailable")
        if batch.candidate_stage is None:
            raise FreezeUnavailableError("candidate observations are unavailable")
        if batch.quality_identity is None:
            raise FreezeUnavailableError("scoring input identity is unavailable")
        if batch.population_qualifications is None:
            raise FreezeUnavailableError("discovery population qualifications are unavailable")
        try:
            evaluated_at = _freeze_observed_at(batch)
            started = self._monotonic()
            quality_stage = AssessCandidateInputStage(
                batch.candidate_stage,
                as_of=evaluated_at,
                minimum_history_sessions=(
                    self._model_scoring.history_required_sessions(request.strategy)
                    if self._model_scoring is not None
                    and request.phase != "close_fallback"
                    and self._model_scoring.uses_model(request.strategy)
                    else 20
                ),
                latency_ms=0,
                hard_filter=self._policy.hard_filter,
            )
            quality_stage = MeasuredOutput(quality_stage, started, self._monotonic)
            validation_ms = quality_stage.snapshot.latency_ms
            prepared = batch.candidate_stage.snapshot
            quality_stage = replace(
                quality_stage,
                snapshot=replace(
                    quality_stage.snapshot,
                    latency_ms=(prepared.latency_ms or 0) + (validation_ms or 0),
                    operation_durations=(*prepared.operation_durations, ("validation", validation_ms)),
                ),
            )
            native_input = (TomorrowNativeInput if request.strategy is Strategy.TOMORROW else D25NativeInput)(
                batch.request.trade_date,
                batch.request.phase,
                batch.data_version,
                self._config_version,
                evaluated_at,
                batch.market_features,
                batch.requested_codes,
                batch.candidate_features,
                30.0,
                30.0,
                preview_context=request.preview_context,
            )
            projection = self._local_scoring.score(
                native_input,
                self._policy,
                sequence=sequence,
                context=LocalScoringContext(
                    model_context=_model_scoring_context(request, batch, self._now(), self._monotonic),
                    candidate_stage_counts=batch.candidate_stage_counts,
                    preselection_transient_invalid=batch.preselection_transient_invalid,
                    quality_batch=QualityScoringBatch(quality_stage, native_input),
                    population_qualifications=batch.population_qualifications,
                    monotonic=self._monotonic,
                ),
            )
        except (RuntimeError, TypeError, ValueError) as exc:
            raise FreezeUnavailableError(_freeze_failure_code(exc)) from exc
        quality_status = BuildSupplyStatus(
            projection,
            batch.candidate_stage_counts,
            candidate_quote_eligible=batch.candidate_quote_eligible,
            input_stages=(*batch.input_stages[:-1], quality_stage.snapshot),
        )
        projection = replace(
            projection,
            started_monotonic=batch.started_monotonic,
            discovery_at=batch.population_qualifications.request.evaluated_at,
            discovery_version=batch.population_qualifications.request.data_version,
            replay_market_quotes=batch.replay_market_quotes,
            replay_directed_quotes=batch.replay_directed_quotes,
            local=replace(
                projection.local,
                model_use=self._model_use(projection),
                input_versions=(
                    *projection.local.input_versions,
                    ("session_generation", str(batch.quality_identity.generation)),
                    ("source_revision", str(batch.quality_identity.source_revision)),
                ),
            ),
        )
        review_draft = None
        build_audit = None
        if projection.input_quality.publishable:
            review_draft = PrepareScoredReviewDraft(projection)
            prepare_audit = self._prepare_research_audit
            build_audit = (
                prepare_audit(projection)
                if prepare_audit is not None and projection.local.preview_context is None else None
            )
        quality_status = replace(
            quality_status,
            pipeline=replace(
                quality_status.pipeline,
                elapsed_ms=(
                    max(0, int((self._monotonic() - batch.started_monotonic) * 1000))
                    if batch.started_monotonic is not None
                    else None
                ),
            ),
        )
        freeze = replace(projection.local, pipeline=quality_status.pipeline)
        if review_draft is not None and self._project_order is not None:
            freeze = self._project_order(freeze, projection, self._policy)
            if "astra_order" in dict(freeze.input_versions):
                # The local review draft and replay only describe the score-based six.
                review_draft = replace(review_draft, review_candidates=())
                build_audit = None
        with SessionGuard(request.session), self._lock:
            accepted = self._inputs.replace_quality(
                batch.quality_identity,
                expected_quality,
                quality_status,
                parent_version=freeze.version,
                session=request.session,
            )
            if review_draft is None:
                if accepted:
                    self._draft_index.publish(freeze)
                raise FreezeUnavailableError(projection.input_quality.status)
            self._drafts[freeze.version] = _RetainedDraft(
                replace(review_draft, local=freeze),
                freeze,
                build_audit,
                _ReviewInput(batch.quality_identity, request.session, request.review_deadline) if accepted else None,
            )
            self._trim_research_sources()
        return freeze

    def _model_use(self, projection: ScoredLocalProjection) -> ModelUse | None:
        source = projection.native_input
        publication = self._publications.get(source.strategy)
        if (
            publication is None or projection.score_model_version is None
            or projection.score_model_version.rsplit(":", 1)[-1] != publication.model_hash
        ):
            return None
        signal = source.preview_context.market_trade_date if source.preview_context else source.trade_date
        try:
            calendar = self._open_dates() if self._open_dates is not None else ()
        except TradingCalendarUnavailableError:
            calendar = ()
        generated = ShanghaiNow(self._now())
        adopted = self._model_adopted_at(source.strategy, publication.model_hash) or generated
        latest_quote = max(f.quote.source_time for f in chain(source.market_features, source.candidate_features))
        return ModelUse(
            publication.model_hash, publication.quality, generated, adopted, latest_quote,
            PredictionDates(source.strategy, signal, calendar),
        )

    def input_quality_status(self) -> tuple[InputQualityStatus, ...]:
        return self._inputs.input_quality_status()

    def projection(self, version: str) -> ScoredReviewDraft | None:
        with self._lock:
            draft = self._drafts.get(version)
            return draft.review if draft is not None else None

    def register_review(
        self,
        projection: ScoredReviewDraft,
        review: ScoredReviewProjection,
    ) -> ScoredFreeze | None:
        with self._lock:
            draft = self._drafts.get(projection.local.version)
        if draft is None or draft.parent is None:
            return None
        try:
            with SessionGuard(draft.parent.session):
                return self._register_current_review(projection, review, draft, draft.parent)
        except StaleSessionError:
            return None

    def _register_current_review(
        self, projection: ScoredReviewDraft, review: ScoredReviewProjection, draft: _RetainedDraft, context: _ReviewInput
    ) -> ScoredFreeze | None:
        at = ShanghaiNow(self._now())
        valid_before = (
            context.deadline
            if projection.local.preview_context is not None
            else at.replace(hour=15, minute=0, second=0, microsecond=0)
        )
        if at.date() != context.identity.trade_date or at >= valid_before:
            return None
        freeze = review.freeze or projection.local
        if review.freeze is not None and freeze.parent_version != projection.local.version:
            return None
        current = self._inputs.quality(freeze.strategy)
        if (
            current is None
            or current.identity != context.identity
            or current.parent_version != projection.local.version
        ):
            return None
        quality = UpdateSupplyStatusFreeze(
            current.quality,
            projection,
            freeze,
            scored_snapshots=review.stages.snapshots,
        )
        quality = replace(
            quality,
            pipeline=replace(
                quality.pipeline,
                elapsed_ms=(
                    max(0, int((self._monotonic() - projection.started_monotonic) * 1000))
                    if projection.started_monotonic is not None
                    else None
                ),
            ),
        )
        freeze = replace(freeze, pipeline=quality.pipeline)
        if not self._inputs.replace_quality(
            context.identity,
            current,
            quality,
            parent_version=freeze.version,
            session=context.session,
            valid_before=valid_before,
        ):
            return None
        if review.freeze is None:
            return None
        with self._lock:
            self._drafts[freeze.version] = replace(draft, freeze=freeze, parent=None)
            self._trim_research_sources()
        return freeze

    def research_audit_factory(self, version: str) -> Callable[[], ResearchAuditIdentity | None]:
        with self._lock:
            draft = self._drafts.get(version)
        if draft is None or draft.build_audit is None:
            return lambda: None
        return partial(draft.build_audit, draft.freeze)

    def research_intent(self, freeze: ScoredFreeze) -> ResearchIntent:
        with self._lock:
            draft = self._drafts.get(freeze.version)
        if draft is None:
            raise FreezeUnavailableError("research projection is unavailable")
        candidates = draft.review.requested_codes
        selected = sorted((item for item in freeze.items if item.selected), key=lambda item: item.rank)
        remaining = tuple(item for item in freeze.items if not item.selected)
        priority = tuple(dict.fromkeys(item.code for item in (*selected, *remaining)))
        return ResearchIntent(freeze.strategy, freeze.trade_date, priority, candidates)

    def initial_overlay(self, freeze: ScoredFreeze) -> FreezeOverlay:
        quotes = tuple(item.quote for item in freeze.items if item.selected and item.quote is not None)
        selected_count = sum(item.selected for item in freeze.items)
        if len(quotes) != selected_count:
            raise FreezeUnavailableError("freeze_quote_unavailable")
        return FreezeOverlay(
            strategy=freeze.strategy,
            trade_date=freeze.trade_date,
            parent_version=freeze.version,
            observed_at=freeze.observed_at,
            quotes=quotes,
            sequence=self._next_sequence(),
        )

    def refreshed_overlay(
        self,
        freeze: ScoredFreeze,
        request: CycleRequest,
        previous: FreezeOverlay | None,
    ) -> FreezeOverlay | None:
        if freeze.trade_date != request.trade_date:
            return None
        if previous is not None and previous.parent_version != freeze.version:
            return None
        if request.phase == "quote_overlay":
            topk = self._inputs.topk_batch()
            if topk is None or topk.observed_at != request.observed_at:
                raise FreezeUnavailableError("topk quote batch is unavailable")
            features_by_code = {feature.quote.code: feature for feature in topk.features}
        else:
            batch = self._inputs.batch(request)
            if batch is None:
                return None
            features_by_code = _selected_quote_features(batch, IdentityCodes(freeze))
        selected_codes = (
            IdentityCodes(freeze) | DisplayQuoteCodes(freeze)
            if request.phase == "quote_overlay"
            else IdentityCodes(freeze)
        )
        features_by_code = {code: feature for code, feature in features_by_code.items() if code in selected_codes}
        observed_at = _overlay_observed_at(request, tuple(features_by_code.values()))
        if previous is not None and previous.observed_at > observed_at:
            return None
        quotes = {quote.code: quote for quote in previous.quotes} if previous is not None else {}
        changed = False
        for feature in features_by_code.values():
            changed = _merge_overlay_quote(quotes, feature, observed_at) or changed
        if not changed:
            return None
        return FreezeOverlay(
            strategy=freeze.strategy,
            trade_date=freeze.trade_date,
            parent_version=freeze.version,
            observed_at=observed_at,
            quotes=tuple(quotes.values()),
            sequence=self._next_sequence(),
        )

    def _trim_research_sources(self) -> None:
        # A hybrid shares its local parent's retention window.
        retained: dict[Strategy, set[str]] = {}
        for draft in sorted(self._drafts.values(), key=lambda item: item.review.local.sequence, reverse=True):
            local = draft.review.local
            versions = retained.setdefault(local.strategy, set())
            if len(versions) < 2:
                versions.add(local.version)
        for version, draft in tuple(self._drafts.items()):
            local = draft.review.local
            if local.version not in retained[local.strategy]:
                self._drafts.pop(version)
        while len(self._drafts) > 64:
            self._drafts.pop(next(iter(self._drafts)))
