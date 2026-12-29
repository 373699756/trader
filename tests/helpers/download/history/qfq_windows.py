from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from tests.helpers.download.qfq import DAYS, QFQ_CONFIGURATION, DailyPriceCell
from tests.helpers.shared.configuration import SQLitePolicyFixture
from tests.helpers.shared.reference_fixtures import PreparedFixture
from trader.download.application.progress_events import DownloadProgressEvent
from trader.download.application.update_qfq import UpdateQfqWindows
from trader.download.domain.baostock_daily import (
    BaoStockCalendar,
    BaoStockSourceVersions,
)
from trader.download.domain.history_sync import HistorySupplierContext
from trader.download.domain.prepared_reference import PreparedReference
from trader.download.domain.price_review import PriceReviewRequestBudgetPort
from trader.download.domain.published_history import (
    ProjectHistoryCell,
    PublishedHistoryWindow,
)
from trader.download.domain.qfq_window import QfqWindowIncompleteError
from trader.download.domain.security_master import ListedSecurity
from trader.download.infra.progress_projection import ProjectDownloadProgress
from trader.download.infra.qfq_sqlite import SQLiteQfqWindowCache
from trader.download.infra.terminal_progress import RenderProgress


def PlainFeedback(event: DownloadProgressEvent) -> str:
    # Existing behavior assertions ignore padding; separate terminal tests check exact cell positions.
    message = ProjectDownloadProgress(event)
    identity = "" if message.task is None else f"{message.task.owner}·{message.task.label} | {message.state} | "
    line = re.sub(r" +", " ", identity + RenderProgress(message))
    return re.sub(r" */ *", "/", re.sub(r"([（(]) +", r"\1", line))


SHANGHAI = ZoneInfo("Asia/Shanghai")

def DatabaseFingerprints(root: Path) -> dict[str, tuple[str, int]]:
    return {
        path.name: (hashlib.sha256(path.read_bytes()).hexdigest(), path.stat().st_mtime_ns)
        for path in root.iterdir()
        if path.is_file() and path.suffix == ".sqlite3"
    }


def QfqReference(codes: tuple[str, ...] = ("600001",)) -> PreparedReference:
    return PreparedFixture(
        datetime.combine(DAYS[-1], datetime.min.time(), tzinfo=SHANGHAI),
        tuple(ListedSecurity(code, "fixture", "main", DAYS[0], None, "fixture") for code in codes),
        open_dates=DAYS,
    )


@dataclass
class Supplier:
    days: tuple[date, ...] = DAYS[1:]
    codes: tuple[str, ...] = ("600001",)
    conflict: bool = False
    fail: bool = False
    requested_sessions: int = 251
    calls: list[tuple[str, tuple[date, ...]]] = field(default_factory=list)

    def load_qfq_context(self, as_of: date, sessions: int) -> HistorySupplierContext:
        assert sessions == self.requested_sessions
        return HistorySupplierContext(
            BaoStockCalendar(self.days),
            tuple(ListedSecurity(code, "fixture", "main", DAYS[0], None, "fixture") for code in self.codes),
            BaoStockSourceVersions("fixture", "3.11", ()),
        )

    def fetch_window(
        self, security: ListedSecurity, dates: tuple[date, ...], *, request_budget: PriceReviewRequestBudgetPort | None = None
    ) -> PublishedHistoryWindow:
        self.calls.append((security.code, dates))
        if self.fail:
            raise QfqWindowIncompleteError(dates, dates)
        cells = tuple(DailyPriceCell(security.code, day, price=11.0 if self.conflict else 10.0) for day in dates)
        return PublishedHistoryWindow(security.code, tuple(ProjectHistoryCell(cell) for cell in cells))


def QfqUpdater(tmp_path: Path, supplier: Supplier) -> UpdateQfqWindows:
    return UpdateQfqWindows(
        SQLiteQfqWindowCache((tmp_path) / "daily_window.sqlite3", "v2", sqlite_policy=SQLitePolicyFixture()),
        SQLiteQfqWindowCache((tmp_path) / "daily_window.sqlite3", "v3", sqlite_policy=SQLitePolicyFixture()),
        supplier,
        lambda: False,
        lambda _message: None,
        QFQ_CONFIGURATION,
    )


class IncompleteSupplier(Supplier):
    def fetch_window(
        self, security: ListedSecurity, dates: tuple[date, ...], *, request_budget: PriceReviewRequestBudgetPort | None = None
    ) -> PublishedHistoryWindow:
        window = super().fetch_window(security, dates, request_budget=request_budget)
        if security.code == "600001":
            raise QfqWindowIncompleteError(dates[:4], dates[:4])
        return window
