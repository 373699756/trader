"""Validate individual unlock measurements from exact issuer notices."""

from __future__ import annotations

from datetime import date, datetime, time
from decimal import Decimal, ROUND_HALF_UP
import re
from zoneinfo import ZoneInfo

from trader.download.domain.company_announcement_numbers import ExtractCompanyAnnouncementNumbers
from trader.download.domain.company_evidence import CompanyDocument, CompanyRatio
from trader.download.domain.company_ratio_evidence import CompanySharePercentage, HasCompanyRatioAssurance

_SHANGHAI = ZoneInfo("Asia/Shanghai")
_NOTICE = re.compile(r"限售股(?:份)?(?:解除限售并)?上市流通的?(?:提示性)?公告(?:[（(]临?20[0-9]{2}-[0-9]{1,4}[）)])?$")
_REVISIONS = ("更正", "修订", "延期", "取消", "终止", "暂缓", "变更", "撤回", "撤销", "作废", "补充说明")
_SCHEDULE = re.compile(r"关于(?:本?公司)?(?:未来(?:180天|180日|六个月))?限售股(?:份)?(?:解禁|上市流通)安排的?公告$")
_VALUE_PREFIX = r"(?:为[:：]?|[:：])"
_DATE = re.compile(
    rf"本次(?:(?:股票|限售股(?:份)?|解除限售(?:的限制性股票|的?股份))的?)?上市流通日期?{_VALUE_PREFIX}"
    r"(?P<year>20[0-9]{2})年(?P<month>[0-9]{1,2})月(?P<day>[0-9]{1,2})日"
)
_SHARES = r"[1-9][0-9]{0,9}|[1-9][0-9]{0,2}(?:[,，][0-9]{3}){1,3}"
_LISTING_TOTAL = r"上市流通的限售股(?:份)?(?:总数|股数)"
_LISTING_COUNT = r"(?:上市流通的(?:(?:部分)?限售股(?:份)?|战略配售股份)|解除限售和上市流通的股份)数量"
_RESTRICTED_COUNT = r"解除限售的限制性股票数量"
_TOTAL_SHARES = re.compile(
    rf"本次(?:股票上市流通总数|{_LISTING_TOTAL}|{_LISTING_COUNT}|解除限售的?股份数量|{_RESTRICTED_COUNT})"
    rf"{_VALUE_PREFIX}(?P<shares>{_SHARES})股"
)
_RATIO = re.compile(
    rf"(?:本次(?:{_LISTING_COUNT}|{_LISTING_TOTAL}|{_RESTRICTED_COUNT})"
    rf"|可{_RESTRICTED_COUNT}|解除限售的?股份数量|持有公司限售股(?:份)?数量)"
    rf"{_VALUE_PREFIX}(?P<shares>{_SHARES})股[，,]"
    r"(?:股东数量为[0-9]+人[，,])?占(?:截至本公告披露之日|目前)?公司"
    r"(?:(?:目前|最新|发行后)?总股本(?:数)?|(?:目前)?(?:股本|股份)总数)(?:的)?(?:比例)?(?:为)?"
    r"(?P<percent>[0-9]{1,3}(?:\.[0-9]{1,8})?)[%％]"
)


def IsCompanyUnlockListingNotice(title: str) -> bool:
    """Select issuer listing announcements without expanding to opinion PDFs."""
    title = "".join(title.split())
    return _NOTICE.search(title) is not None and not any(marker in title for marker in _REVISIONS)


def IsCompanyUnlockListingRevision(title: str) -> bool:
    """Recognize later material that prevents automatic use of an earlier plan."""
    title = "".join(title.split())
    return ("上市流通" in title or "解禁" in title or "解除限售" in title) and any(marker in title for marker in _REVISIONS)


def IsCompanyUnlockScheduleNotice(title: str) -> bool:
    """Only an issuer-wide schedule can explicitly attest an empty future interval."""
    compact = "".join(title.split())
    return _SCHEDULE.search(compact) is not None and not any(marker in compact for marker in _REVISIONS)


def IsCompanyCapitalChangeNotice(title: str) -> bool:
    """Retain possible competing share plans without requiring every body."""
    compact = "".join(title.split())
    return IsCompanyUnlockListingRevision(compact) or any(word in compact for word in (
        "解禁", "限售", "上市流通", "股本", "增发", "发行股份", "发行股票", "配股", "转增", "转股", "激励", "注销",
    ))


def ConfirmCompanyUnlockListing(
    document: CompanyDocument,
    observations: tuple[CompanyRatio, ...],
    observed_at: datetime,
) -> CompanyRatio | None:
    """Confirm one known event and the issuer's stated total-capital ratio."""
    item = document.disclosure
    if (
        not document.checked or document.terminal_failure or item.kind != "announcement" or item.source != "cninfo"
        or observed_at.utcoffset() is None or item.published_at > observed_at or len(item.codes) != 1
        or not IsCompanyUnlockListingNotice(item.title)
    ):
        return None
    published = item.published_at.astimezone(_SHANGHAI)
    if published.date() == observed_at.astimezone(_SHANGHAI).date() and published.time() == time.min:
        # CNINFO midnight records can describe a disclosure day without a time.
        return None
    identity = ExtractCompanyAnnouncementNumbers(document.text)
    if identity.issuer_codes != item.codes or identity.own is None:
        return None
    code = item.codes[0]
    text = "".join(document.text.split())
    if not HasCompanyRatioAssurance(text):
        return None
    days: set[date] = set()
    for match in _DATE.finditer(text):
        try:
            days.add(date(int(match["year"]), int(match["month"]), int(match["day"])))
        except ValueError:
            return None
    if len(days) != 1:
        return None
    day = next(iter(days))
    if day < published.date():
        return None
    observed = tuple(row for row in observations if row.code == code and row.day == day)
    if len(observed) != 1 or observed[0].ratio_pct <= 0:
        return None
    totals = {_shares(match["shares"]) for match in _TOTAL_SHARES.finditer(text)}
    if len(totals) != 1:
        return None
    total = next(iter(totals))
    values = {Decimal(match["percent"]) for match in _RATIO.finditer(text) if _shares(match["shares"]) == total}
    if len(values) != 1:
        return None
    ratio = next(iter(values))
    if not 0 < ratio <= 100:
        return None
    observed_ratio = Decimal(str(observed[0].ratio_pct))
    if observed_ratio.quantize(ratio, rounding=ROUND_HALF_UP) != ratio:
        return None
    return CompanyRatio(code, day, float(ratio))


def _shares(text: str) -> int:
    return int(text.replace(",", "").replace("，", ""))


_NO_RELEASE = re.compile(
    r"(?:^|[。；：])自(20[0-9]{2})年([0-9]{1,2})月([0-9]{1,2})日起?至"
    r"(20[0-9]{2})年([0-9]{1,2})月([0-9]{1,2})日(?:止)?[，,]"
    r"本公司(?:不存在|无)限售股(?:份)?(?:上市流通|解禁)安排。"
)
_TABLE_VALUE = r"([1-9][0-9]{0,11}|[1-9][0-9]{0,2}(?:[,，][0-9]{3}){1,3})"
_COLUMN_UNIT = r"(?:（股）|\(股\))"
_CAPITAL_TABLE = re.compile(
    rf"(?:本次)?变动前{_COLUMN_UNIT}?\s+(?:本次)?变动数{_COLUMN_UNIT}?\s+(?:本次)?变动后{_COLUMN_UNIT}?\s+"
    rf"有限售条件的?(?:流通股|股份)\s+{_TABLE_VALUE}\s+[-－]{_TABLE_VALUE}\s+0\s+"
    rf"无限售条件的?(?:流通股|股份)\s+{_TABLE_VALUE}\s+[+＋]?{_TABLE_VALUE}\s+{_TABLE_VALUE}\s+"
    rf"(?:股份|股本)?(?:合计|总计)\s+{_TABLE_VALUE}\s+0\s+{_TABLE_VALUE}(?=\s|$)"
)


def _capital_table_in_shares(text: str, table: re.Match[str]) -> bool:
    """Accept only a unit adjacent to this table or on all three of its columns."""
    prefix = "".join(text[max(0, table.start() - 96):table.start()].split())
    unit = re.search(r"单位[:：]([^:：，,。；]{1,6}?)(?:(?:股份|股本)(?:类别|性质|类型)|项目)?$", prefix)
    if unit is not None:
        return unit[1] == "股"
    return re.match(
        rf"(?:本次)?变动前{_COLUMN_UNIT}\s+(?:本次)?变动数{_COLUMN_UNIT}\s+(?:本次)?变动后{_COLUMN_UNIT}",
        table.group(),
    ) is not None


def ConfirmCompanyUnlockWindow(
    document: CompanyDocument, observations: tuple[CompanyRatio, ...], cutoff: datetime, end: date,
) -> tuple[CompanyRatio, ...] | None:
    """Require an explicit empty window or a reconciliation of *all* outstanding restricted shares."""
    item = document.disclosure
    if (not document.checked or document.terminal_failure or item.kind != "announcement" or item.source != "cninfo"
        or len(item.codes) != 1 or cutoff.utcoffset() is None or item.published_at > cutoff or end < cutoff.date()
        or any(row.code != item.codes[0] or not cutoff.date() <= row.day <= end for row in observations)):
        return None
    text = "".join(document.text.split())
    if any(word in text for word in (*_REVISIONS, "假设", "预计", "尚需", "不包括", "不含", "如有变化")):
        return None
    if not observations:
        identity = ExtractCompanyAnnouncementNumbers(document.text)
        disclosed = item.published_at.astimezone(_SHANGHAI)
        statements = _NO_RELEASE.findall(text)
        if (not IsCompanyUnlockScheduleNotice(item.title) or identity.issuer_codes != item.codes or identity.own is None
            or disclosed.date() == cutoff.date() and disclosed.time() == time.min
            or not HasCompanyRatioAssurance(text) or len(statements) != 1):
            return None
        remainder = _NO_RELEASE.sub("", text)
        if re.search(r"(?:上市流通|解禁|解除限售)(?!安排的?公告)|[0-9]股", remainder):
            return None
        y1, m1, d1, y2, m2, d2 = map(int, statements[0])
        try:
            return () if date(y1, m1, d1) <= cutoff.date() and date(y2, m2, d2) >= end else None
        except ValueError:
            return None
    if len(observations) != 1 or re.search(
        r"(?:另有|另外|其他|其余|剩余|另行|下一批|下次|还有)[^。；]{0,70}(?:解禁|解除限售|上市流通)"
        r"|(?:解禁|解除限售|上市流通)[^。；]{0,30}(?:另行安排|另有安排|暂未确定)", text,
    ):
        return None
    event = ConfirmCompanyUnlockListing(document, observations, cutoff)
    tables = _CAPITAL_TABLE.finditer(document.text)
    table = next(tables, None)
    if event is None or table is None or next(tables, None) is not None or not _capital_table_in_shares(document.text, table):
        return None
    restricted, released, free, increase, after, total, final = map(_shares, table.groups())
    if (restricted != released or released != increase or restricted + free != total or after != final or final != total
        or {_shares(match["shares"]) for match in _TOTAL_SHARES.finditer(text)} != {released}):
        return None
    # Compare the actual denominator, not two identically rounded percentages.
    fraction = CompanySharePercentage(released, total)
    disclosed_ratios = {Decimal(match["percent"]) for match in _RATIO.finditer(text)}
    if (len(disclosed_ratios) != 1 or abs(fraction - Decimal(str(observations[0].ratio_pct))) > Decimal("0.00000001")):
        return None
    reported = next(iter(disclosed_ratios))
    if fraction.quantize(reported, rounding=ROUND_HALF_UP) != reported:
        return None
    return (CompanyRatio(event.code, event.day, float(fraction)),)


__all__ = [
    "ConfirmCompanyUnlockListing", "ConfirmCompanyUnlockWindow", "IsCompanyUnlockListingNotice",
    "IsCompanyUnlockListingRevision", "IsCompanyUnlockScheduleNotice", "IsCompanyCapitalChangeNotice",
]
