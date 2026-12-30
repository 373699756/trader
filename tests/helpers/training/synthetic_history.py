"""Isolated daily inputs shared by profile fitting, evaluation and execution tests."""

from __future__ import annotations

import math
from collections.abc import Collection, Iterator
from datetime import date, timedelta
from pathlib import Path
from types import SimpleNamespace

from tests.helpers.training.current_industry import CurrentIndustrySnapshotFixture
from trader.download.domain.baostock_daily import (
    BAOSTOCK_RESEARCH_IDENTITY,
    BaoStockAdjustment,
    BaoStockCalendar,
    BaoStockDailySide,
)
from trader.download.domain.history_revision import HistoryTrainingPoint, HistoryTrainingRow
from trader.download.domain.history_sync import MAX_HISTORY_DOWNLOAD_SESSIONS
from trader.download.infra.price_columns import PublishedTrainingFields
from trader.training.domain.daily_training_input import FrozenDailyInputDescriptor
from trader.training.infra.history.history_training_input import HistoryTrainingInputSnapshot

ROOT = Path(__file__).resolve().parents[3]


def FlatDailySide(code: str, day: date, adjustment: BaoStockAdjustment) -> BaoStockDailySide:
    raw = adjustment == "unadjusted"
    return BaoStockDailySide(
        code, day, adjustment, 10.0, 10.0, 10.0, 10.0, 100.0, 1000.0,
        10.0 if raw else None, 0.0 if raw else None, 0.01 if raw else None, "trading",
    )


def BuildHistoryPoint(day: date, position: int, stock: int) -> HistoryTrainingPoint:
    close = 20 * math.exp(position * 0.0001 + 0.10 * math.sin(position / (5 + stock)))
    return HistoryTrainingPoint(
        day, close, 1e8 + position * 2000 + stock * 100, close * 0.998, close * 1.01, close * 0.99, 1e6 + position * 30,
        raw_close_price=close,
    )


def BuildTrainingHistory(root: Path, *, sessions: int = MAX_HISTORY_DOWNLOAD_SESSIONS) -> SimpleNamespace:
    root.mkdir()
    dates = tuple(date(2018, 1, 1) + timedelta(days=i) for i in range(sessions))
    codes = tuple(f"60000{i}" for i in range(6))
    snapshot = HistoryTrainingInputSnapshot(
        "complete_manifest",
        "a" * 64,
        "b" * 64,
        BaoStockCalendar(dates).content_hash,
        dates[-1],
        dates[-2],
        BaoStockCalendar(dates),
        codes,
        "d" * 64,
        industry_snapshot=CurrentIndustrySnapshotFixture(codes),
    )
    descriptor = FrozenDailyInputDescriptor(
        manifest_hash=snapshot.snapshot_hash,
        source_identity=BAOSTOCK_RESEARCH_IDENTITY,
        source_cutoff=dates[-1],
        requested_sessions=len(dates),
        primary_key=("code", "trade_date"),
        fields=PublishedTrainingFields(),
        raw_qfq_layout="same_row",
        row_hash_algorithm="sha256",
        frozen=True,
    )

    def rows(allowed: Collection[date], progress: object = None) -> Iterator[HistoryTrainingRow]:
        for position, day in enumerate(dates):
            if day in allowed:
                for stock, code in enumerate(codes):
                    yield HistoryTrainingRow(
                        code, day, "main", "capco:J66货币金融服务", BuildHistoryPoint(day, position, stock), "complete"
                    )

    return SimpleNamespace(
        snapshot=snapshot,
        history_root=root,
        published_snapshot=SimpleNamespace(partitions=(object(), object())),
        describe_frozen_daily_input=lambda: descriptor,
        training_row_upper_bound=lambda allowed: len(allowed) * len(codes),
        has_industry_window=lambda *_args, **_kwargs: True,
        industry_sample_upper_bounds=lambda *_args: (("capco:J66货币金融服务", 100000),),
        iter_training_rows=rows,
    )
