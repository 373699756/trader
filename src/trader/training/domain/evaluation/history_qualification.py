"""Coverage within a published cohort and independent historical market observations."""

from __future__ import annotations

from dataclasses import KW_ONLY, dataclass
from datetime import date


@dataclass(frozen=True, slots=True)
class HistoryCoverage:
    """Counts are security-days. Official counts only cover dates with a timely observation."""

    listed: int
    complete: int
    eligible: int
    _: KW_ONLY
    official: int = 0
    matched: int = 0
    history_only: int = 0
    identity_conflicts: int = 0
    not_yet_listed: int = 0
    delisted: int = 0
    outside_listing: int = 0
    st_unknown: int = 0
    st_excluded: int = 0
    suspended: int = 0
    inferred_suspended: int = 0
    raw_missing: int = 0
    qfq_missing: int = 0
    unknown_missing: int = 0
    no_row: int = 0
    reconstructed: int = 0
    preclose_missing: int = 0
    tencent_previous_close: int = 0
    one_price_limit: int = 0
    limit_available: int = 0
    industry_visible: int = 0
    financial_visible: int = 0
    announcements_visible: int = 0
    company_after_cutoff: int = 0
    tomorrow_priced: int = 0
    tomorrow_raw_comparable: int = 0
    tomorrow_suspended: int = 0
    tomorrow_immature: int = 0
    d25_priced: int = 0
    d25_immature: int = 0

    def __post_init__(self) -> None:
        counts = (
            self.listed, self.complete, self.eligible, self.official, self.matched, self.history_only,
            self.identity_conflicts, self.not_yet_listed, self.delisted, self.outside_listing,
            self.st_unknown, self.st_excluded, self.suspended, self.inferred_suspended, self.raw_missing,
            self.qfq_missing, self.unknown_missing, self.no_row, self.reconstructed, self.preclose_missing,
            self.tencent_previous_close, self.one_price_limit, self.limit_available, self.industry_visible, self.financial_visible,
            self.announcements_visible, self.company_after_cutoff, self.tomorrow_priced, self.tomorrow_raw_comparable,
            self.tomorrow_suspended, self.tomorrow_immature, self.d25_priced, self.d25_immature,
        )
        if (
            any(type(value) is not int or value < 0 for value in counts)
            or self.listed != (
                self.complete + self.suspended + self.inferred_suspended + self.raw_missing
                + self.qfq_missing + self.unknown_missing + self.no_row
            )
            or self.matched > self.official or self.matched + self.history_only > self.listed
            or self.identity_conflicts > self.matched or self.st_unknown + self.st_excluded > self.listed
            or self.eligible + self.reconstructed > self.complete
            or max(self.preclose_missing, self.one_price_limit) > self.complete
            or self.tencent_previous_close > self.preclose_missing
            or max(self.industry_visible, self.financial_visible, self.announcements_visible,
                   self.company_after_cutoff, self.limit_available) > self.listed
            or self.tomorrow_raw_comparable > self.tomorrow_priced
            or self.tomorrow_priced + self.tomorrow_suspended + self.tomorrow_immature > self.eligible
            or self.d25_priced + self.d25_immature > self.eligible
        ):
            raise ValueError("study_history_coverage_invalid")


@dataclass(frozen=True, slots=True)
class HistoryDayQualification:
    trade_date: date
    coverage: HistoryCoverage
    _: KW_ONLY
    reference_hash: str | None = None
    industry_hash: str | None = None
    company_hash: str | None = None
    industry_issue: str | None = None
    company_issue: str | None = None

    def __post_init__(self) -> None:
        for identity in (self.reference_hash, self.industry_hash, self.company_hash):
            if identity is not None and (len(identity) != 64 or any(c not in "0123456789abcdef" for c in identity)):
                raise ValueError("study_history_source_identity_invalid")
        counts = self.coverage
        if (
            self.reference_hash is None and (counts.official or counts.matched or counts.history_only)
            or self.reference_hash is not None and counts.matched + counts.history_only != counts.listed
            or self.industry_hash is None and counts.industry_visible
            or self.industry_hash is not None and self.industry_issue is not None
            or self.company_hash is None and (counts.financial_visible or counts.announcements_visible)
            or self.company_issue is not None and self.company_hash is not None
        ):
            raise ValueError("study_history_evidence_inconsistent")


@dataclass(frozen=True, slots=True)
class HistoryQualification:
    days: tuple[HistoryDayQualification, ...]
    totals: HistoryCoverage
    failure_reasons: tuple[str, ...]


def AggregateHistoryQualification(days: tuple[HistoryDayQualification, ...]) -> HistoryQualification:
    dates = tuple(day.trade_date for day in days)
    if dates != tuple(sorted(set(dates))):
        raise ValueError("study_history_dates_invalid")
    rows = tuple(day.coverage for day in days)
    totals = HistoryCoverage(
        listed=sum(row.listed for row in rows),
        complete=sum(row.complete for row in rows),
        eligible=sum(row.eligible for row in rows),
        official=sum(row.official for row in rows),
        matched=sum(row.matched for row in rows),
        history_only=sum(row.history_only for row in rows),
        identity_conflicts=sum(row.identity_conflicts for row in rows),
        not_yet_listed=sum(row.not_yet_listed for row in rows),
        delisted=sum(row.delisted for row in rows),
        outside_listing=sum(row.outside_listing for row in rows),
        st_unknown=sum(row.st_unknown for row in rows),
        st_excluded=sum(row.st_excluded for row in rows),
        suspended=sum(row.suspended for row in rows),
        inferred_suspended=sum(row.inferred_suspended for row in rows),
        raw_missing=sum(row.raw_missing for row in rows),
        qfq_missing=sum(row.qfq_missing for row in rows),
        unknown_missing=sum(row.unknown_missing for row in rows),
        no_row=sum(row.no_row for row in rows),
        reconstructed=sum(row.reconstructed for row in rows),
        preclose_missing=sum(row.preclose_missing for row in rows),
        tencent_previous_close=sum(row.tencent_previous_close for row in rows),
        one_price_limit=sum(row.one_price_limit for row in rows),
        limit_available=sum(row.limit_available for row in rows),
        industry_visible=sum(row.industry_visible for row in rows),
        financial_visible=sum(row.financial_visible for row in rows),
        announcements_visible=sum(row.announcements_visible for row in rows),
        company_after_cutoff=sum(row.company_after_cutoff for row in rows),
        tomorrow_priced=sum(row.tomorrow_priced for row in rows),
        tomorrow_raw_comparable=sum(row.tomorrow_raw_comparable for row in rows),
        tomorrow_suspended=sum(row.tomorrow_suspended for row in rows),
        tomorrow_immature=sum(row.tomorrow_immature for row in rows),
        d25_priced=sum(row.d25_priced for row in rows),
        d25_immature=sum(row.d25_immature for row in rows),
    )
    # Current daily publications do not retain the complete historical 15:00 decision inputs.
    reasons = ["intraday_anchor_not_proven", "historical_qfq_vintage_not_proven", "historical_limit_regime_not_proven"]
    reasons.extend(sorted({day.company_issue for day in days if day.company_issue is not None}))
    mismatch = totals.official != totals.matched or totals.history_only or totals.identity_conflicts
    if not days or mismatch or any(day.reference_hash is None or not day.coverage.official for day in days):
        reasons.append("historical_universe_not_proven")
    if mismatch:
        reasons.append("historical_universe_mismatch")
    if totals.st_unknown:
        reasons.append("historical_st_unverified")
    if totals.complete + totals.suspended < totals.listed or totals.reconstructed:
        reasons.append("historical_prices_incomplete")
    if totals.preclose_missing:
        reasons.append("historical_raw_preclose_incomplete")
    if totals.industry_visible < totals.listed:
        reasons.append("historical_industry_not_qualified")
    if totals.financial_visible < totals.listed:
        reasons.append("historical_financial_coverage_incomplete")
    if totals.announcements_visible < totals.listed:
        reasons.append("historical_announcement_coverage_incomplete")
    if totals.tomorrow_priced + totals.tomorrow_suspended < totals.eligible:
        reasons.append("tomorrow_labels_incomplete")
    if totals.d25_priced < totals.eligible:
        reasons.append("d25_labels_incomplete")
    return HistoryQualification(days, totals, tuple(reasons))
