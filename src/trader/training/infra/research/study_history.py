"""Stream one published price window with independently timed reference and company inputs."""

from __future__ import annotations

from bisect import bisect_left
from collections import Counter
from collections.abc import Callable, Iterator, Mapping
from contextlib import closing
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path
from types import MappingProxyType
from zoneinfo import ZoneInfo

from trader.download.application.prepare_reference import IndustryPublicationExpiredError
from trader.download.domain.baostock_daily import BaoStockCellStatus
from trader.download.domain.company_events import CompanyDataState, CompanyEventPolicy, CompanyRiskType
from trader.download.domain.company_facts import CompanyFacts
from trader.download.domain.company_source_records import CompanyFinancialScoringObservation, CompanyFinancialSourceValues
from trader.download.domain.current_industry import CurrentIndustrySnapshot
from trader.download.domain.history_control import HistorySecurityIdentity
from trader.download.domain.history_revision import HistoryTrainingPoint
from trader.download.domain.prepared_reference import PreparedReferenceObservation
from trader.download.domain.published_history import PublishedHistoryCell
from trader.infra.sqlite_publication import SqlitePublicationError
from trader.download.domain.security_master import ListedSecurity
from trader.download.infra.company_facts_reader import SQLiteCompanyEvidenceReader
from trader.download.infra.current_industry_publication import CurrentIndustryCache
from trader.download.infra.history_control_index import HistoryControlIndex
from trader.download.infra.history_snapshot_inspection import LoadPublishedHistorySnapshot
from trader.download.infra.history_snapshot_reader import HistorySnapshotReader
from trader.download.infra.reference_index import SQLiteReferenceIndex
from trader.infra.settings.data_paths import DataPaths
from trader.infra.sqlite_policy import SQLiteIoPolicy
from trader.recommendation.domain.candidate.filters import BoardForCode
from trader.recommendation.domain.market.models import Board
from trader.recommendation.domain.outcomes.prediction_target import ComparableCloseReturn
from trader.recommendation.domain.scoring.company import IsCompanyRiskEffective
from trader.recommendation.infra.normalization.quote import InferOnePriceLimit
from trader.training.application.terminal_holdout_execution import ResearchCancelledError
from trader.training.domain.evaluation.history_qualification import HistoryCoverage, HistoryDayQualification
from trader.training.domain.evaluation.study_inputs import StudyDay, StudySecurity

_SHANGHAI = ZoneInfo("Asia/Shanghai")
_LOOKBACK = 120
_BATCH = 512


@dataclass(frozen=True, slots=True)
class _Bar:
    status: BaoStockCellStatus
    point: HistoryTrainingPoint | None
    turnover: float | None
    comparable_close: float | None
    reconstructed: bool = False


def _bar(cell: PublishedHistoryCell) -> _Bar:
    raw, qfq = cell.unadjusted, cell.qfq
    if raw is None or qfq is None or cell.status not in ("complete", "supplier_marked_suspended"):
        return _Bar(cell.status, None, None, None)
    if qfq.reconstructed_from is not None:
        return _Bar(cell.status, None, None, None, reconstructed=True)
    close = qfq.close_price if raw.close_price and raw.close_price > 0 else None
    if cell.status == "supplier_marked_suspended":
        # A verified suspended valuation can settle a D25 horizon, never a feature.
        return _Bar(cell.status, None, None, close)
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
        if tomorrow is not None:
            raw = _return_pct(following.point.raw_preclose, (following.point.raw_close_price,), 1)
    if len(future) == 5:
        closes = tuple(bar.comparable_close if bar is not None else None for bar in future[1:])
        d25 = _return_pct(current.qfq_close_price, closes, 4)
    return _Labels(tomorrow, d25, suspended, raw)


def _listed(item: HistorySecurityIdentity | ListedSecurity, day: date) -> bool:
    return item.listed_on <= day and (item.delisted_on is None or day < item.delisted_on)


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
    """Read the frozen cohort and price sequence. All other sources are cut at local 15:00."""

    def __init__(
        self, root: Path, *, sqlite_policy: SQLiteIoPolicy, cancel_requested: Callable[[], bool],
        company_policy: CompanyEventPolicy | None = None,
    ) -> None:
        self._cancel_requested = cancel_requested
        self._check()
        paths = DataPaths(root)
        self._source = LoadPublishedHistorySnapshot(paths.history, sqlite_policy=sqlite_policy)
        self.calendar = self._source.calendar.open_dates
        self.snapshot_hash = self._source.snapshot.content_hash
        self.universe_size = len(self._source.universe.securities)
        self._positions = {day: index for index, day in enumerate(self.calendar)}
        self._observed: dict[date, HistoryDayQualification] = {}
        self._reader = HistorySnapshotReader(paths.history, sqlite_policy=sqlite_policy)
        self._control = HistoryControlIndex(paths.history / "catalog.sqlite3", sqlite_policy=sqlite_policy)
        self._references = SQLiteReferenceIndex(self._control.reference_path(), sqlite_policy=sqlite_policy)
        self._industries = CurrentIndustryCache(paths.reference / "industry.sqlite3", sqlite_policy=sqlite_policy)
        self._policy = company_policy
        self._companies = SQLiteCompanyEvidenceReader(
            paths.company, event_policy=company_policy, sqlite_policy=sqlite_policy,
        ) if company_policy is not None else None
        self._company_hash = self._companies.publication_identity(
            cancel_requested=self._cancel_requested,
        ) if self._companies is not None else ""
        self._company_issue: str | None = None

    def _check(self) -> None:
        if self._cancel_requested():
            raise ResearchCancelledError("research_cancelled")

    def _check_source(self) -> None:
        self._check()
        if self._control.publication_identity() != self.snapshot_hash:
            raise ValueError("study_price_publication_changed")
        if self._companies is not None and self._company_issue is None and (
            self._companies.publication_identity(cancel_requested=self._cancel_requested) != self._company_hash
        ):
            if self._observed:
                raise ValueError("study_company_publication_changed")
            self._company_issue = "study_company_publication_changed"

    def _read_prices(self, day: date) -> dict[str, _Bar]:
        prices: dict[str, _Bar] = {}
        # The verified reader fetches at most 512 codes per SQLite cursor batch for this session.
        with closing(self._reader.iter_published_range_by_code(
            day, day, self._source.snapshot, check=self._check,
        )) as stream:
            for cell in stream:
                if cell.trade_date != day or cell.code in prices:
                    raise ValueError("study_price_identity_invalid")
                prices[cell.code] = _bar(cell)
        return prices

    def _company_inputs(
        self, securities: tuple[HistorySecurityIdentity, ...], anchor: datetime,
    ) -> dict[str, _Company]:
        if not self._company_hash or self._companies is None or self._policy is None:
            return {}
        result: dict[str, _Company] = {}
        for offset in range(0, len(securities), _BATCH):
            self._check()
            codes = tuple(item.code for item in securities[offset:offset + _BATCH])
            seen: dict[str, CompanyFacts] = {}

            def capture(facts: CompanyFacts) -> None:
                seen[facts.code] = facts

            self._companies.visit(codes, capture, cancel_requested=self._cancel_requested)
            financial = {
                item.observation.financial.code: item
                for item in self._companies.read_financial_scoring_observations(
                    codes, as_of=anchor, cancel_requested=self._cancel_requested,
                )
            }
            for code in codes:
                result[code] = _company(seen.get(code), financial.get(code), anchor, self._policy)
        return result

    def days(self, dates: tuple[date, ...], *, lookback: int = _LOOKBACK) -> Iterator[StudyDay]:
        if type(lookback) is not int or lookback not in (_LOOKBACK, 251):
            raise ValueError("study_history_lookback_invalid")
        if dates != tuple(sorted(set(dates))) or any(day not in self._positions for day in dates):
            raise ValueError("study_history_dates_invalid")
        window: dict[int, dict[str, _Bar]] = {}
        try:
            for day in dates:
                self._check_source()
                index = self._positions[day]
                start, stop = max(0, index - lookback), min(len(self.calendar), index + 6)
                for expired in tuple(window):
                    if expired < start:
                        del window[expired]
                for position in range(start, stop):
                    if position not in window:
                        window[position] = self._read_prices(self.calendar[position])
                history = tuple(window[position] for position in range(start, index + 1))
                future = tuple(window[position] for position in range(index + 1, stop))
                self._check_source()
                result = self._day(index, history, future)
                self._check_source()
                if result.qualification.company_issue != self._company_issue:
                    # A concurrent publication invalidated the first, still unconsumed observation.
                    # Rebuild from verified prices only and keep company inputs disabled for this entire scan.
                    result = self._day(index, history, future)
                if self._observed.setdefault(day, result.qualification) != result.qualification:
                    raise ValueError("study_daily_evidence_changed")
                yield result
                del result, history, future
        except InterruptedError as exc:
            if self._cancel_requested() and not isinstance(exc, ResearchCancelledError):
                raise ResearchCancelledError("research_cancelled") from exc
            raise

    def _day(
        self, index: int, history: tuple[dict[str, _Bar], ...], future: tuple[dict[str, _Bar], ...],
    ) -> StudyDay:
        day = self.calendar[index]
        anchor = datetime.combine(day, time(15), tzinfo=_SHANGHAI)
        reference = _reference(self._references.read_as_of(anchor), anchor)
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
                item, index, history, future, reference, industry_id, company, counts,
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
        return StudyDay(day, tuple(rows), qualification)

    def _security(
        self, item: HistorySecurityIdentity, index: int,
        history: tuple[dict[str, _Bar], ...], future: tuple[dict[str, _Bar], ...],
        reference: _Reference, industry: str | None, company: _Company, counts: Counter[str],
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
        start = index + 1 - len(history)
        bars = tuple(
            prices.get(code) if position >= first else None for position, prices in enumerate(history, start=start)
        )
        points = tuple(bar.point if bar is not None else None for bar in bars)
        turnovers = tuple(bar.turnover if bar is not None else None for bar in bars)
        # The quote rule can reject a one-price bar. Board and age alone cannot prove the legal limit.
        current = bars[-1]
        counts[current.status if current is not None else "no_row"] += 1
        counts["reconstructed"] += current is not None and current.status == "complete" and current.reconstructed
        point = points[-1]
        counts["preclose_missing"] += point is not None and not point.raw_preclose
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
        )
