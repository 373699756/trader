"""Published industry and price inputs for isolated two-strategy training jobs."""

from __future__ import annotations

import json
import math
from collections.abc import Generator
from dataclasses import replace
from datetime import date, datetime, time, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING

from pytest import MonkeyPatch

if TYPE_CHECKING:
    from scripts.download.history.history_write_benchmark import HistoryFixtureSupplier
    from trader.download.domain.baostock_daily import BaoStockDailyCell
    from trader.download.domain.history_revision import HistoryTrainingPoint
    from trader.infra.http_contracts import HttpRequest, HttpResponse
    from trader.infra.sqlite_policy import SQLiteIoPolicy


def BuildD25HistoryPoint(day: date, index: int, stock: int) -> HistoryTrainingPoint:
    from trader.download.domain.history_revision import HistoryTrainingPoint

    def price(position: int) -> float:
        phase = math.tau * (position + 5 * stock) / (32 + stock)
        return (20 + stock / 10) * math.exp(0.15 * math.sin(phase) + 0.0001 * position)

    # Multi-day trends last longer than the D25 window. The staggered phases
    # preserve positive and negative labels and rank variation in each split.
    preclose, close = price(index - 1), price(index)
    opening = preclose * 1.001
    high = max(opening, close) * 1.005
    low = min(opening, close) * 0.995
    volume = 1_000_000.0 + 100 * index + 1000 * stock
    amount = (opening + close) / 2 * volume
    return HistoryTrainingPoint(
        day, 0.9 * close, amount, 0.9 * opening, 0.9 * high, 0.9 * low, volume,
        raw_open=opening, raw_high=high, raw_low=low, raw_close_price=close, raw_preclose=preclose, raw_amount=amount,
    )


def _install_published_d25_history_prices(monkeypatch: MonkeyPatch) -> None:
    from scripts.download.history.history_write_benchmark import HistoryFixtureSupplier

    original = HistoryFixtureSupplier._varying_cell

    def varying_cell(supplier: HistoryFixtureSupplier, code: str, day: date) -> BaoStockDailyCell:
        cell = original(supplier, code, day)
        assert cell.unadjusted is not None and cell.qfq is not None
        point = BuildD25HistoryPoint(day, (day - date(2024, 1, 1)).days, int(code) - 600_000)
        assert point.raw_close_price is not None and point.raw_preclose is not None
        raw = replace(
            cell.unadjusted, open_price=point.raw_open, high_price=point.raw_high, low_price=point.raw_low,
            close_price=point.raw_close_price, volume=point.raw_volume, amount=point.raw_amount,
            preclose=point.raw_preclose, pct_change=(point.raw_close_price / point.raw_preclose - 1) * 100,
        )
        qfq = replace(
            cell.qfq, open_price=point.qfq_open, high_price=point.qfq_high, low_price=point.qfq_low,
            close_price=point.qfq_close_price, volume=point.raw_volume, amount=point.qfq_amount,
        )
        return replace(cell, unadjusted=raw, qfq=qfq)

    monkeypatch.setattr(HistoryFixtureSupplier, "_varying_cell", varying_cell)


def InstallTomorrowHistory(monkeypatch: MonkeyPatch, dates: tuple[date, ...], snapshot_hash: str) -> None:
    """Supply the event classes required by a benchmark fixture focused on D25 input and cache handling."""
    from trader.download.domain.history_revision import HistoryTrainingPoint, HistoryTrainingRow
    from trader.training.infra import selected_training
    from trader.training.infra.tomorrow.training import TomorrowHistoryReads

    codes = tuple(f"600{index:03d}" for index in range(1, 9))
    first = dates[0]

    def close(index: int, stock: int) -> float:
        return 106.0 if index % 4 == (1 if stock % 2 == 0 else 3) else 100.0

    def rows(selected: tuple[date, ...], reads: TomorrowHistoryReads) -> Generator[HistoryTrainingRow, None, None]:
        reads.scans += 1
        for day in selected:
            index = (day - first).days
            for stock, code in enumerate(codes):
                current = close(index, stock)
                opening = current * (0.94 if close(index + 1, stock) == 106 else 1.02)
                high, low = max(current, opening) + 1, min(current, opening) - 1
                reads.rows += 1
                yield HistoryTrainingRow(code, day, "main", None, HistoryTrainingPoint(
                    day, current, 20_000_000, opening, high, low, 10_000,
                    raw_open=opening, raw_high=high, raw_low=low, raw_close_price=current,
                    raw_preclose=close(index - 1, stock),
                ), "complete")

    def open_history(*_args: object, **_options: object) -> SimpleNamespace:
        reads = TomorrowHistoryReads()
        return SimpleNamespace(open_dates=dates, source_cutoff=dates[-1], universe_count=len(codes),
                               listing_intervals=tuple((code, first, None) for code in codes), snapshot_hash=snapshot_hash, reads=reads,
                               iter_training_rows=lambda selected: rows(selected, reads))

    monkeypatch.setattr(selected_training, "OpenTomorrowHistoryInput", open_history)


def PublishBenchmarkIndustry(history: Path, sqlite_policy: SQLiteIoPolicy) -> None:
    from urllib.parse import parse_qs, urlsplit
    from zoneinfo import ZoneInfo

    from trader.download.domain.security_master import ListedSecurity
    from trader.download.infra.cninfo_industry import CninfoIndustryClient
    from trader.download.infra.current_industry_publication import CurrentIndustryPublication
    from trader.download.infra.history_snapshot_inspection import LoadPublishedHistorySnapshot
    from trader.infra.http_contracts import HttpResponse
    from trader.infra.http_transport import RequestsHttpTransport

    now = datetime.now(ZoneInfo("Asia/Shanghai"))
    standard = "中国上市公司协会上市公司行业分类标准"
    published = LoadPublishedHistorySnapshot(history, sqlite_policy=sqlite_policy)
    universe = tuple(ListedSecurity(item.code, item.code, "main", date(2000, 1, 1), None, "fixture")
                     for item in published.universe.securities)

    def execute(request: HttpRequest) -> HttpResponse:
        parsed = urlsplit(request.url)
        if parsed.path.endswith("p_public0002"):
            rows = [{"SORTCODE": code, "PARENTCODE": parent, "SORTNAME": name, "F001V": None, "F002D": None,
                     "F003V": "008001", "F004V": standard}
                    for code, parent, name in (("0", "008", "中上协行业分类"), ("J", "0", "金融业"),
                                               ("J66", "J", "货币金融服务"), ("J661", "J66", "中央银行服务"))]
        else:
            code = parse_qs(parsed.query)["scode"][0]
            rows = [{"SECCODE": code, "SECNAME": "测试股份", "ORGNAME": "测试股份有限公司", "VARYDATE": "2024-09-30",
                     "F001V": "008001", "F002V": standard, "F003V": "J661", "F004V": "金融业", "F005V": None,
                     "F006V": "货币金融服务", "F007V": "中央银行服务", "F008C": "1"}]
        return HttpResponse(200, json.dumps({"resultcode": 200, "count": len(rows), "records": rows}, ensure_ascii=False).encode())

    with RequestsHttpTransport(execute_request=execute) as transport:
        CurrentIndustryPublication(
            history.parent / "metadata/industry.sqlite3", CninfoIndustryClient(
                transport, request_headers=lambda: (("Accept-Enckey", "fixture"),),
            ), sqlite_policy=sqlite_policy, clock=lambda: now,
        ).fetch(now, universe, (date(2024, 1, 1), now.date()))


def PrepareBenchmarkHistory(
    root: Path,
    monkeypatch: MonkeyPatch,
    sqlite_policy: SQLiteIoPolicy,
) -> Path:
    """Prepare matching industry, Tomorrow and D25 inputs for all scheduling candidates."""
    from scripts.training.samples.training_read_comparison import PrepareTrainingHistory
    from trader.download.domain.history_sync import MAX_HISTORY_DOWNLOAD_SESSIONS
    from trader.download.infra.history_snapshot_inspection import LoadPublishedHistorySnapshot
    from trader.training.infra import selected_training
    from trader.training.infra.training_settings import LoadD25TrainingSettings

    _install_published_d25_history_prices(monkeypatch)
    history = PrepareTrainingHistory(root, size=4, sessions=MAX_HISTORY_DOWNLOAD_SESSIONS, sqlite_policy=sqlite_policy)
    PublishBenchmarkIndustry(history, sqlite_policy)
    published = LoadPublishedHistorySnapshot(history, sqlite_policy=sqlite_policy)
    # Both the synthetic prices and the industry snapshot must already be available.
    training_time = max(
        datetime.now(timezone.utc),
        datetime.combine(published.calendar.open_dates[-1], time(8), tzinfo=timezone.utc),
    )
    monkeypatch.setattr("trader.bootstrap._utc_now", lambda: training_time)
    InstallTomorrowHistory(monkeypatch, published.calendar.open_dates, published.snapshot.content_hash)
    settings = LoadD25TrainingSettings(Path(__file__).resolve().parents[4], "v3")
    settings = replace(settings, fitting=replace(settings.fitting, minimum_industry_training_rows=10))
    monkeypatch.setattr(selected_training, "LoadD25TrainingSettings", lambda *_args: settings)
    # Exercise fit and reuse independently of the host pressure tests.
    monkeypatch.setattr("trader.training.infra.memory_admission.FittingMemoryCapacity", lambda _settings: 512 * 1024**2)
    return history
