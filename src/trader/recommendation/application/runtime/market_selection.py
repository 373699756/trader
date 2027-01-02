"""Independent GPT screening from the last observed full-market cut."""

from __future__ import annotations

import logging
import threading
from collections import Counter
from collections.abc import Callable
from dataclasses import KW_ONLY, dataclass, replace
from datetime import datetime
from typing import Protocol

from trader.infra.serialization.canonical_codec import CanonicalDigest
from trader.recommendation.application.ports.market_data import FullMarketFeatureBatch
from trader.recommendation.application.ports.selection_financials import SelectionFinancialsPort
from trader.recommendation.application.runtime.gpt_schedule import GptSlot, GptTask, StopGptBatches
from trader.recommendation.application.runtime.schedule import ShanghaiNow
from trader.recommendation.domain.candidate.filters import HardFilterPolicy
from trader.recommendation.domain.evidence.hotspots import HotspotSnapshot, HotspotView
from trader.recommendation.domain.evidence.pipeline import SourceHealthState
from trader.recommendation.domain.market.quote_freshness import MAX_CANDIDATE_QUOTE_AGE_SECONDS
from trader.recommendation.domain.publication.models import Strategy
from trader.recommendation.domain.selection.gpt_market import ProjectSelectionMarket, SelectionMarket, SelectionStock

_LOGGER = logging.getLogger(__name__)


def _check_limits(market_batch_size: int, top_k: int) -> None:
    if (
        type(market_batch_size) is not int or not 1 <= market_batch_size <= 100
        or type(top_k) is not int or not 1 <= top_k <= 6
    ):
        raise ValueError("invalid_market_selection_limits")


@dataclass(frozen=True, slots=True)
class MarketObservation:
    batch: FullMarketFeatureBatch
    observed_at: datetime
    policy: HardFilterPolicy

    @property
    def valid_source(self) -> bool:
        return (
            not self.batch.used_fallback
            and self.batch.static_stages[0].source_health.state is SourceHealthState.READY
        )

    def project(self, as_of: datetime, news: HotspotView) -> SelectionMarket:
        batch = self.batch
        return ProjectSelectionMarket(
            batch.issuer_eligibility, batch.features, batch.raw_quotes, observed_at=self.observed_at, as_of=as_of,
            news=news, policy=self.policy, max_age_seconds=MAX_CANDIDATE_QUOTE_AGE_SECONDS,
            declared_count=batch.static_stages[0].input_count, issuer_exclusions=batch.issuer_exclusions,
            valid_cut=self.valid_source,
        )


class GptMarketCapture:
    """Keep the latest observation and the cut immediately preceding this minute."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._latest: MarketObservation | None = None
        self._previous: MarketObservation | None = None

    def capture(self, batch: FullMarketFeatureBatch, observed_at: datetime, policy: HardFilterPolicy) -> None:
        with self._lock:
            if self._latest is None or observed_at > self._latest.observed_at:
                minute = observed_at.replace(second=0, microsecond=0)
                if self._latest is not None and self._latest.observed_at <= minute:
                    self._previous = self._latest if self._latest.observed_at.date() == minute.date() else None
                self._latest = MarketObservation(batch, observed_at, policy)

    def read(self, *, as_of: datetime | None = None) -> MarketObservation | None:
        with self._lock:
            if as_of is not None and self._latest is not None and self._latest.observed_at > as_of:
                return self._previous if self._previous is not None and self._previous.observed_at <= as_of else None
            return self._latest


@dataclass(frozen=True, slots=True)
class SelectionChoice:
    strategy: Strategy
    code: str
    rank: int
    reason: str
    risk: str
    source: str


@dataclass(frozen=True, slots=True)
class SelectionInput:
    task_id: str
    as_of: datetime
    stocks: tuple[SelectionStock, ...]
    news: HotspotSnapshot | None
    top_k: int
    target: Strategy | None = None
    nominations: tuple[SelectionChoice, ...] = ()


@dataclass(frozen=True, slots=True)
class SelectionReply:
    choices: tuple[SelectionChoice, ...]
    attempts: int
    error: str = ""
    model: str = ""


class SelectionSource(Protocol):
    def can_cover(self, batches: tuple[SelectionInput, ...], *, deadline: float) -> bool: ...

    def select(self, request: SelectionInput, *, deadline: float) -> SelectionReply: ...


@dataclass(frozen=True, slots=True)
class ScanBatch:
    task_id: str
    codes: tuple[str, ...]
    input_digest: str
    reply: SelectionReply


@dataclass(frozen=True, slots=True)
class MarketCoverage:
    """Keep the explainable denominator without copying the whole quote feed into the journal."""

    as_of: datetime
    reference: str
    total: int
    eligible: tuple[str, ...]
    excluded: tuple[tuple[str, str], ...]
    gaps: tuple[tuple[str, str], ...]
    news_status: str
    digest: str
    market_batch_size: int
    top_k: int

    def __post_init__(self) -> None:
        _check_limits(self.market_batch_size, self.top_k)

    @property
    def complete(self) -> bool:
        universe = (*self.eligible, *(code for code, _ in self.excluded))
        return (
            not self.gaps and bool(self.eligible) and len(universe) == self.total == len(set(universe))
            and self.eligible == tuple(sorted(self.eligible))
        )


@dataclass(frozen=True, slots=True)
class MarketScan:
    market: MarketCoverage | None
    batches: tuple[ScanBatch, ...]
    error: str = ""
    completed_at: datetime | None = None

    @property
    def covered_codes(self) -> tuple[str, ...]:
        return tuple(code for batch in self.batches if not batch.reply.error for code in batch.codes)

    @property
    def complete(self) -> bool:
        if self.error or self.market is None or not self.market.complete or self.completed_at is None:
            return False
        expected = self.market.eligible
        size = self.market.market_batch_size
        return not any(batch.reply.error for batch in self.batches) and tuple(
            batch.codes for batch in self.batches
        ) == tuple(expected[index:index + size] for index in range(0, len(expected), size))


@dataclass(frozen=True, slots=True)
class FinalSelection:
    """An independently checked proposal, never a published record."""

    strategy: Strategy
    task_id: str
    input_digest: str
    news_status: str
    reply: SelectionReply
    stocks: tuple[SelectionStock, ...] = ()
    completed_at: datetime | None = None
    scan_digest: str = ""


def SelectionViolation(request: SelectionInput, choices: tuple[SelectionChoice, ...]) -> str:
    universe = {stock.code: stock for stock in request.stocks}
    seen: set[tuple[Strategy, str]] = set()
    for index, choice in enumerate(choices, start=1):
        if choice.strategy not in (Strategy.TOMORROW, Strategy.D25) or (
            request.target is not None and choice.strategy is not request.target
        ):
            return "wrong_target"
        if (choice.strategy, choice.code) in seen:
            return "duplicate_selection"
        seen.add((choice.strategy, choice.code))
        if choice.code not in universe:
            return "outside_selection_input"
        stock = universe[choice.code]
        if choice.source not in (stock.quote_id, *stock.news_sources):
            return "unverified_source"
        if choice.rank != (index if request.target is not None else 0):
            return "invalid_rank"
    if request.target is None:
        if any(count > 2 for count in Counter(choice.strategy for choice in choices).values()):
            return "nomination_limit"
    else:
        if not 1 <= len(choices) <= request.top_k:
            return "invalid_selection_size"
        if any(count > 4 for count in Counter(universe[choice.code].board for choice in choices).values()):
            return "board_limit"
    return ""


@dataclass(frozen=True, slots=True)
class GptMarketSelection:
    capture: GptMarketCapture
    source: SelectionSource
    now: Callable[[], datetime]
    monotonic: Callable[[], float]
    _: KW_ONLY
    market_batch_size: int
    top_k: int
    financials: SelectionFinancialsPort | None = None

    def __post_init__(self) -> None:
        _check_limits(self.market_batch_size, self.top_k)

    def _with_financials(self, stocks: tuple[SelectionStock, ...], as_of: datetime) -> tuple[SelectionStock, ...]:
        if self.financials is None:
            return stocks
        try:
            rows = self.financials.financials(tuple(stock.code for stock in stocks), as_of)
        except (OSError, ValueError) as exc:
            # Optional reports never authorize excluding an issuer or bypassing a hard filter.
            _LOGGER.warning("Independent selection financials unavailable: %s", type(exc).__name__)
            return stocks
        counts = Counter(row.code for row in rows)
        by_code = {
            row.code: replace(row, available_at=ShanghaiNow(row.available_at)) for row in rows
            if counts[row.code] == 1 and row.available_at.utcoffset() is not None
            and row.report_date <= row.available_at.astimezone(as_of.tzinfo).date() and row.available_at <= as_of
        }
        return tuple(replace(stock, financials=by_code.get(stock.code)) for stock in stocks)

    def project(self, as_of: datetime, news: HotspotView) -> SelectionMarket | None:
        cut = self.capture.read(as_of=as_of)
        return cut.project(as_of, news) if cut is not None else None

    def _select(self, request: SelectionInput, slot: GptSlot, deadline: float) -> SelectionReply:
        if self.monotonic() >= deadline or not slot.scheduled_at <= ShanghaiNow(self.now()) < slot.deadline_at:
            return SelectionReply((), 0, "outside_window")
        reply = self.source.select(request, deadline=deadline)
        if self.monotonic() >= deadline or ShanghaiNow(self.now()) >= slot.deadline_at:
            return SelectionReply((), reply.attempts, "late_selection", reply.model)
        error = reply.error or SelectionViolation(request, reply.choices)
        return SelectionReply((), reply.attempts, error, reply.model) if error else reply

    def scan(self, slot: GptSlot, news: HotspotView) -> MarketScan:
        now = ShanghaiNow(self.now())
        if slot.task is not GptTask.MARKET_SCAN or not slot.scheduled_at <= now < slot.deadline_at:
            return MarketScan(None, (), "outside_scan_window")
        return self.scan_projected(slot, self.project(now, news))

    def scan_projected(self, slot: GptSlot, market: SelectionMarket | None) -> MarketScan:
        """Use the exact cut admitted by the scheduler, even if new quotes arrive."""
        now = ShanghaiNow(self.now())
        if slot.task is not GptTask.MARKET_SCAN or not slot.scheduled_at <= now < slot.deadline_at:
            return MarketScan(None, (), "outside_scan_window")
        if market is None:
            return MarketScan(None, (), "market_incomplete")
        if not slot.scheduled_at <= market.as_of <= now:
            return MarketScan(None, (), "outside_scan_window")
        deadline = self.monotonic() + (slot.deadline_at - now).total_seconds()
        coverage = MarketCoverage(
            market.as_of, market.reference, market.total, tuple(stock.code for stock in market.eligible),
            market.excluded, market.gaps, market.news_status, market.digest, self.market_batch_size, self.top_k,
        )
        if not coverage.complete:
            return MarketScan(coverage, (), "market_incomplete")
        size = self.market_batch_size
        stocks = self._with_financials(market.eligible, market.as_of)
        requests = tuple(
            SelectionInput(
                f"{slot.task_id}.{offset // size + 1:03d}", market.as_of, stocks[offset:offset + size],
                market.news, self.top_k,
            ) for offset in range(0, len(market.eligible), size)
        )
        if not self.source.can_cover(requests, deadline=deadline):
            return MarketScan(coverage, (), "coverage_not_authorized")
        batches: list[ScanBatch] = []
        stopped = False
        for request in requests:
            reply = SelectionReply((), 0, "scan_stopped") if stopped else self._select(request, slot, deadline)
            batches.append(ScanBatch(
                request.task_id, tuple(stock.code for stock in request.stocks), CanonicalDigest(request), reply,
            ))
            if StopGptBatches(reply.error, reply.attempts):
                stopped = True
        finished = ShanghaiNow(self.now())
        error = "scan_incomplete" if any(batch.reply.error for batch in batches) or finished >= slot.deadline_at else ""
        return MarketScan(coverage, tuple(batches), error, finished)

    def finalize(
        self, slot: GptSlot, scan: MarketScan, news: HotspotView, *, max_candidates: int | None = None,
    ) -> FinalSelection:
        if slot.task not in (GptTask.FINAL_TOMORROW, GptTask.FINAL_D25):
            raise ValueError("final_selection_slot_required")
        strategy = Strategy.TOMORROW if slot.task is GptTask.FINAL_TOMORROW else Strategy.D25
        now = ShanghaiNow(self.now())

        def failed(reason: str) -> FinalSelection:
            return FinalSelection(strategy, slot.task_id, "", news.status, SelectionReply((), 0, reason))

        if not slot.scheduled_at <= now < slot.deadline_at:
            return failed("outside_final_window")
        if not scan.complete or scan.market is None or scan.market.as_of.date() != now.date() or scan.market.as_of > now:
            return failed("scan_incomplete")
        if (scan.market.market_batch_size, scan.market.top_k) != (self.market_batch_size, self.top_k):
            return failed("selection_limits_changed")
        deadline = self.monotonic() + (slot.deadline_at - now).total_seconds()
        market = self.project(now, news)
        if market is None or not market.complete or market.reference != scan.market.reference:
            return failed("market_incomplete")
        nominations = tuple(
            choice for batch in scan.batches for choice in batch.reply.choices if choice.strategy is strategy
        )
        nominated = {item.code for item in nominations}
        original = set(scan.covered_codes)
        stocks = tuple(
            stock for stock in market.eligible if stock.code in original and (stock.code in nominated or stock.news_sources)
        )
        if not stocks:
            return failed("no_candidates")
        if max_candidates is not None and len(stocks) > max_candidates:
            return failed("coverage_not_authorized")
        stocks = self._with_financials(stocks, now)
        candidates = {stock.code: stock for stock in stocks}
        request = SelectionInput(
            slot.task_id, now, stocks, market.news, self.top_k, strategy,
            tuple(pick for pick in nominations if pick.code in candidates),
        )
        reply = self._select(request, slot, deadline)
        return FinalSelection(
            strategy, slot.task_id, CanonicalDigest(request), market.news_status, reply,
            tuple(candidates[pick.code] for pick in reply.choices), ShanghaiNow(self.now()), CanonicalDigest(scan),
        )
