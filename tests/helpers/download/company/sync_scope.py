"""One eligible issuer and a fixed cutoff shared by company synchronization scenarios."""

from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

from trader.download.domain.company_sync import CompanySyncRoundScope


SYNC_SCOPE = CompanySyncRoundScope(("600001",), datetime(2026, 11, 17, tzinfo=ZoneInfo("Asia/Shanghai")))
