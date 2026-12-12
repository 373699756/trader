"""Offline dated study inputs over isolated, sealed monthly price fixtures."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import date, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from tests.helpers.download.company.company_score_ledger import BuildCompanyFacts
from tests.helpers.download.company.financial_admission import AdmissionObservation
from tests.helpers.download.company_resources import SQLiteCompanyFactsIndexFixture
from tests.helpers.download.configuration import CompanyEventPolicyFixture
from tests.helpers.download.published_history import PublishHistoryFixture
from tests.helpers.shared.configuration import SQLitePolicyFixture
from tests.helpers.shared.reference_fixtures import PreparedFixture
from tests.helpers.training.current_industry import CurrentIndustrySnapshotFixture
from trader.download.domain.baostock_daily import (
    BaoStockCalendar, BaoStockDailyCell, BaoStockDailySide, BaoStockSourceVersions,
)
from trader.download.domain.company_source_records import CompanyFinancialScoringObservation
from trader.download.domain.history_reference import HistoryStEvidence
from trader.download.domain.history_sync import HistorySupplierContext
from trader.download.domain.security_master import ListedSecurity
from trader.download.infra.current_industry_publication import CurrentIndustryCache
from trader.download.infra.history_control_index import HistoryControlIndex
from trader.download.infra.history_snapshot_inspection import HistorySnapshotInspectionError
from trader.download.infra.reference_index import SQLiteReferenceIndex
from trader.recommendation.domain.outcomes.prediction_target import PredictionTarget
from trader.recommendation.domain.publication.models import Strategy
from trader.training.application.terminal_holdout_execution import ResearchCancelledError
from trader.training.domain.evaluation.history_qualification import AggregateHistoryQualification
from trader.training.entrypoints.history_qualification_projection import ProjectHistoryQualification
from trader.infra.sqlite_publication import SqlitePublicationError
from trader.training.infra.research.study_history import StudyHistory, _company

_DATES = tuple(date(2026, 11, day) for day in (2, 3, 4, 5, 6, 9, 10, 11, 12))
_STOCK = ListedSecurity("600001", "测试股份", "main", date(2005, 2, 1), None, "fixture")


def _close(day: date) -> datetime:
    return datetime.combine(day, time(15), ZoneInfo("Asia/Shanghai"))


def _cell(
    day: date, close: float = 100.0, *, code: str = "600001", raw_close: float | None = None,
    locked: bool = False, reconstructed: date | None = None,
) -> BaoStockDailyCell:
    price = close if raw_close is None else raw_close
    spread = 0 if locked else 1
    raw = BaoStockDailySide(
        code, day, "unadjusted", price, price + spread, price - spread, price, 100.0, 10000.0,
        100.0, price - 100, 3.0, "trading",
    )
    adjusted = BaoStockDailySide(
        code, day, "qfq", close, close + spread, close - spread, close, 100.0, 10000.0,
        None, None, None, "trading", reconstructed,
    )
    return BaoStockDailyCell(code, day, "complete", raw, adjusted)


def _suspended(day: date) -> BaoStockDailyCell:
    row = _cell(day)
    assert row.unadjusted is not None and row.qfq is not None
    return BaoStockDailyCell(
        row.code, day, "supplier_marked_suspended",
        replace(row.unadjusted, volume=0, amount=0, trading_status="suspended"),
        replace(row.qfq, volume=0, amount=0, trading_status="suspended"),
    )


def _publish(
    root: Path, cells: tuple[BaoStockDailyCell, ...], *, securities: tuple[ListedSecurity, ...] = (_STOCK,),
    dates: tuple[date, ...] = _DATES,
) -> None:
    context = HistorySupplierContext(
        BaoStockCalendar(dates), securities, BaoStockSourceVersions("1", "3.10", ()),
        st_evidence=tuple(HistoryStEvidence(item.code, dates[0], "clear") for item in securities),
    )
    PublishHistoryFixture(root / "history", context, cells, _close(dates[-1]))


def _reader(root: Path) -> StudyHistory:
    return StudyHistory(
        root, sqlite_policy=SQLitePolicyFixture(), cancel_requested=lambda: False, company_policy=CompanyEventPolicyFixture(),
    )


def test_features_stop_at_anchor_and_target_dates_are_market_sessions(tmp_path: Path) -> None:
    cells = tuple(_cell(day, close) for day, close in zip(_DATES, (100, 100, 100, 106, 100, 102, 96, 110, 111), strict=True))
    _publish(tmp_path, (*cells[:2], _cell(_DATES[2], 105, raw_close=104), *cells[3:]))
    reader = _reader(tmp_path)
    assert reader.calendar == _DATES and len(reader.snapshot_hash) == 64 and reader.universe_size == 1
    first, tail = reader.days((_DATES[1], _DATES[-1]))
    row, = first.rows
    assert tuple(point.trade_date for point in row.history if point) == _DATES[:2]
    assert row.turnover_history_pct == (3.0, 3.0)
    assert row.limit_pct is None and row.limit_history_pct == ()
    assert row.eligible and row.tomorrow_return_pct == 5.0 and row.tomorrow_raw_return_pct == 4.0
    assert row.hit(PredictionTarget(Strategy.TOMORROW, 500)) is None
    assert row.hit(PredictionTarget(Strategy.TOMORROW, 400)) is True
    assert row.d25_return_pct == 1.0 and row.hit(PredictionTarget(Strategy.D25, 100)) is True
    assert tail.rows[0].tomorrow_return_pct is None and tail.rows[0].d25_return_pct is None
    assert tail.qualification.coverage.tomorrow_immature == tail.qualification.coverage.d25_immature == 1
    qualification = AggregateHistoryQualification((first.qualification, tail.qualification))
    projection = ProjectHistoryQualification(qualification)
    assert "historical_universe_not_proven" in qualification.failure_reasons
    assert projection["production_authority"] is projection["terminal_holdout_opened"] is False
    assert projection["same_day_reference_days"] == 0 and projection["point_in_time_parity"] is False
    assert "600001" not in json.dumps(projection)
    assert not (tmp_path / "company").exists()


def test_gaps_suspensions_and_reconstructed_closes_do_not_shift_the_window(tmp_path: Path) -> None:
    _publish(tmp_path, (
        _cell(_DATES[0]), _suspended(_DATES[1]), _cell(_DATES[2]), _cell(_DATES[4]),
        BaoStockDailyCell(_STOCK.code, _DATES[5], "tencent_inferred_suspended", None, None),
        _cell(_DATES[6], reconstructed=_DATES[7]), _cell(_DATES[7], 110, locked=True), _cell(_DATES[8]),
    ))
    days = tuple(_reader(tmp_path).days(_DATES))
    first = days[0].rows[0]
    assert first.confirmed_suspended and first.tomorrow_return_pct is None
    assert first.hit(PredictionTarget(Strategy.TOMORROW, 500)) is False and first.d25_return_pct is None
    assert days[2].rows[0].hit(PredictionTarget(Strategy.TOMORROW, 500)) is None
    assert days[4].rows[0].hit(PredictionTarget(Strategy.TOMORROW, 500)) is None
    assert not days[7].rows[0].eligible
    assert tuple(point is None for point in days[-1].rows[0].history) == (
        False, True, False, True, False, True, True, False, False,
    )
    totals = AggregateHistoryQualification(tuple(day.qualification for day in days)).totals
    assert totals.suspended == totals.no_row == totals.inferred_suspended == totals.reconstructed == 1
    assert totals.eligible == 4 and totals.one_price_limit == 1


def test_same_day_market_and_archive_populations_have_distinct_denominators(tmp_path: Path) -> None:
    stocks = (
        _STOCK, replace(_STOCK, code="600002"), replace(_STOCK, code="600003", listed_on=_DATES[2]),
        replace(_STOCK, code="600004", delisted_on=_DATES[1]), replace(_STOCK, code="600005"),
    )
    _publish(tmp_path, tuple(
        _cell(day, code=code) for day in _DATES for code in ("600001", "600002", "600004")
    ), securities=stocks)
    reference = SQLiteReferenceIndex(tmp_path / "metadata/company_st.sqlite3", sqlite_policy=SQLitePolicyFixture())
    for index in (0, 1):
        day = _DATES[index]
        extra = replace(_STOCK, code="600006")
        observed = PreparedFixture(
            _close(day) - timedelta(minutes=15), (_STOCK, replace(stocks[1], name="*ST测试"), extra), open_dates=_DATES,
        )
        evidence = (HistoryStEvidence(_STOCK.code, day, "unknown"), *observed.st_evidence[1:])
        reference.publish(replace(observed, st_evidence=evidence), evidence,
                          completion_clock=lambda: _close(day) + timedelta(seconds=index))
    first, second, third = _reader(tmp_path).days(_DATES[:3])
    counts = first.qualification.coverage
    assert (counts.listed, counts.official, counts.matched, counts.archive_only) == (4, 3, 2, 2)
    assert counts.st_excluded == counts.no_row == counts.not_yet_listed == counts.eligible == 1
    assert first.rows[0].eligible and not first.rows[1].eligible
    assert second.qualification.reference_hash is None and second.rows[1].eligible
    assert second.qualification.coverage.delisted == second.qualification.coverage.outside_listing == 1
    assert third.qualification.coverage.no_row == 2
    report = AggregateHistoryQualification((first.qualification, second.qualification, third.qualification))
    assert report.totals.official == 3 and report.totals.st_unknown > 0
    assert {"historical_universe_not_proven", "historical_universe_mismatch"} <= set(report.failure_reasons)
    projected = ProjectHistoryQualification(report)
    assert projected["same_day_reference_days"] == 1 and projected["missing_reference_days"] == 2


def test_only_timely_industry_and_formally_published_company_inputs_are_visible(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _publish(tmp_path, tuple(_cell(day) for day in _DATES))
    at = _close(_DATES[1])
    facts = BuildCompanyFacts(at=at)
    writer = SQLiteCompanyFactsIndexFixture(tmp_path / "company/company_published.sqlite3")
    writer.initialize()
    writer.publish((facts,), {}, None, at)
    industry = CurrentIndustrySnapshotFixture((_STOCK.code,), observed_at=at)
    monkeypatch.setattr(CurrentIndustryCache, "read_fresh_snapshot", lambda _self, _at: industry)
    first, second = _reader(tmp_path).days(_DATES[:2])
    assert first.qualification.coverage.company_after_cutoff == 1
    assert first.rows[0].company == () and first.rows[0].industry is None
    assert second.rows[0].industry == industry.members[0].reference.industry_id
    assert second.qualification.coverage.announcements_visible == 1
    assert dict(second.rows[0].company)["pledge_ratio_pct"] == 0
    assert "basic_eps" not in dict(second.rows[0].company)
    later = CompanyFinancialScoringObservation(AdmissionObservation(), at + timedelta(seconds=1))
    with pytest.raises(ValueError, match="study_financial_cutoff_mismatch"):
        _company(facts, later, at, CompanyEventPolicyFixture())
    available = _company(facts, replace(later, available_at=at), at, CompanyEventPolicyFixture())
    assert available.financial and dict(available.values)["book_value_per_share"] == 9.0


def test_long_history_is_bounded_and_dates_or_publication_changes_are_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    dates = tuple(day for i in range(380) if (day := date(2025, 1, 1) + timedelta(days=i)).weekday() < 5)
    _publish(tmp_path, tuple(_cell(day) for day in dates), dates=dates)
    reader = _reader(tmp_path)
    for lookback in (120, 251):
        day, = reader.days((dates[-1],), lookback=lookback)
        assert len(day.rows[0].history) == lookback + 1
    with pytest.raises(ValueError, match="study_history_lookback_invalid"):
        tuple(reader.days(dates, lookback=252))
    with pytest.raises(ValueError, match="study_history_dates_invalid"):
        tuple(reader.days((dates[-1], dates[0])))
    monkeypatch.setattr(HistoryControlIndex, "publication_identity", lambda _self: "f" * 64)
    with pytest.raises(ValueError, match="study_price_publication_changed"):
        tuple(reader.days(dates))


def test_failed_company_checksum_never_supplies_facts_or_changes_the_cohort_mid_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _publish(tmp_path, tuple(_cell(day) for day in _DATES))
    started = _reader(tmp_path)
    tuple(started.days(_DATES[:1]))
    attempts = []

    def invalid(*args: object) -> None:
        attempts.append(1)
        raise SqlitePublicationError("sqlite_publication_checksum_mismatch")

    monkeypatch.setattr(StudyHistory, "_company_inputs", invalid)
    first, second = _reader(tmp_path).days(_DATES[:2])
    assert len(attempts) == 1
    assert first.rows[0].company == () and second.rows[0].company == ()
    assert first.qualification.company_hash is second.qualification.company_hash is None
    report = AggregateHistoryQualification((first.qualification, second.qualification))
    assert "company_publication_checksum_mismatch" in report.failure_reasons
    with pytest.raises(SqlitePublicationError):
        tuple(started.days(_DATES[1:2]))


def test_concurrent_publication_rebuilds_only_a_still_unconsumed_date(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from trader.download.infra.company_facts_reader import SQLiteCompanyEvidenceReader

    _publish(tmp_path, tuple(_cell(day) for day in _DATES))
    observations = iter(("", "", "", "e" * 64))
    monkeypatch.setattr(SQLiteCompanyEvidenceReader, "publication_identity", lambda *args, **kwargs: next(observations))
    days = tuple(_reader(tmp_path).days(_DATES[:2]))
    assert all(day.qualification.company_issue == "study_company_publication_changed" for day in days)
    assert all(day.qualification.company_hash is None for day in days)

    observations = iter(("", "", "", "", "e" * 64))
    source = _reader(tmp_path).days(_DATES[:2])
    assert next(source).qualification.company_issue is None
    with pytest.raises(ValueError, match="study_company_publication_changed"):
        next(source)


def test_missing_archive_and_cancellation_do_not_create_any_files(tmp_path: Path) -> None:
    with pytest.raises(HistorySnapshotInspectionError, match="history_snapshot_unavailable"):
        _reader(tmp_path)
    with pytest.raises(ResearchCancelledError):
        StudyHistory(tmp_path, sqlite_policy=SQLitePolicyFixture(), cancel_requested=lambda: True)
    assert not tuple(tmp_path.iterdir())
