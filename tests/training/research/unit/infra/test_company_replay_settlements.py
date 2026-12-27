"""Only mature formal records contribute to a settlement audit of an isolated copy."""

from __future__ import annotations

from dataclasses import replace
from datetime import date, datetime, timedelta
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pytest

from tests.helpers.download.published_history import PublishHistoryFixture
from tests.helpers.download.qfq import DailyPriceCell
from tests.helpers.shared.configuration import RuntimeSettingsFixture, SQLitePolicyFixture
from tests.helpers.training.research.baseline_freezes import BuildBaselineRecord, WriteBaselineFreeze
from tests.helpers.training.research.baseline_training import BaselineModelIdentity
from trader.download.domain.baostock_daily import BaoStockCalendar, BaoStockSourceVersions
from trader.download.domain.history_reference import HistoryStEvidence
from trader.download.domain.history_sync import HistorySupplierContext
from trader.download.domain.security_master import ListedSecurity
from trader.download.infra.reference_index import SQLiteReferenceIndex
from trader.recommendation.domain.outcomes.target_outcome import TargetOutcome
from trader.recommendation.domain.publication.models import Strategy
from trader.recommendation.infra.persistence.freeze_records import SQLiteFreezeRecords
from trader.recommendation.infra.settings.loading import LoadPredictionTargets
from trader.training.application.terminal_holdout_execution import ResearchCancelledError
from trader.training.domain.model_quality import ModelQuality
from trader.training.domain.probability_calibration import ProbabilityCalibration
from trader.training.entrypoints.research_evidence_projection import ProjectEvidenceResult
from trader.training.infra.research.baseline_freezes import BaselineFreezeReader
from trader.training.infra.research.company_replay_settlements import SettlementAuditReader

_AT = datetime(2026, 12, 25, 15, tzinfo=ZoneInfo("Asia/Shanghai"))
_DAY = _AT.date()
_BEFORE = _DAY - timedelta(days=1)
_NEXT = date(2026, 12, 28)
_QUALITY = ModelQuality(
    _AT - timedelta(days=10), date(2026, 12, 14), date(2026, 12, 11),
    ProbabilityCalibration("fitted", 1.0, 0.0, 1.0, 200, 40, 0.2, False),
    date(2026, 11, 10), date(2026, 12, 10), 200, 0.14, 0.16, True,
)


def _publish(root: Path) -> str:
    codes = ("600001", "600002", "600003", "600004")
    dates = (_BEFORE, _DAY)
    context = HistorySupplierContext(
        BaoStockCalendar(dates),
        tuple(ListedSecurity(code, "测试", "main", date(2012, 1, 1), None, "fixture") for code in codes),
        BaoStockSourceVersions("1", "3.10", ()),
        st_evidence=tuple(HistoryStEvidence(code, _DAY, "unknown") for code in codes),
    )
    cells = tuple(
        DailyPriceCell(code, day, price=99.99 if day == _BEFORE and code in codes[:2] else 100.0)
        for day in dates for code in codes if (code, day) != ("600003", _BEFORE)
    )
    return PublishHistoryFixture(root / "history", context, cells, _AT).content_hash


def _reader(root: Path) -> SettlementAuditReader:
    return SettlementAuditReader(root, sqlite_policy=SQLitePolicyFixture(), cancel_requested=lambda: False)


def test_mature_records_stay_settled_even_when_the_current_signal_price_differs(tmp_path: Path) -> None:
    identity = _publish(tmp_path)
    targets = LoadPredictionTargets(RuntimeSettingsFixture().strategy_config_path)
    WriteBaselineFreeze(
        tmp_path, "v1", Strategy.TOMORROW, _BEFORE, probabilities=(0.9, 0.8, 0.7, 0.6),
        outcomes=(TargetOutcome.HIT, TargetOutcome.PENDING, TargetOutcome.PENDING, TargetOutcome.PENDING),
        quality=_QUALITY,
    )
    originals = {path: path.read_bytes() for path in tmp_path.rglob("*.sqlite3")}
    audit = _reader(tmp_path).read((_BEFORE,), targets, evaluation_at=_AT)
    assert audit.source_identity == identity and audit.data_cutoff == _DAY
    assert audit.checked_freezes == 1 and len(audit.rejected) == 7
    assert ("v1", Strategy.D25, _BEFORE, "freeze_missing") in audit.rejected
    assert [(seat.code, seat.reason) for seat in audit.seats] == [
        ("600001", "settled"), ("600002", "raw_close_conflict"),
        ("600003", "raw_close_missing"), ("600004", "outcome_missing"),
    ]
    assert audit.seats[1].frozen_price == 100 and audit.seats[1].raw_close == 99.99
    assert audit.seats[2].raw_close is None
    report, status = ProjectEvidenceResult(audit, include_details=False)
    assert status == 1 and report["pending"] == 3 and report["seat_count"] == 4
    assert audit.seats[0].hit is True and audit.seats[0].close_return_pct is not None
    assert audit.seats[0].rank == 1 and audit.seats[0].target_probability == 0.9
    assert all(item.hit is None and item.close_return_pct is None for item in audit.seats[1:])
    assert all(seat.prediction_dates == () and seat.maturity_date is None for seat in audit.seats)
    assert all(seat.calendar_dates == (_DAY,) for seat in audit.seats)
    assert originals == {path: path.read_bytes() for path in tmp_path.rglob("*.sqlite3")}


def test_extended_calendar_never_overwrites_a_freeze_or_opens_immature_outcomes(tmp_path: Path) -> None:
    _publish(tmp_path)
    policy = SQLitePolicyFixture()
    targets = LoadPredictionTargets(RuntimeSettingsFixture().strategy_config_path)
    reference = SQLiteReferenceIndex(tmp_path / "metadata/company_st.sqlite3", sqlite_policy=policy)
    previous = reference.read()
    assert previous is not None
    reference.publish(replace(previous, open_dates=(_BEFORE, _DAY, _NEXT)), previous.st_evidence)
    for strategy in (Strategy.TOMORROW, Strategy.D25):
        WriteBaselineFreeze(
            tmp_path, "v1", strategy, _DAY, probabilities=(0.9,), outcomes=(TargetOutcome.PENDING,), quality=_QUALITY,
        )
    # Another profile has a conflicting saved next session. Its date must remain visible.
    record = BuildBaselineRecord(
        "v2", targets.for_profile("v2", Strategy.TOMORROW), _DAY,
        BaselineModelIdentity("v2", Strategy.TOMORROW), (0.9,), _QUALITY,
    )
    use = record.freeze.model_use
    assert use is not None
    wrong = _NEXT + timedelta(days=1)
    database = SQLiteFreezeRecords(tmp_path / "recommendation/v2/freeze.sqlite3", sqlite_policy=policy)
    database.initialize()
    database.commit(replace(record, freeze=replace(record.freeze, model_use=replace(use, prediction_dates=(wrong,)))))
    before_close = _AT + timedelta(days=3, microseconds=-1)
    with patch.object(BaselineFreezeReader, "read", side_effect=AssertionError("opened an unproven outcome")):
        result = _reader(tmp_path).read((_DAY,), targets, evaluation_at=before_close)
    tomorrow, d25, mismatch = result.seats
    assert tomorrow.reason == "not_mature" and tomorrow.calendar_dates == (_NEXT,)
    assert all(seat.hit is None and seat.close_return_pct is None for seat in result.seats)
    assert tomorrow.prediction_dates == () and tomorrow.maturity_date is None
    assert d25.reason == "calendar_missing" and d25.calendar_dates == ()
    assert mismatch.reason == "calendar_mismatch" and mismatch.maturity_date == wrong
    assert mismatch.prediction_dates == (wrong,) and mismatch.calendar_dates == (_NEXT,)
    mature = _reader(tmp_path).read((_DAY,), targets, evaluation_at=before_close + timedelta(microseconds=1))
    assert mature.seats[0].reason == "history_not_published"
    assert mature.seats[0].maturity_date is None


def test_cancelled_request_never_touches_the_copy(tmp_path: Path) -> None:
    targets = LoadPredictionTargets(RuntimeSettingsFixture().strategy_config_path)
    reader = SettlementAuditReader(tmp_path, sqlite_policy=SQLitePolicyFixture(), cancel_requested=lambda: True)
    with pytest.raises(ResearchCancelledError):
        reader.read((_DAY,), targets, evaluation_at=_AT)
    assert not tuple(tmp_path.iterdir())
