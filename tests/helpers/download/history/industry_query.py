"""Industry query document and collected preparation progress."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import date, datetime
from zoneinfo import ZoneInfo

from trader.download.domain.history_sync import HistorySyncProgress
from trader.download.infra.industry_query_index import IndustrySourceDocument


QUERY_RECEIVED_AT = datetime(2026, 11, 6, 20, tzinfo=ZoneInfo("Asia/Shanghai"))
QUERY_FIRST_DATE = date(2020, 1, 1)
QUERY_LAST_DATE = date(2026, 11, 6)


@dataclass
class IndustryProgress:
    values: list[HistorySyncProgress] = field(default_factory=list)

    def publish(self, progress: HistorySyncProgress) -> None:
        self.values.append(progress)


def IndustryDocument(code: str = "600001", *, standard: str = "中国上市公司协会上市公司行业分类标准") -> IndustrySourceDocument:
    record = {
        "SECCODE": code, "SECNAME": "测试股份", "ORGNAME": "测试股份有限公司", "VARYDATE": "2024-09-30",
        "F001V": "008001", "F002V": standard, "F003V": "C243", "F004V": "制造业", "F005V": "造纸、印刷、文教",
        "F006V": "文教、工美、体育和娱乐用品制造业", "F007V": "工艺美术及礼仪用品制造", "F008C": "1",
    }
    content = json.dumps({"resultcode": 200, "count": 1, "records": [record]}, ensure_ascii=False).encode()
    return IndustrySourceDocument("cninfo:p_stock2110:" + code, QUERY_FIRST_DATE, QUERY_LAST_DATE, QUERY_RECEIVED_AT, content)
