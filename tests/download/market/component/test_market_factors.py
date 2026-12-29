"""Isolated publication, cutoffs and damage detection for supplemental daily fields."""

from dataclasses import replace
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from trader.download.infra.market_factors import FactorBatch, FactorRow, MarketFactors, ValidateFactorRow
from trader.infra.sqlite_connection import SQLiteSession, SQLiteTransaction
from trader.infra.sqlite_policy import SQLiteIoPolicy

_DAY = date(2026, 12, 28)
_OBSERVED = datetime(2026, 12, 29, 9, 15, 0, 123456, tzinfo=ZoneInfo("Asia/Shanghai"))
_POLICY = SQLiteIoPolicy(1, 1, 1, "TRUNCATE")
_ROWS = (FactorRow("000001", (9.5, -0.0, 200.0)), FactorRow("600001", (20.0, -5.0, 321.5)))
_DAILY = FactorBatch(_DAY, "daily", _OBSERVED, _ROWS)


def test_first_publication_is_per_day_and_source_and_receipts_obey_visibility(tmp_path: Path) -> None:
    path = tmp_path / "history" / "factors.sqlite3"
    factors = MarketFactors(path, sqlite_policy=_POLICY)
    assert not factors.has_batch(_DAY, "daily", as_of=_OBSERVED)
    assert factors.read(_DAY, "daily", as_of=_OBSERVED) is None
    assert not path.parent.exists()
    assert factors.publish(replace(_DAILY, rows=tuple(reversed(_ROWS))))
    assert not factors.publish(replace(_DAILY, rows=_ROWS[:1], observed_at=_OBSERVED + timedelta(seconds=1)))
    assert factors.has_batch(_DAY, "daily", as_of=_OBSERVED)
    assert factors.read(_DAY, "daily", as_of=_OBSERVED) == _DAILY
    for check in (factors.has_batch, factors.read):
        with pytest.raises(ValueError, match="v8_factor_not_visible"):
            check(_DAY, "daily", as_of=_OBSERVED - timedelta(microseconds=1))
    assert not factors.has_batch(_DAY, "daily_basic", as_of=_OBSERVED)
    basic = FactorRow("000001", (1.1, 1.0, -7.0, -3.0, 0.75, 4500.0))
    money = FactorRow("000001", (-125.0, 70.0, 0.0, 35.0))
    for source, row in (("daily_basic", basic), ("moneyflow", money)):
        batch = FactorBatch(_DAY, source, _OBSERVED, (row,))
        assert factors.publish(batch)
        assert factors.read(_DAY, source, as_of=_OBSERVED) == batch
    earlier = replace(_DAILY, trade_date=_DAY - timedelta(days=3))
    assert factors.publish(earlier)
    assert factors.read(earlier.trade_date, earlier.source, as_of=_OBSERVED) == earlier


@pytest.mark.parametrize(("first", "later"), [("tencent", "tushare"), ("tushare", "tencent")])
def test_daily_publication_keeps_the_original_provider(tmp_path: Path, first: str, later: str) -> None:
    factors = MarketFactors(tmp_path / "factors.sqlite3", sqlite_policy=_POLICY)
    original = replace(_DAILY, provider=first)
    assert factors.publish(original)
    assert not factors.publish(replace(_DAILY, provider=later, rows=_ROWS[:1]))
    assert factors.has_batch(_DAY, "daily", as_of=_OBSERVED)
    assert factors.read(_DAY, "daily", as_of=_OBSERVED) == original


@pytest.mark.parametrize(("source", "provider"), [
    ("daily_basic", "tencent"), ("moneyflow", "tencent"), ("daily", "other"),
])
def test_provider_must_be_supported_for_source(tmp_path: Path, source: str, provider: str) -> None:
    factors = MarketFactors(tmp_path / "factors.sqlite3", sqlite_policy=_POLICY)
    with pytest.raises(ValueError, match="v8_factor_provider_invalid"):
        factors.publish(replace(_DAILY, source=source, provider=provider))


@pytest.mark.parametrize(("statement", "reason"), [
    ("UPDATE daily SET pct_chg=-4 WHERE code='600001'", "v8_factor_hash_mismatch"),
    ("UPDATE factor_batch SET observed_at=observed_at-1", "v8_factor_hash_mismatch"),
    ("UPDATE factor_batch SET provider='tencent'", "v8_factor_hash_mismatch"),
    ("DELETE FROM daily WHERE code='000001'", "v8_factor_count_mismatch"),
    ("DELETE FROM factor_batch", "v8_factor_receipt_missing"),
])
def test_rejects_partial_or_modified_batch_on_read_and_publish(
    tmp_path: Path,
    statement: str,
    reason: str,
) -> None:
    path = tmp_path / "factors.sqlite3"
    factors = MarketFactors(path, sqlite_policy=_POLICY)
    assert factors.publish(_DAILY)
    with SQLiteSession(path, sqlite_policy=_POLICY) as connection, SQLiteTransaction(connection):
        connection.run(statement)
    assert factors.has_batch(_DAY, "daily", as_of=_OBSERVED) == (reason != "v8_factor_receipt_missing")
    with pytest.raises(ValueError, match=reason):
        factors.read(_DAY, "daily", as_of=_OBSERVED)
    with pytest.raises(ValueError, match=reason):
        factors.publish(_DAILY)


def test_unrecognized_schema_is_not_repaired(tmp_path: Path) -> None:
    path = tmp_path / "factors.sqlite3"
    with SQLiteSession(path, sqlite_policy=_POLICY) as connection, SQLiteTransaction(connection):
        connection.run("CREATE TABLE other(value TEXT)")
        connection.run("INSERT INTO other VALUES ('preserve')")
    original = path.read_bytes()
    factors = MarketFactors(path, sqlite_policy=_POLICY)
    with pytest.raises(ValueError, match="v8_factor_schema_unsupported"):
        factors.read(_DAY, "daily", as_of=_OBSERVED)
    with pytest.raises(ValueError, match="v8_factor_schema_unsupported"):
        factors.publish(_DAILY)
    assert original == path.read_bytes()


def test_invalid_batch_cannot_create_partial_database(tmp_path: Path) -> None:
    path = tmp_path / "factors.sqlite3"
    factors = MarketFactors(path, sqlite_policy=_POLICY)
    for invalid in (
        replace(_DAILY, observed_at=_OBSERVED.replace(tzinfo=None)),
        replace(_DAILY, observed_at=_OBSERVED - timedelta(days=1)),
        replace(_DAILY, rows=()),
        replace(_DAILY, rows=(_ROWS[0], _ROWS[0])),
        replace(_DAILY, rows=(_ROWS[0], FactorRow("600001", (1.0, float("nan"), 100.0)))),
    ):
        with pytest.raises(ValueError, match="v8_factor_"):
            factors.publish(invalid)
    assert not path.exists()


@pytest.mark.parametrize(("source", "values"), [
    ("other", (1.0,)),
    ("daily", (1.0, -100.0, 200.0)),
    ("daily", (1.0, True, 200.0)),
    ("daily_basic", (1.0, 2.0, 1.0, 1.0, 1.0, 0.0)),
    ("moneyflow", (-1.0, -2.0, 3.0, 4.0)),
    ("moneyflow", (1.0, 2.0)),
])
def test_rejects_wrong_dimensions_and_invalid_ranges(source: str, values: tuple[float, ...]) -> None:
    with pytest.raises(ValueError, match="v8_factor_"):
        ValidateFactorRow(source, FactorRow("600001", values))
