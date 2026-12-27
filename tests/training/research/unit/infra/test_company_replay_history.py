"""Replay settlement uses only the published window and never substitutes a later bar."""

from __future__ import annotations

from dataclasses import replace
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from tests.helpers.download.published_history import PublishHistoryFixture
from tests.helpers.download.qfq import DailyPriceCell
from tests.helpers.shared.configuration import SQLitePolicyFixture
from trader.download.domain.baostock_daily import BaoStockCalendar, BaoStockDailyCell, BaoStockSourceVersions
from trader.download.domain.history_reference import HistoryStEvidence
from trader.download.domain.history_sync import HistorySupplierContext
from trader.download.domain.security_master import ListedSecurity
from trader.recommendation.domain.outcomes.prediction_target import PredictionTarget
from trader.recommendation.domain.publication.models import Strategy
from trader.training.infra.research.company_replay_history import ReplayHistory

_DATES = tuple(date(2026, 12, day) for day in (18, 21, 22, 23, 24, 25))
_CODES = ("600001", "600002")
_AT = datetime(2026, 12, 25, 15, tzinfo=ZoneInfo("Asia/Shanghai"))
_TARGET = PredictionTarget(Strategy.D25, 100)


def _price(code: str, day: date, price: float) -> BaoStockDailyCell:
    cell = DailyPriceCell(code, day, price=price)
    raw, adjusted = cell.unadjusted, cell.qfq
    assert raw and adjusted
    if code == _CODES[0]:
        if day == _DATES[1]:
            return replace(cell, unadjusted=replace(raw, high_price=price, low_price=price, pct_change=-4.5))
        if day in (_DATES[2], _DATES[3]):
            return BaoStockDailyCell(
                code, day, "supplier_marked_suspended",
                replace(raw, close_price=price if day == _DATES[2] else None, volume=0, amount=0, trading_status="suspended"),
                replace(adjusted, volume=0, amount=0, trading_status="suspended"),
            )
        if day == _DATES[4]:
            return replace(cell, unadjusted=replace(raw, preclose=0))
        if day == _DATES[5]:
            return replace(cell, unadjusted=replace(raw, volume=0, amount=0), qfq=replace(adjusted, volume=0, amount=0))
        return cell
    if day == _DATES[0]:
        return replace(cell, unadjusted=replace(raw, high_price=price, low_price=price, pct_change=10))
    if day == _DATES[1]:
        return BaoStockDailyCell(code, day, "tencent_inferred_suspended", None, None)
    if day == _DATES[2]:
        return replace(cell, qfq=replace(adjusted, reconstructed_from=day))
    if day == _DATES[3]:
        return replace(cell, unadjusted=replace(raw, preclose=None, pct_change=None))
    if day == _DATES[4]:
        return replace(cell, unadjusted=replace(raw, high_price=price, low_price=price, pct_change=None))
    return cell


def _publish(root: Path, price: float = 10.0) -> str:
    stocks = tuple(ListedSecurity(code, "测试", "main", date(2012, 1, 1), None, "fixture") for code in _CODES)
    context = HistorySupplierContext(
        BaoStockCalendar(_DATES), stocks, BaoStockSourceVersions("1", "3.10", ()),
        st_evidence=tuple(HistoryStEvidence(code, _DATES[0], "unknown") for code in _CODES),
    )
    cells = tuple(
        _price(code, day, price) for day in _DATES for code in _CODES if (code, day) != (_CODES[1], _DATES[-1])
    )
    return PublishHistoryFixture(root / "history", context, cells, _AT).content_hash


def _reader(root: Path) -> ReplayHistory:
    return ReplayHistory(root, sqlite_policy=SQLitePolicyFixture(), check=lambda: None)


def test_prices_follow_the_original_members_and_keep_each_uncertain_observation(tmp_path: Path) -> None:
    identity = _publish(tmp_path)
    source = _reader(tmp_path)
    codes = (*_CODES, "600003")
    row = source.settlement(_DATES[0], _DATES[1:], codes, _TARGET, "blind", _AT)
    assert row["source_identity"] == identity
    assert row["signal_identity"] == "blind" and row["maturity_date"] == _DATES[-1].isoformat()
    paths = row["outcomes"]
    assert isinstance(paths, list)
    assert [path["code"] for path in paths] == list(codes)
    first, second, absent = paths
    assert first["entry"] == {
        "trade_date": "2026-12-18", "raw_close": 10, "qfq_close": 10, "suspended": False, "buy_blocked": False,
    }
    assert first["sessions"][0]["sell_blocked"] is True
    assert first["sessions"][1]["suspended"] is True and first["sessions"][1]["qfq_close"] == 10
    unpaired = first["sessions"][2]
    assert unpaired["suspended"] is True and unpaired["sell_blocked"] is True
    assert unpaired["raw_close"] is unpaired["qfq_close"] is unpaired["qfq_low"] is None
    zero_reference, zero_volume = first["sessions"][3:]
    assert zero_reference["raw_reference"] == 0 and zero_reference["suspended"] is False
    assert zero_volume["suspended"] is None and zero_volume["sell_blocked"] is True
    assert second["entry"]["buy_blocked"] is None
    inferred, rebuilt, regular, locked, missing = second["sessions"]
    assert inferred["suspended"] is inferred["qfq_close"] is None
    assert rebuilt["qfq_close"] is rebuilt["qfq_low"] is None and rebuilt["raw_close"] == 10
    assert regular["raw_reference"] is None and regular["sell_blocked"] is False
    assert locked["sell_blocked"] is None
    assert missing["trade_date"] == "2026-12-25" and missing["suspended"] is None
    assert absent["entry"]["raw_close"] is None and len(absent["sessions"]) == 5
    source.verify()


def test_unavailable_calendar_or_future_publication_blocks_price_access(tmp_path: Path) -> None:
    _publish(tmp_path)
    source = _reader(tmp_path)
    tomorrow = PredictionTarget(Strategy.TOMORROW, 500)
    with pytest.raises(ValueError, match="calendar"):
        source.settlement(_DATES[0], (_DATES[2],), _CODES, tomorrow, "blind", _AT)
    with pytest.raises(ValueError, match="not_mature"):
        source.settlement(_DATES[0], (_DATES[1],), _CODES, tomorrow, "blind", _AT - timedelta(seconds=1))
    row = source.settlement(_DATES[0], (_DATES[1],), _CODES, tomorrow, "blind", _AT)
    assert row["maturity_date"] == _DATES[1].isoformat()
    receipt = tmp_path / "history/prices_2026.sqlite3.sha256"
    receipt.write_bytes(receipt.read_bytes() + b" ")
    with pytest.raises(ValueError, match="history_changed"):
        source.verify()


def test_another_validly_sealed_price_year_cannot_replace_the_bound_publication(tmp_path: Path) -> None:
    other = tmp_path / "other"
    _publish(tmp_path)
    _publish(other, price=20.0)
    for suffix in ("", ".sha256"):
        name = f"prices_2026.sqlite3{suffix}"
        (other / "history" / name).replace(tmp_path / "history" / name)
    with pytest.raises(ValueError, match="prices_unavailable"):
        _reader(tmp_path).settlement(_DATES[0], _DATES[1:], _CODES, _TARGET, "blind", _AT)


def test_history_reference_cannot_follow_an_external_copy(tmp_path: Path) -> None:
    _publish(tmp_path)
    reference = tmp_path / "metadata/company_st.sqlite3"
    original = reference.rename(tmp_path / "original.sqlite3")
    reference.symlink_to(original)
    with pytest.raises(ValueError, match="unsafe"):
        _reader(tmp_path)
