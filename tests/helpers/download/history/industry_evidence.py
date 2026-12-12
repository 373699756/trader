"""Bounded historical industry evidence with fixed disclosure and receipt times."""

from __future__ import annotations

from datetime import date, datetime
from zoneinfo import ZoneInfo

from trader.download.domain.security_master import ListedSecurity
from trader.download.domain.industry_evidence import OfficialIndustryEvidence


INDUSTRY_RECEIVED_AT = datetime(2026, 11, 6, 20, tzinfo=ZoneInfo("Asia/Shanghai"))
INDUSTRY_DATES = (date(2026, 1, 5), date(2026, 1, 6), date(2026, 1, 7))
INDUSTRY_SECURITY = ListedSecurity("600001", "测试股份", "main", date(2020, 1, 1), None, "fixture")


def IndustryEvidence(
    *,
    code: str = "600001",
    first: date = date(2026, 1, 1),
    end: date = date(2026, 2, 1),
    source: int = 1,
    category: str = "J66",
    name: str = "货币金融服务",
) -> OfficialIndustryEvidence:
    announcements = {
        1: "2e1b516684544cc7be7eab6f93f7dddc",
        2: "d9221cd5eb1448e5956f0e9d84ecba89",
    }
    return OfficialIndustryEvidence(
        code=code,
        source_url="https://sp.capco.org.cn:82/file/202609/gwfile/2026shangbangupiaodaima.pdf",
        document_sha256=f"{source:064x}",
        disclosed_on=date(2025, 12, 31),
        effective_from=first,
        effective_to=end,
        received_at=INDUSTRY_RECEIVED_AT,
        page=1,
        excerpt=f"{code} {category} {name}",
        native_category=category,
        native_name=name,
        announcement_url="https://www.capco.org.cn/dataFile/zsxfb/hyfl/hyfljg/" + announcements[source] + ".js",
        announcement_sha256=f"{source + 100:064x}",
    )
