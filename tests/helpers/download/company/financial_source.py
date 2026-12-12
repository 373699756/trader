"""Raw financial rows for supplier parsing and cross-page consistency tests."""

from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo


FINANCIAL_RECEIVED_AT = datetime(2026, 11, 16, 12, tzinfo=ZoneInfo("Asia/Shanghai"))


def FinancialSourceRow(**changes: object) -> dict[str, object]:
    return {
        "SECUCODE": "000912.SZ", "SECURITY_CODE": "000912", "REPORT_DATE": "2026-09-30 00:00:00",
        "REPORT_TYPE": "三季报", "NOTICE_DATE": "2026-10-27 09:12:34", "UPDATE_DATE": "2026-10-28 10:11:12",
        "CURRENCY": "CNY", "EPSJB": 0, "BPS": None, "TOTALOPERATEREVETZ": -9.55,
        "PARENTNETPROFITTZ": -8001.93, "KCFJCXSYJLRTZ": -328.78, "ROEJQ": -2.32,
        "PARENTNETPROFIT": -145278087.49, "KCFJCXSYJLR": -167418348.35, **changes,
    }


def FinancialSourcePayload(*rows: dict[str, object]) -> dict[str, object]:
    return {"code": 0, "success": True, "result": {"count": len(rows), "pages": 1, "data": list(rows)}}
