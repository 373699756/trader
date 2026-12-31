"""Evidence-based review of the fixed low-price list, independent of scored signals."""

from __future__ import annotations

import math
from dataclasses import dataclass, replace
from datetime import date, datetime
from decimal import Decimal
from statistics import median
from typing import Literal

from trader.recommendation.domain.market.eligibility import HasStOrDelistingName, QuoteStReasons
from trader.recommendation.domain.market.models import MarketQuote
from trader.recommendation.domain.market.research import (
    FinancialReport,
    FinancialReportIsFresh,
    FinancialScoringObservationIsVisible,
    LongResearchPolicy,
    ProjectCompanyFinancialReport,
    ResearchComponentsFromObservation,
    ResearchObservation,
    SupplementsFormalReport,
)
from trader.recommendation.domain.publication.long_groups import LongFilingEvidence, LongWatchItemDefinition

_ISSUER_RISK = "已确认 ST、退市或其他排除风险"


@dataclass(frozen=True, slots=True)
class LongReview:
    status: Literal["pass", "pending", "fail"]
    reasons: tuple[str, ...]
    reviewed_on: date
    report_date: date | None = None
    close_date: date | None = None
    close_price: float | None = None
    tags: tuple[str, ...] = ()
    pe: float | None = None
    pb: float | None = None
    peer_industry: str | None = None
    peer_count: int = 0
    peer_pe: float | None = None
    peer_pb: float | None = None
    filing_verified_on: date | None = None

    @classmethod
    def unavailable(cls, reviewed_on: date, *, excluded: bool) -> LongReview:
        """Keep verified quote exclusions even when company evidence cannot be read."""
        reasons = ("复核资料暂不可用",)
        if excluded:
            return cls("fail", (_ISSUER_RISK, *reasons), reviewed_on)
        return cls("pending", reasons, reviewed_on)


@dataclass(frozen=True, slots=True)
class LongReviewInput:
    item: LongWatchItemDefinition
    observed_at: datetime
    observation: ResearchObservation | None
    close_date: date | None
    close_price: float | None
    issuer_checked: bool
    st_unknown: bool
    excluded: bool
    quote: MarketQuote | None


def HasLongQuoteExclusion(quote: MarketQuote) -> bool:
    """A verified issuer warning is independent of the availability of a usable price."""
    return bool(
        quote.is_blacklisted or quote.is_delisting_period_first_session
        or quote.has_major_regulatory_risk or QuoteStReasons(quote)
    )


def _visible(observation: ResearchObservation, at: datetime) -> bool:
    return all(stamp is None or stamp <= at for stamp in (observation.loaded_at, observation.snapshot_at))


def _report(
    code: str, observation: ResearchObservation, at: datetime, policy: LongResearchPolicy,
) -> FinancialReport | None:
    # A newer disclosure supersedes the old one, even when the new one has gaps.
    reports = observation.financial_history
    if observation.financial is not None:
        reports = (*reports, observation.financial)
    latest = max(
        (row for row in reports if row.published_at <= at and row.report_date <= at.date()),
        key=lambda row: (row.report_date, row.published_at),
        default=None,
    )
    if latest is None or not FinancialReportIsFresh(latest, at, maximum_age_days=policy.financial_max_age_days):
        return None
    source = observation.financial_scoring_observation
    if source is None or not FinancialScoringObservationIsVisible(observation, at):
        return latest
    financial = source.observation.financial
    supplement = ProjectCompanyFinancialReport(financial, at)
    if (
        financial.code != code or supplement is None
        or source.observation.observed_at < latest.published_at
        or not SupplementsFormalReport(latest, supplement)
    ):
        return latest
    return replace(
        latest,
        book_value_per_share=supplement.book_value_per_share,
        revenue_growth_pct=supplement.revenue_growth_pct,
    )


def _multiple(price: float, denominator: float | None, months: int = 12) -> float | None:
    if denominator is None or denominator <= 0 or not math.isfinite(denominator):
        return None
    ratio = float(Decimal(str(price)) * months / (Decimal(str(denominator)) * 12))
    return ratio if math.isfinite(ratio) and ratio > 0 else None


def _filing_value(label: str, known: float | None, supplied: float | None, missing: list[str]) -> float | None:
    if supplied is None:
        return known
    if known is None or known == supplied:
        return supplied
    missing.append(f"补充原件与已发布财报的{label}不一致")
    return None


def _filing_tags(filing: LongFilingEvidence) -> tuple[str, ...]:
    tags: list[str] = []
    if all(value is not None and value > 0 for value in (
        filing.quarter_revenue_growth_pct, filing.quarter_core_growth_pct,
        filing.prior_quarter_revenue_growth_pct, filing.prior_quarter_core_growth_pct,
    )):
        tags.append("增长延续")
    if (filing.cash_flow is not None and filing.previous_cash_flow is not None
            and filing.cash_flow > filing.previous_cash_flow):
        tags.append("经营现金流改善")
    if (filing.debt_ratio_pct is not None and filing.previous_debt_ratio_pct is not None
            and filing.debt_ratio_pct < filing.previous_debt_ratio_pct):
        tags.append("负债率下降")
    return tuple(tags)


def _review_risks(
    observation: ResearchObservation, at: datetime, policy: LongResearchPolicy, failed: list[str], missing: list[str],
) -> None:
    status = ResearchComponentsFromObservation(observation, at)
    if status.announcements == "known_risk":
        failed.append("存在仍生效的公司风险事件")
    elif status.announcements != "known_clear":
        missing.append("公告覆盖待核")
    if observation.source_errors and any(
        not error.startswith(("news:", "unlock:", "risk_coverage:")) for error in observation.source_errors
    ):
        missing.append("公司资料尚有未核实项")
    if (
        observation.pledge_checked_on is None or observation.pledge_checked_on > at.date()
        or observation.pledge_ratio_pct is None or not 0 <= observation.pledge_ratio_pct <= 100
    ):
        missing.append("质押比例待核")
    elif observation.pledge_ratio_pct >= policy.pledge_thresholds[0]:
        failed.append(f"质押 {observation.pledge_ratio_pct:g}% 达到 {policy.pledge_thresholds[0]:g}% 排除线")
    if observation.unlock_ratio_pct is None or not 0 <= observation.unlock_ratio_pct <= 100:
        missing.append("未来 180 天解禁待核")
    elif observation.unlock_ratio_pct >= policy.unlock_thresholds[0]:
        failed.append(f"未来 180 天解禁 {observation.unlock_ratio_pct:g}% 达到 {policy.unlock_thresholds[0]:g}% 排除线")


def EvaluateLongReview(inputs: LongReviewInput, policy: LongResearchPolicy) -> LongReview:
    """Confirmed failures take precedence over missing facts. No sorting or selection."""
    at, item = inputs.observed_at, inputs.item
    failed: list[str] = []
    missing: list[str] = []
    notes: list[str] = []
    quote = inputs.quote
    if inputs.excluded or HasStOrDelistingName(item.name) or (quote is not None and HasLongQuoteExclusion(quote)):
        failed.append(_ISSUER_RISK)
    elif not inputs.issuer_checked:
        missing.append("证券资格待核")
    if inputs.st_unknown:
        notes.append("曾 ST 未核实，保留标记")
    price = inputs.close_price
    if (inputs.close_date is None or inputs.close_date > at.date() or price is None
            or not math.isfinite(price) or price <= 0):
        price = None
        missing.append("缺最近已收盘交易日的未复权价")
    elif price > 20:
        failed.append(f"收盘价 {price:g} 元超过 20 元")

    observation = inputs.observation
    report = None
    if observation is None or not _visible(observation, at):
        missing.append("已发布公司资料待核")
    else:
        _review_risks(observation, at, policy, failed, missing)
        if not observation.financial_history_complete:
            missing.append("正式财报覆盖待核")
        report = _report(item.code, observation, at, policy)
    filing = item.filing
    pe = pb = None
    if report is None:
        filing = None
        missing.append("财报缺失或已过期")
    else:
        if filing is not None and (
            filing.report_date != report.report_date or filing.verified_at > at
            or filing.disclosed_at.date() < report.published_at.date() or filing.verified_at < report.published_at
        ):
            filing = None
            missing.append("补充凭据与当前报告期或核验时点不符")
        revenue = report.revenue_growth_pct
        bps = report.book_value_per_share
        if filing is not None:
            revenue = _filing_value("营收同比", revenue, filing.revenue_growth_pct, missing)
            bps = _filing_value("每股净资产", bps, filing.book_value_per_share, missing)
        for label, amount in (("累计归母", report.parent_net_profit), ("累计扣非", report.core_net_profit)):
            if amount is None or not math.isfinite(amount):
                missing.append(label + "利润待核")
            elif amount <= 0:
                failed.append(label + "利润未达正值")
        if filing is None or not filing.positive_bases_confirmed:
            missing.append("上年同期营收、归母及扣非的正基数待核")
        else:
            for label, growth in (
                ("营收", revenue), ("归母", report.net_profit_growth_pct), ("扣非", report.core_profit_growth_pct),
            ):
                if growth is None or not math.isfinite(growth):
                    missing.append(label + "同比待核")
                elif growth < 10:
                    failed.append(f"{label}同比 {growth:g}% 低于 10%")
        if filing is None:
            missing.append("缺单季利润、经营现金流及资产负债率原件核验值")
        else:
            for label, value in (
                ("单季归母", filing.quarter_parent_profit),
                ("单季扣非", filing.quarter_core_profit),
                ("累计经营现金流", filing.cash_flow),
            ):
                if value is None:
                    missing.append(label + "待核")
                elif value <= 0:
                    failed.append(label + "未达正值")
            if filing.debt_ratio_pct is None:
                missing.append("资产负债率待核")
            elif filing.debt_ratio_pct > 70:
                failed.append("资产负债率超过 70%")
        if price is not None:
            pe = _multiple(price, report.basic_eps, report.report_date.month)
            pb = _multiple(price, bps)
        for name, denominator, ratio, limit in (
            ("市盈率", report.basic_eps, pe, 25), ("市净率", bps, pb, 3),
        ):
            if denominator is None or not math.isfinite(denominator):
                missing.append(name + "分母待核")
            elif denominator <= 0:
                failed.append(name + "分母非正")
            elif price is not None and (ratio is None or ratio > limit):
                failed.append(f"{name}超出 {limit} 倍上限")
    if not failed and not missing:
        notes.insert(0, "盈利、增长、现金与负债、估值和风险均符合条件")
    return LongReview(
        status="fail" if failed else "pending" if missing else "pass",
        reasons=tuple((*failed, *missing, *notes)),
        reviewed_on=at.date(),
        report_date=report.report_date if report else None,
        close_date=inputs.close_date if price is not None else None,
        close_price=price,
        tags=_filing_tags(filing) if filing and not failed and not missing else (),
        pe=pe, pb=pb,
        filing_verified_on=filing.verified_at.date() if filing else None,
    )


def LongPeerMultiples(
    code: str, observation: ResearchObservation, observed_at: datetime, report_date: date,
    price: float, policy: LongResearchPolicy,
) -> tuple[float, float] | None:
    if not observation.financial_history_complete or not _visible(observation, observed_at):
        return None
    report = _report(code, observation, observed_at, policy)
    if report is None or report.report_date != report_date:
        return None
    pe = _multiple(price, report.basic_eps, report_date.month)
    pb = _multiple(price, report.book_value_per_share)
    return (pe, pb) if pe is not None and pb is not None else None


def WithPeerComparison(review: LongReview, industry: str, peers: tuple[tuple[float, float], ...]) -> LongReview:
    if review.status != "pass" or review.pe is None or review.pb is None or not peers:
        return review
    pe = median(pair[0] for pair in peers)
    pb = median(pair[1] for pair in peers)
    tags = review.tags
    if review.pe < pe and review.pb < pb:
        tags = (*tags, "估值低于同业")
    return replace(
        review, tags=tags, peer_industry=industry, peer_count=len(peers), peer_pe=pe, peer_pb=pb,
    )


__all__ = [
    "EvaluateLongReview",
    "HasLongQuoteExclusion",
    "LongPeerMultiples",
    "LongReview",
    "LongReviewInput",
    "WithPeerComparison",
]
