"""Verify a dated, issuer-wide pledge balance against a supplier snapshot."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, datetime, time
from decimal import ROUND_HALF_UP, Decimal
from zoneinfo import ZoneInfo

from trader.download.domain.company_announcement_numbers import ExtractCompanyAnnouncementNumbers
from trader.download.domain.company_evidence import CompanyDocument, CompanyRatio, EvidenceMarket
from trader.download.domain.company_ratio_evidence import CompanySharePercentage, HasCompanyRatioAssurance

_SHANGHAI = ZoneInfo("Asia/Shanghai")
_TITLE = re.compile(
    r"关于(?:本?公司)?(?:全体股东(?:所持(?:本?公司)?)?|全部A股)(?:股份|股票|股权)?质押"
    r"(?:情况(?:的?汇总)?|信息汇总|汇总(?:情况)?)的?公告$"
)
_REVISIONS = ("更正", "修订", "补正", "修正", "撤回", "撤销", "取消", "作废", "勘误", "更新", "补充说明", "补充公告")
_SHARES = r"(?:0|[1-9][0-9]{0,14}|[1-9][0-9]{0,2}(?:[,，][0-9]{3}){1,4})"
_STATEMENT = re.compile(
    r"(?:^|[。；：])根据中国证券登记结算有限责任公司(?:(?P<branch>上海|深圳|北京)分公司)?"
    r"(?:提供的证券质押登记数据|出具的《证券质押及司法冻结明细表》)[，,]"
    r"截至(?P<year>20[0-9]{2})年(?P<month>[0-9]{1,2})月(?P<day>[0-9]{1,2})日收盘(?:时)?[，,]"
    rf"本?公司全体股东累计质押股份(?:数量|总数)?(?:为)?(?P<pledged>{_SHARES})股[，,]"
    rf"本?公司总股本为(?P<total>{_SHARES})股[，,]其中[，,]?A股总股本为(?P<a_shares>{_SHARES})股[，,]"
    r"(?:上述)?质押股份占本?公司总股本的?(?:比例为)?(?P<ratio>[0-9]{1,3}(?:\.[0-9]{1,8})?)[%％]。"
)
_LIMITATIONS = (
    "不含", "不包括", "不包含", "未包含", "未包括", "未经", "未核实", "预计", "假设", "示例",
    "不准确", "有误", "不保证", "无法保证", "仅供参考", "估算", "模拟", "不代表", "无效", "错误",
)


@dataclass(frozen=True, slots=True)
class CompanyPledgeMeasurement:
    """Exact counts in shares, never recovered from a displayed percentage."""

    announcement_number: str
    pledged_shares: int
    total_shares: int
    a_shares: int

    @property
    def ratio_pct(self) -> Decimal:
        return CompanySharePercentage(self.pledged_shares, self.total_shares)


def IsCompanyPledgeSummaryNotice(title: str) -> bool:
    """Exclude individual shareholders, collateral contracts and release notices."""
    compact = "".join(title.split())
    return _TITLE.search(compact) is not None and not IsCompanyPledgeRevision(compact)


def IsCompanyPledgeRevision(title: str) -> bool:
    """A possible correction prevents reuse until the issuer version is resolved."""
    compact = "".join(title.split())
    return "质押" in compact and any(marker in compact for marker in _REVISIONS)


def IsCompanyPledgePublicationVisible(published: datetime, day: date, cutoff: datetime) -> bool:
    """A date-only notice is visible on the next day at the earliest."""
    if published.utcoffset() is None or cutoff.utcoffset() is None:
        return False
    published = published.astimezone(_SHANGHAI)
    cutoff = cutoff.astimezone(_SHANGHAI)
    return (datetime.combine(day, time(15), _SHANGHAI) <= published <= cutoff
            and (published.date() != cutoff.date() or published.time() != time.min))


def ConfirmCompanyPledgeSummary(
    document: CompanyDocument,
    observation: CompanyRatio,
    cutoff: datetime,
) -> CompanyPledgeMeasurement | None:
    """Require the same close, issuer, all-share balance and capital basis."""
    item = document.disclosure
    if (
        not IsCompanyPledgePublicationVisible(item.published_at, observation.day, cutoff)
        or not document.checked
        or document.terminal_failure
        or item.kind != "announcement"
        or item.source != "cninfo"
        or item.codes != (observation.code,)
        or not IsCompanyPledgeSummaryNotice(item.title)
        or isinstance(observation.ratio_pct, bool)
    ):
        return None
    identity = ExtractCompanyAnnouncementNumbers(document.text)
    if identity.own is None or identity.issuer_codes != item.codes:
        return None
    text = "".join(document.text.split())
    match = _STATEMENT.search(text)
    if match is None:
        return None
    heading = _TITLE.search("".join(item.title.split()))
    header = text[:min(1200, match.start())]
    if (
        heading is None
        or heading.group() not in header
        or not HasCompanyRatioAssurance(text, before=match.start())
        or any(marker in text for marker in (*_REVISIONS, *_LIMITATIONS))
    ):
        return None
    # Another capital or pledge figure may refer to a different scope or date.
    remainder = text[:match.start()] + text[match.end():]
    if "总股本" in remainder or re.search(r"[0-9](?:万|亿)?(?:股(?!票|东|份有限公司)|[%％])", remainder):
        return None
    branch = match["branch"]
    if branch and {"上海": "sse", "深圳": "szse", "北京": "bse"}[branch] != EvidenceMarket(observation.code):
        return None
    if (int(match["year"]), int(match["month"]), int(match["day"])) != (
        observation.day.year, observation.day.month, observation.day.day
    ):
        return None
    pledged, total, a_shares = (
        int(match[name].replace(",", "").replace("，", "")) for name in ("pledged", "total", "a_shares")
    )
    if not total or total != a_shares or pledged > total:
        return None
    disclosed = Decimal(match["ratio"])
    observed = Decimal(str(observation.ratio_pct))
    measurement = CompanyPledgeMeasurement(identity.own, pledged, total, a_shares)
    exact = measurement.ratio_pct
    if (
        exact.quantize(disclosed, rounding=ROUND_HALF_UP) != disclosed
        or exact.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP) != observed
        or pledged > 0 and (not observed or not disclosed)
    ):
        return None
    return measurement


__all__ = [
    "CompanyPledgeMeasurement",
    "ConfirmCompanyPledgeSummary",
    "IsCompanyPledgePublicationVisible",
    "IsCompanyPledgeRevision",
    "IsCompanyPledgeSummaryNotice",
]
