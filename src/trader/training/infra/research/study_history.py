"""Stream one published price window with independently timed reference and company inputs."""

from __future__ import annotations

from bisect import bisect_left
from collections import Counter
from collections.abc import Callable, Generator, Mapping
from contextlib import closing
from dataclasses import dataclass, replace
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path
from types import MappingProxyType
from zoneinfo import ZoneInfo

from trader.download.application.prepare_reference import IndustryPublicationExpiredError
from trader.download.domain.baostock_daily import BaoStockCellStatus
from trader.download.domain.company_events import CompanyDataState, CompanyEventPolicy, CompanyRiskType
from trader.download.domain.company_facts import CompanyFacts
from trader.download.domain.company_source_records import (
    CompanyFinancialScoringObservation,
    CompanyFinancialSourceValues,
)
from trader.download.domain.current_industry import CurrentIndustrySnapshot
from trader.download.domain.history_control import HistorySecurityIdentity
from trader.download.domain.history_revision import HistoryTrainingPoint
from trader.download.domain.prepared_reference import PreparedReferenceObservation
from trader.download.domain.published_history import PublishedHistoryCell
from trader.download.domain.security_master import ListedSecurity
from trader.download.infra.company_facts_reader import SQLiteCompanyEvidenceReader
from trader.download.infra.current_industry_publication import CurrentIndustryCache
from trader.download.infra.history_control_index import HistoryControlIndex
from trader.download.infra.history_price_repair import HistoryPriceRepair
from trader.download.infra.history_snapshot_inspection import LoadPublishedHistorySnapshot
from trader.download.infra.history_snapshot_reader import HistorySnapshotReader
from trader.download.infra.reference_index import SQLiteReferenceIndex
from trader.infra.settings.data_paths import DataPaths
from trader.infra.sqlite_policy import SQLiteIoPolicy
from trader.infra.sqlite_publication import SqlitePublicationError
from trader.recommendation.domain.candidate.filters import BoardForCode
from trader.recommendation.domain.market.history_alignment import (
    AlignedMarketSession,
    AlignMarketSession,
    MarketDailyObservation,
)
from trader.recommendation.domain.market.models import Board
from trader.recommendation.domain.outcomes.prediction_target import ComparableCloseReturn
from trader.recommendation.domain.scoring.company import IsCompanyRiskEffective
from trader.recommendation.infra.normalization.quote import InferOnePriceLimit
from trader.training.application.terminal_holdout_execution import ResearchCancelledError
from trader.training.domain.evaluation.history_qualification import HistoryCoverage, HistoryDayQualification
from trader.training.domain.evaluation.study_inputs import (
    MAX_STUDY_LOOKBACK,
    StudyDay,
    StudyIndustryReceipt,
    StudySecurity,
)

_SHANGHAI = ZoneInfo("Asia/Shanghai")
_LOOKBACK = 120
_BATCH = 512


@dataclass(frozen=True, slots=True)
class _Bar:
    status: BaoStockCellStatus | None
    point: HistoryTrainingPoint | None
    turnover: float | None
    comparable_close: float | None
    reconstructed: bool = False
    valuation: AlignedMarketSession | None = None
    used_previous_close: bool = False


@dataclass(frozen=True, slots=True)
class _HistoryTail:
    """Only past price inputs can pass from one D25 V2 signal to the next."""

    points: tuple[HistoryTrainingPoint | None, ...]
    turnovers: tuple[float | None, ...]
    valuations: tuple[tuple[int, AlignedMarketSession], ...]


def _bar(cell: PublishedHistoryCell) -> _Bar:
    raw, qfq = cell.unadjusted, cell.qfq
    if raw is None or qfq is None or cell.status not in ("complete", "supplier_marked_suspended"):
        return _Bar(cell.status, None, None, None)
    if qfq.reconstructed_from is not None:
        return _Bar(cell.status, None, None, None, reconstructed=True)
    close = qfq.close_price if raw.close_price and raw.close_price > 0 else None
    if cell.status == "supplier_marked_suspended":
        # Only same-day raw and adjusted evidence can settle a D25 horizon.
        observation = MarketDailyObservation(cell.trade_date, qfq.close_price, None, kind="suspended")
        return _Bar(cell.status, None, None, close, valuation=AlignMarketSession(cell.trade_date, observation, None))
    point = HistoryTrainingPoint(
        cell.trade_date, close, qfq.amount, qfq.open_price, qfq.high_price, qfq.low_price, raw.volume,
        raw.open_price, raw.high_price, raw.low_price, raw.close_price, raw.preclose, raw.amount,
    )
    return _Bar(cell.status, point, raw.turnover, close)


def _decimal(value: float | None) -> Decimal | None:
    return None if value is None else Decimal(str(value))


def _return_pct(base: float | None, closes: tuple[float | None, ...], sessions: int) -> float | None:
    change = ComparableCloseReturn(_decimal(base), tuple(_decimal(close) for close in closes), sessions=sessions)
    return float(change * 100) if change is not None else None


@dataclass(frozen=True, slots=True)
class _Labels:
    tomorrow: float | None = None
    d25: float | None = None
    suspended: bool = False
    raw: float | None = None


def _labels(current: HistoryTrainingPoint, future: tuple[_Bar | None, ...]) -> _Labels:
    # Future rows have a single consumer. Never skip a missing or suspended session.
    following = future[0] if future else None
    suspended = following is not None and following.status == "supplier_marked_suspended"
    tomorrow = raw = d25 = None
    if following is not None and following.point is not None:
        tomorrow = _return_pct(current.qfq_close_price, (following.comparable_close,), 1)
        if tomorrow is not None and not following.used_previous_close and following.point.raw_preclose is not None:
            raw = _return_pct(following.point.raw_preclose, (following.point.raw_close_price,), 1)
            # A supplied but invalid reference cannot qualify either the Tomorrow label or its realized return.
            if raw is None:
                tomorrow = None
    if len(future) == 5:
        closes = tuple(bar.comparable_close if bar is not None else None for bar in future[1:])
        d25 = _return_pct(current.qfq_close_price, closes, 4)
    return _Labels(tomorrow, d25, suspended, raw)


def _listed(item: HistorySecurityIdentity | ListedSecurity, day: date) -> bool:
    return item.listed_on <= day and (item.delisted_on is None or day < item.delisted_on)


def _needs_prior(bar: _Bar | None) -> bool:
    return bar is None or (
        bar.status in {"supplier_marked_suspended", "tencent_inferred_suspended", "unknown_missing"}
        and bar.valuation is None and not bar.reconstructed
    )


def _prior_valuation(bar: _Bar) -> AlignedMarketSession | None:
    point = bar.point
    if point is None:
        return bar.valuation
    observation = MarketDailyObservation(
        point.trade_date, point.qfq_close_price, point.qfq_amount, point.qfq_open,
        point.qfq_high, point.qfq_low, point.raw_volume,
    )
    return AlignMarketSession(point.trade_date, observation, None)


def _carry(day: date, suspended: bool, previous: AlignedMarketSession) -> AlignedMarketSession | None:
    observation = MarketDailyObservation(day, None, None, kind="suspended") if suspended else None
    return AlignMarketSession(day, observation, previous)


def _align_prices(
    day: date,
    prices: dict[str, _Bar],
    previous: Mapping[str, _Bar],
    securities: Mapping[str, HistorySecurityIdentity],
) -> None:
    # A whole missing market day breaks continuity. An individual gap can carry a prior valuation.
    if not prices:
        return
    for code, prior in previous.items():
        current = prices.get(code)
        if not _needs_prior(current):
            continue
        security = securities.get(code)
        if security is None or not _listed(security, day):
            continue
        valuation = _prior_valuation(prior)
        if valuation is None or not _listed(security, valuation.trade_date):
            continue
        aligned = _carry(day, current is not None and current.status == "supplier_marked_suspended", valuation)
        if aligned is not None:
            source = current if current is not None else _Bar(None, None, None, None)
            prices[code] = replace(source, valuation=aligned)


@dataclass(frozen=True, slots=True)
class _Reference:
    identity: str | None
    official: Mapping[str, ListedSecurity]
    excluded: frozenset[str]
    unknown: frozenset[str]


def _reference(observation: PreparedReferenceObservation | None, anchor: datetime) -> _Reference:
    if observation is None:
        return _Reference(None, MappingProxyType({}), frozenset(), frozenset())
    if observation.completed_at > anchor or observation.completed_at.date() != anchor.date():
        raise ValueError("study_reference_cutoff_mismatch")
    source = observation.reference
    official = {item.code: item for item in source.official_universe if _listed(item, anchor.date())}
    excluded = frozenset(official).difference(item.code for item in source.eligible_universe)
    unknown = frozenset(item.code for item in source.st_evidence if item.status == "unknown")
    return _Reference(source.identity, MappingProxyType(official), excluded, unknown)


def _industry(
    cache: CurrentIndustryCache, anchor: datetime,
) -> tuple[CurrentIndustrySnapshot | None, str | None]:
    try:
        snapshot = cache.read_fresh_snapshot(anchor)
    except IndustryPublicationExpiredError:
        return None, "industry_receipt_expired"
    except ValueError as exc:
        # A later same-day receipt cannot be substituted for the publication at the anchor.
        if str(exc) == "current_industry_not_published":
            return None, "industry_publication_missing"
        if str(exc) in {"current_industry_payload_invalid", "industry_query_publication_invalid"}:
            return None, "industry_publication_not_verifiable_at_anchor"
        raise
    if not snapshot.observed_at <= anchor < snapshot.refresh_after:
        return None, "industry_publication_not_visible"
    return snapshot, None


@dataclass(frozen=True, slots=True)
class _Company:
    values: tuple[tuple[str, float], ...] = ()
    financial: bool = False
    announcements: bool = False
    after_cutoff: bool = False
    exclusions: tuple[CompanyRiskType, ...] = ()


_LATE_COMPANY = _Company(after_cutoff=True)


def _company(
    facts: CompanyFacts | None, scoring: CompanyFinancialScoringObservation | None,
    anchor: datetime, policy: CompanyEventPolicy,
) -> _Company:
    values: list[tuple[str, float]] = []
    day = anchor.date()
    if scoring is not None:
        report = scoring.observation.financial
        if max(scoring.available_at, scoring.observation.observed_at, report.published_at) > anchor or report.report_date > day:
            raise ValueError("study_financial_cutoff_mismatch")
        values.extend((key, value) for key, value in CompanyFinancialSourceValues(report) if value is not None)
    financial = bool(values)
    if facts is None or max(facts.checked_at, facts.published_at) > anchor:
        return _Company(tuple(values), financial, after_cutoff=facts is not None)
    if facts.pledge_state is CompanyDataState.COMPLETE and facts.pledge is not None and facts.pledge.day <= day:
        values.append(("pledge_ratio_pct", facts.pledge.ratio_pct))
    end = day + timedelta(days=policy.unlock_days)
    if (
        facts.unlock_state is CompanyDataState.COMPLETE and facts.unlock_checked_at is not None
        and facts.unlock_checked_at <= anchor and facts.unlock_coverage_end is not None and facts.unlock_coverage_end >= end
    ):
        values.append(("unlock_ratio_pct", min(
            100.0, sum(item.ratio_pct for item in facts.unlock_schedule if day <= item.day <= end),
        )))
    late = any(event.last_disclosed_at > anchor for event in facts.risk_events) or any(
        positive.last_disclosed_at > anchor for positive in facts.positive_events
    )
    complete = (
        facts.announcement_state is CompanyDataState.COMPLETE and not facts.pending_document_count
        and facts.announcement_coverage_start is not None and facts.announcement_coverage_start <= day
        and facts.announcement_coverage_end is not None and facts.announcement_coverage_end >= day and not late
    )
    risks = Counter(
        event.risk_type for event in facts.risk_events
        if event.last_disclosed_at <= anchor and IsCompanyRiskEffective(event, anchor)
    )
    if complete:
        values.extend((
            ("risk_count", float(sum(risks.values()))),
            ("major_shareholder_reduction", float(risks[CompanyRiskType.MAJOR_SHAREHOLDER_REDUCTION])),
            ("financial_fraud_history", float(CompanyRiskType.FINANCIAL_FRAUD in risks)),
            ("official_investigation_history", float(CompanyRiskType.OFFICIAL_INVESTIGATION in risks)),
            ("forced_delisting_risk", float(CompanyRiskType.FORCED_DELISTING in risks)),
        ))
    exclusions = tuple(risk for risk in (
        CompanyRiskType.FINANCIAL_FRAUD, CompanyRiskType.MAJOR_ILLEGAL, CompanyRiskType.FUND_OCCUPATION,
        CompanyRiskType.ILLEGAL_GUARANTEE, CompanyRiskType.FORCED_DELISTING,
    ) if risk in risks)
    return _Company(tuple(values), financial, complete, late, exclusions)


class StudyHistory:
    """Keep the D25 model grouping separate from each day's 15:00 evidence."""

    def __init__(
        self, root: Path, *, sqlite_policy: SQLiteIoPolicy, cancel_requested: Callable[[], bool],
        company_policy: CompanyEventPolicy | None = None,
        current_industry_at: datetime | None = None,
    ) -> None:
        self._cancel_requested = cancel_requested
        self._check()
        paths = DataPaths(root)
        self._source = LoadPublishedHistorySnapshot(paths.history, sqlite_policy=sqlite_policy)
        self.calendar = self._source.calendar.open_dates
        self.label_cutoff = self._source.snapshot.label_cutoff
        self.snapshot_hash = self._source.snapshot.content_hash
        self.universe_size = len(self._source.universe.securities)
        self._positions = {day: index for index, day in enumerate(self.calendar)}
        self._observed: dict[tuple[date, int], HistoryDayQualification] = {}
        self._reader = HistorySnapshotReader(paths.history, sqlite_policy=sqlite_policy)
        self._control = HistoryControlIndex(paths.history / "catalog.sqlite3", sqlite_policy=sqlite_policy)
        self._tencent = HistoryPriceRepair(paths.history, sqlite_policy=sqlite_policy).source_codes(
            "tencent", through_sequence=self._source.snapshot.sequence,
        )
        self._references = SQLiteReferenceIndex(self._control.reference_path(), sqlite_policy=sqlite_policy)
        self._industries = CurrentIndustryCache(paths.reference / "industry.sqlite3", sqlite_policy=sqlite_policy)
        self.industry_receipt: StudyIndustryReceipt | None = None
        self._d25_industries: MappingProxyType[str, str] | None = None
        if current_industry_at is not None:
            current, issue = _industry(self._industries, current_industry_at)
            codes = tuple(sorted(item.code for item in self._source.universe.securities))
            grouping = current.project(codes) if current is not None else None
            members = grouping.members if grouping is not None else ()
            self._d25_industries = MappingProxyType({item.code: item.reference.industry_id for item in members})
            self.industry_receipt = StudyIndustryReceipt(
                grouping.publication_hash if grouping else None, grouping.content_hash if grouping else None,
                grouping.observed_at if grouping else None, len(members), len(codes) - len(members), issue,
            )
        self._policy = company_policy
        self._companies = SQLiteCompanyEvidenceReader(
            paths.company, event_policy=company_policy, sqlite_policy=sqlite_policy,
        ) if company_policy is not None else None
        self._company_hash = self._companies.publication_identity(
            cancel_requested=self._cancel_requested,
        ) if self._companies is not None else ""
        self._company_issue: str | None = None
        self._facts_visible_from: dict[str, datetime] = {}
        self._empty_financial_anchors: set[datetime] = set()

    def _check(self) -> None:
        if self._cancel_requested():
            raise ResearchCancelledError("research_cancelled")

    def check_publication(self) -> None:
        """Recheck cancellation and the pinned price and company publications before reusing inputs."""
        self._check()
        if self._control.publication_identity() != self.snapshot_hash:
            raise ValueError("study_price_publication_changed")
        if self._companies is not None and self._company_issue is None and (
            self._companies.publication_identity(cancel_requested=self._cancel_requested) != self._company_hash
        ):
            if self._observed:
                raise ValueError("study_company_publication_changed")
            self._company_issue = "study_company_publication_changed"

    def check_industry_publication(self, observed_at: datetime) -> None:
        """Require the pinned grouping, including its gaps, to remain fresh and independently readable."""
        self._check()
        receipt = self.industry_receipt
        if receipt is None or receipt.issue or not receipt.members:
            raise ValueError("study_industry_publication_changed")
        try:
            current, issue = _industry(self._industries, observed_at)
        except (ValueError, RuntimeError) as exc:
            raise ValueError("study_industry_publication_changed") from exc
        self._check()
        if (
            current is None or issue or current.publication_hash != receipt.publication_hash
            or current.observed_at != receipt.observed_at
        ):
            raise ValueError("study_industry_publication_changed")
        codes = tuple(sorted(item.code for item in self._source.universe.securities))
        grouping = current.project(codes)
        if (
            grouping.content_hash != receipt.content_hash or len(grouping.members) != receipt.members
            or len(grouping.gaps) != receipt.missing
        ):
            raise ValueError("study_industry_publication_changed")

    def _read_prices(self, day: date, *, codes: frozenset[str] | None = None) -> dict[str, _Bar]:
        prices: dict[str, _Bar] = {}
        # The verified reader fetches at most 512 codes per SQLite cursor batch for this session.
        with closing(self._reader.iter_published_range_by_code(
            day, day, self._source.snapshot, codes=codes, check=self._check,
        )) as stream:
            for cell in stream:
                if cell.trade_date != day or cell.code in prices:
                    raise ValueError("study_price_identity_invalid")
                prices[cell.code] = _bar(cell)
        return prices

    def _apply_tencent_preclose(
        self, index: int, prices: dict[str, _Bar], previous: Mapping[str, _Bar] | None,
        securities: Mapping[str, HistorySecurityIdentity],
    ) -> None:
        if not index or not self._tencent:
            return
        prior_day = self.calendar[index - 1]
        missing = frozenset(
            code for code, bar in prices.items()
            if code in self._tencent and bar.point is not None and bar.point.raw_preclose is None
            and code in securities and _listed(securities[code], prior_day)
        )
        if previous is None and missing:
            previous = self._read_prices(prior_day, codes=missing)
        if not previous:
            return
        for code in missing:
            prior = previous.get(code)
            trade = prior.point if prior else None
            if (trade is None or trade.trade_date != prior_day or not trade.raw_close_price
                    or not trade.raw_volume or not trade.raw_amount):
                continue
            bar = prices[code]
            assert bar.point is not None
            point = replace(bar.point, raw_preclose=trade.raw_close_price)
            prices[code] = replace(bar, point=point, used_previous_close=True)

    def _window_prior(
        self, start: int, first: Mapping[str, _Bar], securities: Mapping[str, HistorySecurityIdentity],
    ) -> dict[str, _Bar]:
        """Resolve only leading gaps, then replay their exact market dates in chronological order."""
        if not start or not first:
            return {}
        pending = {
            code: bytearray() for code, item in securities.items()
            if _listed(item, self.calendar[start]) and _needs_prior(first.get(code))
        }
        resolved: dict[str, _Bar] = {}
        for index in range(start - 1, -1, -1):
            day = self.calendar[index]
            codes = frozenset(code for code in pending if _listed(securities[code], day))
            if not codes:
                break
            prices = self._read_prices(day, codes=codes)
            if not prices:
                # An empty restricted query alone cannot distinguish missing instruments from a market gap.
                with closing(self._reader.iter_published_range_by_code(
                    day, day, self._source.snapshot, check=self._check,
                )) as stream:
                    if next(stream, None) is None:
                        break
            for code in codes:
                bar = prices.get(code)
                if _needs_prior(bar):
                    pending[code].append(bar is not None and bar.status == "supplier_marked_suspended")
                    continue
                assert bar is not None
                trail = pending.pop(code)
                value = _prior_valuation(bar)
                for offset, suspended in enumerate(reversed(trail), 1):
                    if value is None:
                        break
                    value = _carry(self.calendar[index + offset], bool(suspended), value)
                if value is not None:
                    resolved[code] = _Bar(None, None, None, None, valuation=value)
        return resolved

    def _company_inputs(
        self, securities: tuple[HistorySecurityIdentity, ...], anchor: datetime,
    ) -> dict[str, _Company]:
        if not self._company_hash or self._companies is None or self._policy is None:
            return {}
        # The frozen universe fixes the listed cohort at each anchor. Never infer
        # that financial receipts were absent at a different point in time.
        skip_financial = anchor in self._empty_financial_anchors
        if skip_financial:
            # Even a fully cached day must recheck the publication and its checksum.
            self._companies.read_financial_scoring_observations(
                (), as_of=anchor, cancel_requested=self._cancel_requested,
            )
        any_financial = False
        result: dict[str, _Company] = {}
        for offset in range(0, len(securities), _BATCH):
            self._check()
            codes = tuple(item.code for item in securities[offset:offset + _BATCH])
            seen: dict[str, CompanyFacts] = {}

            def capture(facts: CompanyFacts, batch: dict[str, CompanyFacts] = seen) -> None:
                batch[facts.code] = facts
                self._facts_visible_from[facts.code] = max(facts.checked_at, facts.published_at)

            financial = {} if skip_financial else {
                item.observation.financial.code: item
                for item in self._companies.read_financial_scoring_observations(
                    codes, as_of=anchor, cancel_requested=self._cancel_requested,
                )
            }
            any_financial |= bool(financial)
            required = tuple(
                code for code in codes
                if code in financial or anchor >= self._facts_visible_from.get(code, anchor)
            )
            if required:
                self._companies.visit(required, capture, cancel_requested=self._cancel_requested)
            for code in codes:
                if code not in financial and anchor < self._facts_visible_from.get(code, anchor):
                    result[code] = _LATE_COMPANY
                else:
                    result[code] = _company(seen.get(code), financial.get(code), anchor, self._policy)
        if not any_financial and securities:
            self._empty_financial_anchors.add(anchor)
        return result

    def days(self, dates: tuple[date, ...], *, lookback: int = _LOOKBACK) -> Generator[StudyDay, None, None]:
        with closing(self.observations(dates, lookback=lookback, horizon=5 if lookback else 0)) as stream:
            for day, _ in stream:
                yield day

    def observations(
        self, dates: tuple[date, ...], *, lookback: int, horizon: int, blind_from: date | None = None,
    ) -> Generator[tuple[StudyDay, PreparedReferenceObservation | None], None, None]:
        """Keep the full same-day official reference, including names omitted from the price universe."""
        if type(lookback) is not int or not 0 <= lookback <= MAX_STUDY_LOOKBACK:
            raise ValueError("study_history_lookback_invalid")
        if type(horizon) is not int or horizon not in (0, 1, 5) or not lookback and horizon:
            raise ValueError("study_history_horizon_invalid")
        if dates != tuple(sorted(set(dates))) or any(day not in self._positions for day in dates):
            raise ValueError("study_history_dates_invalid")
        window: dict[int, dict[str, _Bar]] = {}
        tails: dict[str, _HistoryTail] = {}
        securities = {item.code: item for item in self._source.universe.securities}
        previous: dict[str, _Bar] = {}
        cursor = 0
        try:
            for offset, day in enumerate(dates):
                self.check_publication()
                index = self._positions[day]
                # A precheck may use the preceding session's close, but never opens labels.
                signal_only = lookback == 0
                start = max(0, index - lookback)
                sessions = 0 if blind_from is not None and day >= blind_from else horizon
                stop = min(len(self.calendar), index + 1 + sessions)
                if blind_from is not None and day < blind_from <= self.calendar[stop - 1]:
                    raise ValueError("study_history_labels_cross_blind_period")
                for expired in tuple(window):
                    if expired < start:
                        del window[expired]
                for position in range(max(start, cursor), stop):
                    price_day = self.calendar[position]
                    prices = self._read_prices(price_day)
                    restart = position == start and cursor < start
                    self._apply_tencent_preclose(position, prices, None if restart else previous, securities)
                    if not signal_only:
                        if restart:
                            previous = self._window_prior(start, prices, securities)
                        _align_prices(price_day, prices, previous, securities)
                    previous = prices
                    window[position] = prices
                cursor = stop
                history = tuple(window[position] for position in range(start, index + 1))
                future = tuple(window[position] for position in range(index + 1, stop))
                self.check_publication()
                result, evidence = self._day(index, history, future, tails)
                tails.clear()
                self.check_publication()
                if result.qualification.company_issue != self._company_issue:
                    # A concurrent publication invalidated the first, still unconsumed observation.
                    # Rebuild from verified prices only and keep company inputs disabled for this entire scan.
                    result, evidence = self._day(index, history, future, tails)
                if self._observed.setdefault((day, sessions), result.qualification) != result.qualification:
                    raise ValueError("study_daily_evidence_changed")
                yield result, evidence
                if (
                    lookback == MAX_STUDY_LOOKBACK and offset + 1 < len(dates)
                    and self._positions[dates[offset + 1]] == index + 1
                ):
                    tails = {
                        row.code: _HistoryTail(row.history, row.turnover_history_pct, row.valuations)
                        for row in result.rows
                    }
                del result, history, future
        except InterruptedError as exc:
            if self._cancel_requested() and not isinstance(exc, ResearchCancelledError):
                raise ResearchCancelledError("research_cancelled") from exc
            raise

    def _day(
        self,
        index: int,
        history: tuple[dict[str, _Bar], ...],
        future: tuple[dict[str, _Bar], ...],
        tails: dict[str, _HistoryTail],
    ) -> tuple[StudyDay, PreparedReferenceObservation | None]:
        day = self.calendar[index]
        anchor = datetime.combine(day, time(15), tzinfo=_SHANGHAI)
        observation = self._references.read_as_of(anchor)
        reference = _reference(observation, anchor)
        industry, industry_issue = _industry(self._industries, anchor)
        universe = self._source.universe.securities
        listed = tuple(item for item in universe if _listed(item, day))
        companies: dict[str, _Company] = {}
        if self._company_issue is None:
            try:
                companies = self._company_inputs(listed, anchor)
            except SqlitePublicationError as exc:
                # A damaged optional publication cannot supply even one fact. Never switch sources mid-study.
                if self._observed or str(exc) != "sqlite_publication_checksum_mismatch":
                    raise
                self._company_issue = "company_publication_checksum_mismatch"
        counts: Counter[str] = Counter()
        rows: list[StudySecurity] = []
        for position, item in enumerate(listed):
            if position % _BATCH == 0:
                self._check()
            company = companies.get(item.code, _Company())
            counts["financial"] += company.financial
            counts["late"] += company.after_cutoff
            member = industry.member(item.code) if industry is not None else None
            industry_id = (
                member.reference.industry_id if member is not None and member.reference.effective_date <= day else None
            )
            rows.append(self._security(
                item, index, history, future, reference, industry_id, company, counts, tails.pop(item.code, None),
            ))

        not_yet_listed = sum(item.listed_on > day for item in universe)
        eligible = sum(row.eligible for row in rows)
        coverage = HistoryCoverage(
            listed=len(listed), complete=counts["complete"], eligible=eligible,
            official=len(reference.official), matched=counts["matched"], history_only=counts["history_only"],
            identity_conflicts=counts["conflict"], not_yet_listed=not_yet_listed,
            delisted=len(universe) - len(listed) - not_yet_listed,
            outside_listing=len(history[-1].keys() - {item.code for item in listed}),
            st_unknown=counts["unknown_st"], st_excluded=counts["excluded_st"],
            suspended=counts["supplier_marked_suspended"], inferred_suspended=counts["tencent_inferred_suspended"],
            raw_missing=counts["unadjusted_missing"], qfq_missing=counts["qfq_missing"],
            unknown_missing=counts["unknown_missing"], no_row=counts["no_row"],
            reconstructed=counts["reconstructed"], preclose_missing=counts["preclose_missing"],
            tencent_previous_close=counts["tencent_previous_close"],
            one_price_limit=counts["one_price"], limit_available=sum(row.limit_pct is not None for row in rows),
            industry_visible=sum(row.industry is not None for row in rows),
            financial_visible=counts["financial"], announcements_visible=sum(row.announcements_visible for row in rows),
            company_after_cutoff=counts["late"],
            tomorrow_priced=sum(row.tomorrow_return_pct is not None for row in rows if row.eligible),
            tomorrow_raw_comparable=sum(row.tomorrow_raw_return_pct is not None for row in rows if row.eligible),
            tomorrow_suspended=sum(row.confirmed_suspended for row in rows if row.eligible),
            tomorrow_immature=eligible if not future else 0,
            d25_priced=sum(row.d25_return_pct is not None for row in rows if row.eligible),
            d25_immature=eligible if len(future) < 5 else 0,
        )
        qualification = HistoryDayQualification(
            day, coverage, reference_hash=reference.identity,
            industry_hash=industry.publication_hash if industry else None, industry_issue=industry_issue,
            company_hash=None if self._company_issue else self._company_hash or None,
            company_issue=self._company_issue,
        )
        return StudyDay(day, tuple(rows), qualification, self._d25_industries), observation

    def _security(
        self, item: HistorySecurityIdentity, index: int,
        history: tuple[dict[str, _Bar], ...], future: tuple[dict[str, _Bar], ...],
        reference: _Reference, industry: str | None, company: _Company, counts: Counter[str],
        tail: _HistoryTail | None,
    ) -> StudySecurity:
        code = item.code
        board = Board(item.board)
        official = reference.official.get(code)
        conflict = official is not None and (official.board != item.board or official.listed_on != item.listed_on)
        counts["matched"] += official is not None
        counts["history_only"] += reference.identity is not None and official is None
        counts["conflict"] += conflict
        excluded = code in reference.excluded
        counts["excluded_st"] += excluded
        counts["unknown_st"] += not excluded and (official is None or code in reference.unknown)

        # Calendar positions are never compacted, including suspensions and pre-listing gaps.
        first = bisect_left(self.calendar, item.listed_on)
        if tail is None:
            start = index + 1 - len(history)
            bars = tuple(
                prices.get(code) if position >= first else None for position, prices in enumerate(history, start=start)
            )
            points = tuple(bar.point if bar is not None else None for bar in bars)
            turnovers = tuple(bar.turnover if bar is not None else None for bar in bars)
            current = bars[-1]
            prior = bars[-2] if len(bars) > 1 else None
            valuations = tuple(
                (position, bar.valuation) for position, bar in enumerate(bars)
                if bar is not None and bar.valuation is not None and position < len(bars) - 1
            )
        else:
            # The calendar prefix grows until the first full window, then drops one session at a time.
            current, prior = history[-1].get(code), history[-2].get(code)
            drop = len(tail.points) + 1 - len(history)
            points = tail.points[drop:] + (current.point if current is not None else None,)
            turnovers = tail.turnovers[drop:] + (current.turnover if current is not None else None,)
            valuations = tail.valuations
            if drop and valuations:
                valuations = tuple((position - drop, value) for position, value in valuations if position >= drop)
            # A same-day valuation becomes a model input only on the next signal date.
            if prior is not None and prior.valuation is not None:
                valuations += ((len(history) - 2, prior.valuation),)
        # The quote rule can reject a one-price bar. Board and age alone cannot prove the legal limit.
        counts[current.status if current is not None and current.status is not None else "no_row"] += 1
        counts["reconstructed"] += current is not None and current.status == "complete" and current.reconstructed
        point = points[-1]
        substituted = current is not None and current.used_previous_close
        counts["tencent_previous_close"] += substituted
        counts["preclose_missing"] += point is not None and (substituted or not point.raw_preclose)
        one_price = False
        if point is not None:
            one_price = InferOnePriceLimit(
                code, point.raw_close_price, point.raw_high, point.raw_low,
                _return_pct(point.raw_preclose, (point.raw_close_price,), 1),
            )
        counts["one_price"] += one_price
        otherwise_eligible = (
            point is not None and bool(point.raw_preclose) and bool(point.raw_volume) and bool(point.raw_amount)
            and not one_price and not excluded and not conflict
            and BoardForCode(code) is board and (reference.identity is None or official is not None)
            and (official is None or "退" not in official.name)
            and (item.listed_on < self.calendar[0] or index - first >= 5)
        )
        labels = _Labels()
        if point is not None:
            labels = _labels(point, tuple(
                prices.get(code) if _listed(item, self.calendar[position]) else None
                for position, prices in enumerate(future, start=index + 1)
            ))
        return StudySecurity(
            code=code, board=board, history=points, industry=industry,
            eligible=otherwise_eligible and not company.exclusions,
            company_exclusions=company.exclusions if otherwise_eligible else (),
            announcements_visible=company.announcements,
            tomorrow_return_pct=labels.tomorrow, d25_return_pct=labels.d25, confirmed_suspended=labels.suspended,
            turnover_pct=turnovers[-1], company=company.values,
            tomorrow_raw_return_pct=labels.raw, turnover_history_pct=turnovers,
            valuations=valuations,
            listed_sessions=index - first + 1 if item.listed_on >= self.calendar[0] else None,
            resumed=point is not None and prior is not None and prior.status == "supplier_marked_suspended",
            resumed_after_inferred=point is not None and prior is not None and prior.status == "tencent_inferred_suspended",
        )
