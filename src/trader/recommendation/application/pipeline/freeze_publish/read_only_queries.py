"""Unified read models for every active strategy."""

from __future__ import annotations

import hashlib
import json
import math
from bisect import bisect_left
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import date, datetime, time
from types import MappingProxyType
from typing import Literal, Protocol

from trader.recommendation.application.pipeline.freeze_publish.draft_index import UnifiedFreezeDraftIndex
from trader.recommendation.application.pipeline.freeze_publish.freeze_coverage import (
    FreezeCoverage,
    HistoricalFreezeCoverage,
    ScoredFreezeCoverage,
)
from trader.recommendation.application.pipeline.freeze_publish.snapshot_publisher import (
    UnifiedFreezeIndex,
    UnifiedFreezeSnapshot,
)
from trader.recommendation.application.ports.clock import ClockPort
from trader.recommendation.application.ports.freeze_records import FreezeRecordError, FreezeRecordUnavailableError
from trader.recommendation.application.ports.runtime import TradingCalendarUnavailableError
from trader.recommendation.application.runtime.cadence import PipelineTask
from trader.recommendation.application.runtime.schedule import SHANGHAI
from trader.recommendation.domain.evidence.document_reference import CompanyDocumentReference
from trader.recommendation.domain.evidence.pipeline import RecommendationPipelineStatus
from trader.recommendation.domain.market.frozen_performance import FrozenClose, FrozenPerformance
from trader.recommendation.domain.market.long_review import LongReview
from trader.recommendation.domain.market.models import MarketQuote, ModelIndustryReference
from trader.recommendation.domain.market.research import ResearchComponentCoverage
from trader.recommendation.domain.outcomes.prediction_target import ParsePredictionTargetIdentity, PredictionTarget
from trader.recommendation.domain.outcomes.target_outcome import TargetOutcome
from trader.recommendation.domain.publication.freeze_identity import (
    CommittedFreezeRecord,
    FreezeItem,
    FreezeOverlay,
    FreezeQuote,
    FreezeRiskDisclosure,
    LongProjection,
    LongProjectionItem,
    ScoredFreeze,
    SelectionDiagnostics,
    VisibleScoredSeats,
)
from trader.recommendation.domain.publication.historical_freeze import HistoricalFreezeRecord, HistoricalFreezeSnapshot
from trader.recommendation.domain.publication.historical_pipeline import HistoricalPipelineAudit
from trader.recommendation.domain.publication.long_groups import LongGroupDefinition
from trader.recommendation.domain.publication.model_use import ModelUse
from trader.recommendation.domain.publication.models import ScoredHeadGap, Strategy
from trader.recommendation.domain.publication.preview import PreviewContext
from trader.recommendation.domain.publication.score_ledger import ScoreLedger
from trader.recommendation.domain.scoring.profile_identity import SCORING_PROFILE_IDS, ScoringProfileId

FreezeViewStatus = Literal["ready", "not_ready", "not_applicable"]
_PricePath = Callable[[date, str, float | None, datetime, MarketQuote | None], FrozenPerformance]
ScoreStatus = Literal["scored", "not_applicable"]
_TASK_NAMES = frozenset(task.value for task in PipelineTask)
_COMPANY_ERROR_CODES = frozenset({
    "company_financial_scoring_read_failed",
    "company_not_loaded",
    "company_population_unavailable",
    "company_preload_cancelled",
    "company_preload_deadline",
    "company_preload_capacity",
    "company_publication_changed",
    "company_document_link_identity_ambiguous",
    "company_snapshot:missing",
    "company_snapshot:OSError",
    "company_snapshot:RuntimeError",
    "company_snapshot:ValueError",
    "company_snapshot:TypeError",
    "company_snapshot:FileNotFoundError",
    "company_snapshot:PermissionError",
    "company_snapshot:TimeoutError",
    "company_snapshot:sqlite_schema_unsupported",
    "company_snapshot:sqlite_required_row_missing",
    "company_snapshot:sqlite_integrity_failed",
})


def CompanySourceErrorCode(reason: object) -> str | None:
    if reason is None or reason == "":
        return None
    return reason if isinstance(reason, str) and reason in _COMPANY_ERROR_CODES else "company_snapshot_unavailable"


def PublicTaskName(name: str | None) -> str | None:
    """Expose only task identifiers known to the scheduler."""
    return name if name in _TASK_NAMES else None


class HistoryPendingError(FreezeRecordUnavailableError):
    """A trusted history snapshot has not been delivered yet."""


class FreezeHistoryReaderPort(Protocol):
    def load_history(self, strategy: Strategy, trade_date: date) -> HistoricalFreezeRecord | None: ...

    def list_dates(
        self,
        strategy: Strategy,
        *,
        limit: int = 31,
        year: int | None = None,
        month: int | None = None,
    ) -> tuple[date, ...]: ...


class HistoryQuoteReaderPort(Protocol):
    def cached_quotes(self, codes: Sequence[str]) -> Mapping[str, MarketQuote]: ...

    def diagnostic(self) -> tuple[str, int, int]: ...

    def quote_status(self, quote: MarketQuote, now: datetime) -> str: ...


class _IndustryClassificationReaderPort(Protocol):
    def model_industries(self, codes: Sequence[str]) -> Mapping[str, ModelIndustryReference]: ...


def RequireOutcomeTarget(strategy: Strategy, identity: str | None) -> PredictionTarget:
    """Validate the original identity even when no seat has settled yet."""
    target = ParsePredictionTargetIdentity(identity)
    if target is None or target.strategy is not strategy:
        raise ValueError("outcome target is incompatible with strategy")
    return target


@dataclass(frozen=True)
class OutcomeTierSummary:
    tier: Literal["recommend", "watch", "selected"]
    horizon: int
    sample_count: int
    complete_count: int
    positive_count: int | None
    average_net_excess_pct: float | None
    prediction_target: str | None = None
    hit_count: int | None = None
    freeze_dates: tuple[date, ...] = ()
    settled_dates: tuple[date, ...] = ()
    priced_count: int = 0
    rise_count: int = 0
    decline_count: int = 0
    drop_5_count: int = 0
    mean_return_pct: float | None = None
    worst_return_pct: float | None = None
    daily: tuple[OutcomeTierSummary, ...] = ()


@dataclass(frozen=True)
class OutcomeLeader:
    prediction_target: str
    scope: Literal["previous", "selected", "recommend"]
    profiles: tuple[ScoringProfileId, ...]
    mean_return_pct: float
    freeze_dates: tuple[date, ...]


@dataclass(frozen=True)
class OutcomeAnalysis:
    summaries: tuple[OutcomeTierSummary, ...]
    previous_trade_date: date | None
    previous_selected: OutcomeTierSummary | None
    comparison_status: Literal["ready", "pending", "unavailable"]
    leaders: tuple[OutcomeLeader, ...]


@dataclass(frozen=True)
class TargetOutcomeView:
    code: str
    label: TargetOutcome
    actual_return_pct: float | None
    evidence_dates: tuple[date, ...]
    d25_returns_pct: tuple[float, float, float, float] | None = None


@dataclass(frozen=True, slots=True)
class TargetOutcomeAudit:
    outcomes: tuple[TargetOutcomeView, ...]
    calendar_conflicts: frozenset[str]


class OutcomeSummaryReaderPort(Protocol):
    def summaries(self, strategy: Strategy, *, limit: int = 31) -> tuple[OutcomeTierSummary, ...]: ...

    def target_outcomes(self, record: HistoricalFreezeRecord) -> tuple[TargetOutcomeView, ...]: ...


class CompanyDocumentLinkReaderPort(Protocol):
    def document_links(self, code: str, evidence_ids: tuple[str, ...]) -> tuple[CompanyDocumentReference, ...]: ...


@dataclass(frozen=True)
class FreezeQuerySources:
    history_quotes: HistoryQuoteReaderPort | None = None
    outcome_summaries: OutcomeSummaryReaderPort | None = None
    industry_classifications: _IndustryClassificationReaderPort | None = None
    company_documents: CompanyDocumentLinkReaderPort | None = None
    open_dates: Callable[[], tuple[date, ...]] | None = None


@dataclass(frozen=True)
class FreezeItemView:
    code: str
    name: str
    board: str
    industry: str
    group: str | None
    selected: bool
    rank: int
    selection_rank: int
    action: str
    action_reason: str
    score_status: ScoreStatus
    candidate_score: float | None
    local_score: float | None
    deepseek_score: float | None
    deepseek_risk_penalty: float | None
    final_score: float | None
    risk_codes: tuple[str, ...]
    price: float | None
    pct_change: float | None
    amount: float | None
    turnover_rate: float | None
    market_cap: float | None
    quote_source: str | None
    quote_time: datetime | None
    quote_status: str
    anchor_price: float | None = None
    anchor_source: str | None = None
    anchor_time: datetime | None = None
    setup_type: str | None = None
    downside_status: str | None = None
    downside_reasons: tuple[str, ...] = ()
    downside_atr20_pct: float | None = None
    downside_intraday_reversal_atr: float | None = None
    downside_historical_drawdown_pct: float | None = None
    review_outcome: str | None = None
    research_evidence_count: int | None = None
    research_risk_fact_count: int | None = None
    review_eligible: bool | None = None
    model_signal_score: float | None = None
    predicted_excess_return_pct: float | None = None
    estimated_cost_pct: float | None = None
    predicted_net_excess_pct: float | None = None
    model_disagreement_pct: float | None = None
    target_probability: float | None = None
    downside_probability: float | None = None
    neutral_probability: float | None = None
    research_components: ResearchComponentCoverage | None = None
    risk_details: tuple[FreezeRiskDisclosure, ...] = ()
    score_ledger: ScoreLedger | None = None
    anchor_daily_return_pct: float | None = None
    anchor_to_now_pct: float | None = None
    classified_industry: str | None = None
    selection_date: date | None = None
    selection_price: float | None = None
    selection_to_now_pct: float | None = None
    long_review: LongReview | None = field(default=None, kw_only=True)
    tomorrow_outcome: TargetOutcome | None = None
    d25_outcome: TargetOutcome | None = None
    actual_return_pct: float | None = None
    d25_returns_pct: tuple[float, float, float, float] | None = None
    performance: FrozenPerformance | None = None


@dataclass(frozen=True)
class FreezeDraftView:
    freeze_version: str
    content_hash: str | None
    observed_at: datetime
    input_versions: tuple[tuple[str, str], ...]
    items: tuple[FreezeItemView, ...]
    model_use: ModelUse | None = None

    @property
    def top_scores(self) -> tuple[FreezeItemView, ...]:
        return self.items


@dataclass(frozen=True)
class FreezeView:
    status: FreezeViewStatus
    strategy: Strategy
    trade_date: date | None
    view: Literal["current", "history"]
    score_status: ScoreStatus
    freeze_version: str | None
    content_hash: str | None
    observed_at: datetime | None
    data_age_seconds: float | None
    stage: str | None
    frozen: bool
    frozen_at: datetime | None
    freeze_kind: str | None
    input_versions: tuple[tuple[str, str], ...]
    coverage: FreezeCoverage | HistoricalFreezeCoverage
    filter_reason_counts: tuple[tuple[str, int], ...]
    degraded_reasons: tuple[str, ...]
    items: tuple[FreezeItemView, ...]
    etag: str | None
    draft: FreezeDraftView | None = None
    selection_diagnostics: SelectionDiagnostics | None = None
    pipeline: RecommendationPipelineStatus | HistoricalPipelineAudit | None = None
    outcome_summaries: tuple[OutcomeTierSummary, ...] = ()
    preview_context: PreviewContext | None = field(default=None, kw_only=True)
    head_gap: ScoredHeadGap | None = field(default=None, kw_only=True)
    publication_sequence: int | None = field(default=None, kw_only=True)
    model_use: ModelUse | None = field(default=None, kw_only=True)
    long_groups: tuple[LongGroupDefinition, ...] = field(default=(), kw_only=True)
    read_reasons: tuple[str, ...] = field(default=(), kw_only=True)

    @property
    def projection_version(self) -> str | None:
        return self.etag

    @property
    def top_scores(self) -> tuple[FreezeItemView, ...]:
        return self.items if self.score_status == "scored" else ()


class UnifiedFreezeQueries:
    """Read current identities and immutable formal history without external I/O."""

    def __init__(
        self,
        index: UnifiedFreezeIndex,
        drafts: UnifiedFreezeDraftIndex,
        history: FreezeHistoryReaderPort,
        clock: ClockPort,
        sources: FreezeQuerySources | None = None,
    ) -> None:
        self._index = index
        self._drafts = drafts
        self._history = history
        self._clock = clock
        self._history_quotes = sources.history_quotes if sources is not None else None
        self._price_path: _PricePath | None = None
        self._outcome_summaries = sources.outcome_summaries if sources is not None else None
        self._open_dates = sources.open_dates if sources is not None else None
        self._industry_classifications = sources.industry_classifications if sources is not None else None
        self._company_documents = sources.company_documents if sources is not None else None

    def bind_history_quotes(
        self, quotes: HistoryQuoteReaderPort,
        price_path: _PricePath | None = None,
    ) -> None:
        """Composition-only binding before serving requests."""
        self._history_quotes = quotes
        self._price_path = price_path

    def company_documents(self, code: str, evidence_ids: tuple[str, ...]) -> tuple[CompanyDocumentReference, ...]:
        if len(code) != 6 or not code.isascii() or not code.isdigit() or not 1 <= len(evidence_ids) <= 32:
            raise ValueError("company_document_query_invalid")
        if any(not identity or len(identity) > 200 for identity in evidence_ids):
            raise ValueError("company_document_identity_invalid")
        if self._company_documents is None:
            return ()
        return self._company_documents.document_links(code, tuple(dict.fromkeys(evidence_ids)))

    def current(self, strategy: Strategy) -> FreezeView:
        now = self._clock.now()
        snapshot = self._index.snapshot(strategy)
        return self._current_view(strategy, snapshot, now)

    @staticmethod
    def current_batch(
        profiles: tuple[tuple[str, UnifiedFreezeQueries], ...],
    ) -> tuple[tuple[str, tuple[FreezeView, FreezeView]], ...]:
        snapshots = UnifiedFreezeIndex.snapshot_batch(tuple(query._index for _, query in profiles))
        now = profiles[0][1]._clock.now()
        return tuple(
            (profile, (
                query._current_view(Strategy.TOMORROW, pair[0], now),
                query._current_view(Strategy.D25, pair[1], now),
            ))
            for (profile, query), pair in zip(profiles, snapshots, strict=True)
        )

    def _current_view(self, strategy: Strategy, snapshot: UnifiedFreezeSnapshot, now: datetime) -> FreezeView:
        if strategy is Strategy.LONG:
            return _long_current(snapshot, now)
        freeze, formal = _current_scored(snapshot, strategy, now)
        gap = _current_head_gap(snapshot, now) if formal is None else None
        if freeze is None:
            empty = _empty_view(strategy, now.date(), "current", "scored", "current_freeze_unavailable")
            if gap is not None:
                return _with_head_gap(empty, gap)
            draft = _current_draft(self._drafts.snapshot(strategy), strategy, now)
            if draft is None:
                return empty
            classified_industries = self._classified_industries(VisibleScoredSeats(draft), now)
            draft_view = _observation_draft(draft, classified_industries)
            return replace(
                empty, draft=draft_view, etag=CurrentProjectionVersion(draft.version, None, classified_industries)
            )
        overlay = _matching_overlay(freeze, snapshot.overlay)
        classified_industries = self._classified_industries(VisibleScoredSeats(freeze), now)
        view_input = _ScoredViewInput(
            "current",
            {quote.code: quote for quote in overlay.quotes} if overlay is not None else {},
            overlay.version if overlay is not None else None,
            formal,
            classified_industries,
        )
        view = _scored_view(freeze, now, view_input)
        return _with_head_gap(view, gap) if gap is not None else view

    def event_industries(self, items: tuple[FreezeItem, ...]) -> Mapping[str, str]:
        """Resolve display labels for the event's own seats, including on replay."""
        return MappingProxyType(self._classified_industries(items, self._clock.now()))

    def _classified_industries(self, items: tuple[FreezeItem, ...], now: datetime) -> dict[str, str]:
        source = self._industry_classifications
        if source is None:
            return {}
        codes = tuple(item.code for item in items if not item.industry.strip())
        references = source.model_industries(codes) if codes else {}
        return {
            code: reference.display_name
            for code, reference in references.items()
            if code in codes and reference.classification == "中国上市公司协会上市公司行业分类标准" and reference.effective_date <= now.date()
        }

    def outcome_summaries(self, strategy: Strategy) -> tuple[OutcomeTierSummary, ...]:
        """Use only the configured background summary reader, independent of a selected date."""
        if strategy is Strategy.LONG:
            raise ValueError("Long has no frozen outcomes")
        if self._outcome_summaries is None:
            raise FreezeRecordUnavailableError("outcome_summary_unavailable")
        summaries = self._outcome_summaries.summaries(strategy)
        for summary in summaries:
            if summary.prediction_target is not None:
                RequireOutcomeTarget(strategy, summary.prediction_target)
        return summaries

    def _previous_session(self) -> date | None:
        today = self._clock.now().astimezone(SHANGHAI).date()
        try:
            dates = self._open_dates() if self._open_dates is not None else ()
        except TradingCalendarUnavailableError:
            return None
        index = bisect_left(dates, today)
        return dates[index - 1] if 0 < index < len(dates) else None

    def outcome_analysis(
        self, strategy: Strategy, profiles: tuple[tuple[str, UnifiedFreezeQueries], ...],
    ) -> OutcomeAnalysis:
        summaries = self.outcome_summaries(strategy)
        previous = self._previous_session()
        selected = next((
            day for summary in summaries if summary.tier == "selected"
            for day in summary.daily if day.freeze_dates == (previous,)
        ), None)
        lanes = dict(profiles)
        if set(lanes) != set(SCORING_PROFILE_IDS):
            return OutcomeAnalysis(summaries, previous, selected, "unavailable", ())
        # Let all cold background readers start, even when an earlier one is pending.
        reports: list[tuple[ScoringProfileId, tuple[OutcomeTierSummary, ...]]] = []
        status: Literal["ready", "pending", "unavailable"] = "ready"
        for profile in SCORING_PROFILE_IDS:
            lane = lanes[profile]
            try:
                reports.append((profile, summaries if lane is self else lane.outcome_summaries(strategy)))
            except HistoryPendingError:
                if status == "ready":
                    status = "pending"
            except (OSError, RuntimeError, ValueError):
                status = "unavailable"
        leaders = _outcome_leaders(tuple(reports), previous) if status == "ready" else ()
        return OutcomeAnalysis(summaries, previous, selected, status, leaders)

    def history(self, strategy: Strategy, trade_date: date, *, include_summary: bool = True) -> FreezeView:
        now = self._clock.now()
        if strategy is Strategy.LONG:
            return _empty_view(strategy, trade_date, "history", "not_applicable", "history_not_applicable")
        try:
            record = self._history.load_history(strategy, trade_date)
        except HistoryPendingError:
            return _empty_view(strategy, trade_date, "history", "scored", "history_pending")
        except (FreezeRecordError, OSError):
            return _empty_view(strategy, trade_date, "history", "scored", "history_unavailable")
        if record is None:
            return _empty_view(strategy, trade_date, "history", "scored", "formal_freeze_unavailable")
        freeze = record.freeze
        selected = tuple(item for item in freeze.items if item.selected)
        top = VisibleScoredSeats(freeze)
        codes = tuple(sorted({item.code for item in (*selected, *top)}))
        cached = self._history_quotes.cached_quotes(codes) if self._history_quotes is not None else {}
        anchors = {item.code: item.quote for item in (*selected, *top)}
        quotes: dict[str, FreezeQuote] = {}
        for code, quote in cached.items():
            anchor = anchors.get(code)
            price = quote.price
            if quote.source_time.tzinfo is None or quote.source_time.utcoffset() is None:
                continue
            source_time = quote.source_time.astimezone(SHANGHAI)
            if (
                anchor is None
                or price is None
                or not math.isfinite(price)
                or price <= 0
                or source_time <= anchor.source_time
                or source_time > now
            ):
                continue
            quotes[code] = FreezeQuote(
                code,
                price,
                quote.pct_change,
                quote.amount,
                quote.turnover_rate,
                quote.market_cap,
                quote.source,
                source_time,
                quote.data_version,
            )
        view = _scored_view(freeze, now, _ScoredViewInput("history", quotes, None, record))
        if self._history_quotes is not None:
            error, _, _ = self._history_quotes.diagnostic()
            reasons = (f"history_quotes:{error}",) if error else ()
            owner = self._history_quotes
            items = tuple(replace(item, quote_status=owner.quote_status(cached[item.code], now))
                          if item.code in quotes else item for item in view.items)
            view = replace(view, read_reasons=reasons, items=items,
                           etag=f"{view.etag}:history:{error}:{','.join(item.quote_status for item in items)}")
        if self._price_path is None and self._outcome_summaries is None:
            return view
        if self._price_path is not None:
            try:
                view = replace(view, items=tuple(
                    replace(item, performance=self._price_path(
                        trade_date, item.code, item.anchor_price, now, cached[item.code] if item.code in quotes else None,
                    ))
                    for item in view.items
                ))
            except (OSError, RuntimeError, ValueError):
                view = replace(view, read_reasons=(*view.read_reasons, "history_prices_unavailable"))
        # Both reads share one worker. Queue the selected day before any cross-day work.
        settlement_reason = None
        try:
            identity = dict(view.input_versions).get("prediction_target")
            target = RequireOutcomeTarget(strategy, identity) if identity is not None else None
            if target is not None and self._outcome_summaries is not None:
                outcomes = {outcome.code: outcome for outcome in self._outcome_summaries.target_outcomes(record)}
                settled_items: list[FreezeItemView] = []
                for item in view.items:
                    if not item.selected:
                        settled_items.append(item)
                        continue
                    outcome = outcomes.get(item.code)
                    label = outcome.label if outcome is not None else TargetOutcome.PENDING
                    actual_return_pct = outcome.actual_return_pct if outcome is not None else None
                    if target.strategy is Strategy.TOMORROW:
                        item = replace(item, tomorrow_outcome=label, actual_return_pct=actual_return_pct)
                    else:
                        item = replace(
                            item, d25_outcome=label, actual_return_pct=actual_return_pct,
                            d25_returns_pct=outcome.d25_returns_pct if outcome is not None else None,
                        )
                    settled_items.append(item)
                view = replace(
                    view,
                    items=tuple(settled_items),
                )
        except HistoryPendingError:
            settlement_reason = "settlement_pending"
        except (OSError, RuntimeError, ValueError):
            settlement_reason = "settlement_unavailable"
        if include_summary and self._outcome_summaries is not None:
            try:
                view = replace(view, outcome_summaries=self.outcome_summaries(strategy))
            except HistoryPendingError:
                view = replace(view, read_reasons=(*view.read_reasons, "outcome_summary_pending"))
            except (OSError, RuntimeError, ValueError):
                view = replace(view, read_reasons=(*view.read_reasons, "outcome_summary_unavailable"))
        if settlement_reason is not None:
            view = replace(view, read_reasons=(*view.read_reasons, settlement_reason))
        summary_identity = tuple(
            (
                item.tier,
                item.horizon,
                item.sample_count,
                item.complete_count,
                item.positive_count,
                item.average_net_excess_pct,
                item.prediction_target,
                item.hit_count,
                tuple(day.isoformat() for day in item.freeze_dates),
                tuple(day.isoformat() for day in item.settled_dates),
                item.priced_count,
                item.rise_count,
                item.decline_count,
                item.drop_5_count,
                item.mean_return_pct,
                item.worst_return_pct,
            )
            for item in view.outcome_summaries
        )
        digest = hashlib.sha256(
            json.dumps(
                (summary_identity, view.read_reasons, tuple(
                    (item.tomorrow_outcome, item.d25_outcome, item.actual_return_pct, item.d25_returns_pct,
                     None if item.performance is None else (
                         item.performance.status, item.performance.high_pct, item.performance.drawdown_pct,
                         tuple(_close_identity(p) for p in item.performance.closes),
                         _close_identity(item.performance.quote_close) if item.performance.quote_close else None,
                         item.performance.retained_through.isoformat() if item.performance.retained_through else None,
                     )) for item in view.items
                )),
                ensure_ascii=True,
                separators=(",", ":"),
            ).encode()
        ).hexdigest()[:16]
        return replace(view, etag=f"{view.etag}+outcomes:{digest}")

    def dates(
        self,
        strategy: Strategy,
        *,
        limit: int = 31,
        year: int | None = None,
        month: int | None = None,
    ) -> tuple[date, ...] | None:
        if strategy is Strategy.LONG:
            return ()
        if (year is None) != (month is None):
            raise ValueError("freeze date month requires both year and month")
        try:
            return self._history.list_dates(strategy, limit=limit, year=year, month=month)
        except HistoryPendingError:
            raise
        except (FreezeRecordError, OSError):
            return None


@dataclass(frozen=True, slots=True)
class _PricedDay:
    mean_return_pct: float
    seats: int


def _best_return(
    target: str, scope: Literal["previous", "selected", "recommend"], dates: tuple[date, ...],
    samples: Mapping[ScoringProfileId, Mapping[date, _PricedDay]],
) -> OutcomeLeader:
    means: list[tuple[ScoringProfileId, float]] = []
    for profile, prices in samples.items():
        days = tuple(prices[day] for day in dates)
        total = math.fsum(day.mean_return_pct * day.seats for day in days)
        means.append((profile, total / sum(day.seats for day in days)))
    best = max(value for _, value in means)
    winners = tuple(profile for profile, value in means if value == best)
    return OutcomeLeader(target, scope, winners, best, dates)


def _outcome_leaders(
    reports: tuple[tuple[ScoringProfileId, tuple[OutcomeTierSummary, ...]], ...], previous: date | None,
) -> tuple[OutcomeLeader, ...]:
    """Compare priced seats on common freeze dates, within one strategy and original target."""
    leaders: list[OutcomeLeader] = []
    for row in reports[0][1]:
        target = row.prediction_target
        if target is None or row.tier == "watch":
            continue
        samples = {
            profile: {
                day.freeze_dates[0]: _PricedDay(day.mean_return_pct, day.priced_count)
                for summary in summaries
                if summary.prediction_target == target and summary.tier == row.tier and summary.horizon == row.horizon
                for day in summary.daily if day.priced_count and day.mean_return_pct is not None
            }
            for profile, summaries in reports
        }
        common = tuple(day for day in row.freeze_dates if all(day in days for days in samples.values()))
        if not common:
            continue
        leaders.append(_best_return(target, row.tier, common, samples))
        if row.tier == "selected" and previous is not None and previous in common:
            leaders.append(_best_return(target, "previous", (previous,), samples))
    return tuple(leaders)


def _close_identity(point: FrozenClose) -> tuple[str, float | None, float | None]:
    return point.trade_date.isoformat(), point.price, point.gain_pct


def _current_scored(
    snapshot: UnifiedFreezeSnapshot,
    strategy: Strategy,
    now: datetime,
) -> tuple[ScoredFreeze | None, CommittedFreezeRecord | None]:
    current = snapshot.current
    if isinstance(current, ScoredFreeze) and current.strategy is strategy and current.preview_context is not None:
        return current, None
    boundary = datetime.combine(
        now.date(),
        time(15, 0),
        tzinfo=now.tzinfo,
    )
    if now >= boundary:
        formal = snapshot.formal
        if formal is not None and formal.trade_date == now.date():
            return formal.freeze, formal
    if _current_head_gap(snapshot, now) is not None and isinstance(current, ScoredFreeze):
        return current, None
    if now >= boundary:
        return None, None
    if not isinstance(current, ScoredFreeze) or current.trade_date != now.date():
        return None, None
    return current, None


def _with_head_gap(view: FreezeView, gap: ScoredHeadGap) -> FreezeView:
    failure_identity = f"{gap.trade_date.isoformat()}:{gap.failed_at.isoformat()}:{gap.reason}"
    return replace(view, head_gap=gap, etag=f"{view.etag or ''}+head-gap:{failure_identity}")


def _current_head_gap(snapshot: UnifiedFreezeSnapshot, now: datetime) -> ScoredHeadGap | None:
    gap = snapshot.head_gap
    return gap if gap is not None and gap.failed_at.date() == now.date() else None


def _current_draft(freeze: ScoredFreeze | None, strategy: Strategy, now: datetime) -> ScoredFreeze | None:
    if freeze is None or freeze.strategy is not strategy or freeze.trade_date != now.date():
        return None
    boundary = datetime.combine(
        now.date(),
        time(15, 0),
        tzinfo=now.tzinfo,
    )
    return freeze if now < boundary else None


def _observation_draft(freeze: ScoredFreeze, classified_industries: Mapping[str, str]) -> FreezeDraftView:
    items = tuple(
        replace(_scored_item(item, None, classified_industry=classified_industries.get(item.code)), rank=rank)
        for rank, item in enumerate(VisibleScoredSeats(freeze), start=1)
    )
    return FreezeDraftView(
        freeze.version,
        None,
        freeze.observed_at,
        freeze.input_versions,
        items,
        freeze.model_use,
    )


@dataclass(frozen=True)
class _ScoredViewInput:
    view: Literal["current", "history"]
    quotes: Mapping[str, FreezeQuote]
    overlay_version: str | None
    formal: CommittedFreezeRecord | HistoricalFreezeRecord | None
    classified_industries: Mapping[str, str] = field(default_factory=dict)


def _scored_view(freeze: ScoredFreeze | HistoricalFreezeSnapshot, now: datetime, view_input: _ScoredViewInput) -> FreezeView:
    overlay_quotes = view_input.quotes
    view = view_input.view
    formal = view_input.formal
    items = tuple(
        replace(
            _scored_item(
                item,
                overlay_quotes.get(item.code),
                historical=view == "history",
                classified_industry=view_input.classified_industries.get(item.code),
            ),
            rank=rank,
        )
        for rank, item in enumerate(VisibleScoredSeats(freeze), start=1)
    )
    if isinstance(freeze, HistoricalFreezeSnapshot):
        selected = tuple(item for item in freeze.items if item.selected)
        coverage: FreezeCoverage | HistoricalFreezeCoverage = HistoricalFreezeCoverage(
            freeze.population_count,
            freeze.selection_diagnostics.evaluated_count if freeze.selection_diagnostics is not None else None,
            freeze.rejected_count,
            len(selected),
            sum(item.action.value == "executable" for item in selected),
            sum(item.action.value == "observe" for item in selected),
            sum(item.action.value == "unavailable" for item in selected),
        )
    else:
        coverage = ScoredFreezeCoverage(freeze)
    etag = CurrentProjectionVersion(freeze.version, view_input.overlay_version, view_input.classified_industries)
    if view == "history":
        quote_identity = [
            (code, quote.price, quote.pct_change, quote.amount, quote.turnover_rate, quote.market_cap,
             quote.source, quote.source_time.isoformat(), quote.data_version)
            for code, quote in sorted(overlay_quotes.items())
        ]
        digest = hashlib.sha256(
            json.dumps(quote_identity, ensure_ascii=True, separators=(",", ":")).encode()
        ).hexdigest()[:16]
        etag = f"{freeze.version}+history:{freeze.content_hash}:{digest}"
    return FreezeView(
        "ready",
        freeze.strategy,
        freeze.trade_date,
        view,
        "scored",
        freeze.version,
        freeze.content_hash if view == "history" else None,
        freeze.observed_at,
        max(0.0, (now - freeze.observed_at).total_seconds()),
        freeze.stage,
        formal is not None,
        formal.committed_at if formal is not None else None,
        formal.commit_kind if formal is not None else None,
        freeze.input_versions,
        coverage,
        freeze.filter_aggregates,
        freeze.degraded_reasons,
        items,
        etag,
        selection_diagnostics=freeze.selection_diagnostics,
        pipeline=freeze.pipeline,
        preview_context=freeze.preview_context if isinstance(freeze, ScoredFreeze) else None,
        publication_sequence=freeze.sequence if isinstance(freeze, ScoredFreeze) else None,
        model_use=freeze.model_use,
    )


def _scored_item(
    item: FreezeItem,
    quote: FreezeQuote | None,
    *,
    historical: bool = False,
    classified_industry: str | None = None,
) -> FreezeItemView:
    components = dict(item.score_components)
    model = item.model_diagnostics
    display_quote = quote if historical else quote or item.quote
    paused = not historical and display_quote is not None and display_quote.at_upper_limit
    return FreezeItemView(
        item.code,
        item.name,
        item.board.value,
        item.industry,
        None,
        item.selected,
        item.rank,
        item.selection_rank,
        "observe" if paused else item.action.value,
        "upper_price_limit" if paused else item.reason,
        "scored",
        item.candidate_score,
        item.local_score,
        components.get("deepseek_score"),
        components.get("deepseek_risk_penalty"),
        item.final_score,
        item.risk_codes,
        display_quote.price if display_quote is not None else None,
        display_quote.pct_change if display_quote is not None else None,
        display_quote.amount if display_quote is not None else None,
        display_quote.turnover_rate if display_quote is not None else None,
        display_quote.market_cap if display_quote is not None else None,
        display_quote.source if display_quote is not None else None,
        display_quote.source_time if display_quote is not None else None,
        "live"
        if quote is not None
        else "missing"
        if historical
        else "freeze_anchor"
        if item.quote is not None
        else "missing",
        anchor_price=item.quote.price if item.quote is not None else None,
        anchor_source=item.quote.source if item.quote is not None else None,
        anchor_time=item.quote.source_time if item.quote is not None else None,
        anchor_daily_return_pct=item.quote.pct_change if item.quote is not None else None,
        anchor_to_now_pct=(
            (quote.price / item.quote.price - 1.0) * 100.0
            if historical and quote is not None and item.quote is not None
            else None
        ),
        risk_details=item.risk_details,
        score_ledger=item.score_ledger,
        research_components=(item.research_coverage.components if item.research_coverage is not None else None),
        setup_type=item.setup_type,
        downside_status=item.downside.status if item.downside is not None else None,
        downside_reasons=item.downside.reasons if item.downside is not None else (),
        downside_atr20_pct=item.downside.atr20_pct if item.downside is not None else None,
        downside_intraday_reversal_atr=(item.downside.intraday_reversal_atr if item.downside is not None else None),
        downside_historical_drawdown_pct=(item.downside.historical_drawdown_pct if item.downside is not None else None),
        review_outcome=item.review_outcome,
        research_evidence_count=(item.research_coverage.evidence_count if item.research_coverage is not None else None),
        research_risk_fact_count=(
            item.research_coverage.structured_risk_fact_count if item.research_coverage is not None else None
        ),
        review_eligible=(item.research_coverage.review_eligible if item.research_coverage is not None else None),
        model_signal_score=model.signal_score if model is not None else None,
        predicted_excess_return_pct=model.predicted_excess_return_pct if model is not None else None,
        estimated_cost_pct=model.estimated_cost_pct if model is not None else None,
        predicted_net_excess_pct=model.predicted_net_excess_pct if model is not None else None,
        model_disagreement_pct=model.model_disagreement_pct if model is not None else None,
        target_probability=item.target_probability,
        downside_probability=item.downside_probability,
        neutral_probability=item.neutral_probability,
        classified_industry=classified_industry,
    )


def _long_current(snapshot: UnifiedFreezeSnapshot, now: datetime) -> FreezeView:
    projection = snapshot.current
    if not isinstance(projection, LongProjection):
        return _empty_view(Strategy.LONG, now.date(), "current", "not_applicable", "current_projection_unavailable")
    items = tuple(_long_item(item) for item in projection.items)
    available = sum(item.quote_status != "missing" for item in projection.items)
    coverage = FreezeCoverage(
        candidate_count=len(items),
        evaluated_count=available,
        rejected_count=0,
        selected_count=len(items),
        executable_count=0,
        observation_count=len(items),
    )
    return FreezeView(
        "ready",
        Strategy.LONG,
        projection.trade_date,
        "current",
        "not_applicable",
        projection.version,
        None,
        projection.observed_at,
        max(0.0, (now - projection.observed_at).total_seconds()),
        "current",
        False,
        None,
        None,
        projection.input_versions,
        coverage,
        (),
        projection.degraded_reasons,
        items,
        projection.version,
        long_groups=projection.groups,
    )


def _long_item(item: LongProjectionItem) -> FreezeItemView:
    return FreezeItemView(
        item.code,
        item.name,
        "unsupported",
        item.industry,
        item.group,
        True,
        0,
        0,
        "observe",
        "fixed_long_watchlist",
        "not_applicable",
        None,
        None,
        None,
        None,
        None,
        (),
        item.price,
        item.pct_change,
        item.amount,
        item.turnover_rate,
        item.market_cap,
        item.source or None,
        item.source_time,
        item.quote_status,
        selection_date=item.selection_date,
        selection_price=item.selection_price,
        selection_to_now_pct=item.selection_to_now_pct,
        long_review=item.long_review,
    )


def _matching_overlay(freeze: ScoredFreeze, overlay: FreezeOverlay | None) -> FreezeOverlay | None:
    if (
        overlay is None
        or overlay.strategy is not freeze.strategy
        or overlay.trade_date != freeze.trade_date
        or overlay.parent_version != freeze.version
    ):
        return None
    return overlay


def _empty_view(
    strategy: Strategy,
    trade_date: date,
    view: Literal["current", "history"],
    score_status: ScoreStatus,
    reason: str,
) -> FreezeView:
    return FreezeView(
        "not_applicable" if score_status == "not_applicable" and view == "history" else "not_ready",
        strategy,
        trade_date,
        view,
        score_status,
        None,
        None,
        None,
        None,
        None,
        False,
        None,
        None,
        (),
        FreezeCoverage(0, 0, 0, 0, 0, 0),
        (),
        (),
        (),
        None,
        read_reasons=(reason,),
    )


def CurrentProjectionVersion(
    freeze_version: str, overlay_version: str | None, classified_industries: Mapping[str, str]
) -> str:
    """A validated overlay belongs to its publication even when there are no seats."""
    base = freeze_version if overlay_version is None else f"{freeze_version}+{overlay_version}"
    if not classified_industries:
        return base
    identity = tuple(sorted(classified_industries.items()))
    digest = hashlib.sha256(json.dumps(identity, ensure_ascii=True, separators=(",", ":")).encode()).hexdigest()[:16]
    return f"{base}+industry:{digest}"


__all__ = [
    "CompanySourceErrorCode",
    "CurrentProjectionVersion",
    "HistoryQuoteReaderPort",
    "FreezeQuerySources",
    "FreezeDraftView",
    "FreezeHistoryReaderPort",
    "FreezeItemView",
    "FreezeView",
    "HistoryPendingError",
    "OutcomeAnalysis",
    "OutcomeLeader",
    "OutcomeSummaryReaderPort",
    "OutcomeTierSummary",
    "PublicTaskName",
    "RequireOutcomeTarget",
    "TargetOutcomeAudit",
    "TargetOutcomeView",
    "UnifiedFreezeQueries",
]
