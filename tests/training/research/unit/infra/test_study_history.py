"""Offline dated study inputs over isolated, sealed monthly price fixtures."""

from __future__ import annotations

import json
from collections.abc import Callable, Sequence
from dataclasses import replace
from datetime import date, datetime, time, timedelta
from pathlib import Path
from unittest.mock import Mock
from zoneinfo import ZoneInfo

import numpy as np
import pytest

from tests.helpers.download.company.company_score_ledger import BuildCompanyFacts
from tests.helpers.download.company.financial_admission import AdmissionObservation
from tests.helpers.download.company_resources import SQLiteCompanyFactsIndexFixture
from tests.helpers.download.configuration import CompanyEventPolicyFixture
from tests.helpers.download.published_history import PublishHistoryFixture
from tests.helpers.shared.configuration import SQLitePolicyFixture
from tests.helpers.shared.reference_fixtures import PreparedFixture
from tests.helpers.training.current_industry import CurrentIndustrySnapshotFixture
from tests.training.study_settings import StudySettingsFixture
from trader.download.domain.baostock_daily import (
    BaoStockCalendar,
    BaoStockDailyCell,
    BaoStockDailySide,
    BaoStockSourceVersions,
)
from trader.download.domain.company_events import (
    CompanyEventStatus,
    CompanyRiskEvent,
    CompanyRiskType,
    CompanySeverityBasis,
    CompanySubject,
)
from trader.download.domain.company_source_records import CompanyFinancialScoringObservation
from trader.download.domain.current_industry import CurrentIndustrySnapshot
from trader.download.domain.history_reference import HistoryStEvidence
from trader.download.domain.history_sync import HistorySupplierContext
from trader.download.domain.security_master import ListedSecurity
from trader.download.infra.current_industry_publication import CurrentIndustryCache
from trader.download.infra.history_control_index import HistoryControlIndex
from trader.download.infra.history_snapshot_inspection import HistorySnapshotInspectionError
from trader.download.infra.reference_index import SQLiteReferenceIndex
from trader.infra.sqlite_connection import SQLiteSession
from trader.infra.sqlite_publication import SqlitePublicationError
from trader.recommendation.domain.outcomes.prediction_target import PredictionTarget
from trader.recommendation.domain.publication.models import Strategy
from trader.training.application.daily_study import DailyStudyReport, StudyExecution
from trader.training.application.terminal_holdout_execution import ResearchCancelledError
from trader.training.domain.evaluation.history_qualification import AggregateHistoryQualification
from trader.training.domain.evaluation.study_inputs import StudyHeatPasses
from trader.training.domain.evaluation.study_metrics import MeasureCandidate
from trader.training.domain.evaluation.study_schedule import StudyCandidate, StudySplit
from trader.training.domain.evaluation.study_selection import ObserveHeat
from trader.training.entrypoints.daily_study_projection import ProjectDailyStudy
from trader.training.entrypoints.history_qualification_projection import ProjectHistoryQualification
from trader.training.infra.memory_admission import TrainingMemoryBudget
from trader.training.infra.research.study_fit import StudyFitRunner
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


def _without_preclose(cell: BaoStockDailyCell) -> BaoStockDailyCell:
    assert cell.unadjusted is not None
    return replace(cell, unadjusted=replace(cell.unadjusted, preclose=None, pct_change=None))


def _record_sources(root: Path) -> None:
    path = root / "history/catalog.sqlite3"
    with SQLiteSession(path, sqlite_policy=SQLitePolicyFixture()) as connection:
        connection.run_many(
            "INSERT INTO price_source VALUES(?,?,?)",
            (("600001", 1, "tencent"), ("600001", 2, "baostock"), ("600002", 1, "baostock"),
             ("600003", 2, "tencent")),
        )
    HistoryControlIndex(path, sqlite_policy=SQLitePolicyFixture()).publish_file()


def test_tencent_uses_published_source_and_previous_session_raw_trade_for_signals_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    stocks = (_STOCK, replace(_STOCK, code="600002"), replace(_STOCK, code="600003"))
    friday, monday, tuesday, wednesday, thursday = _DATES[4:]
    cells = tuple(
        cell for stock in stocks for cell in (
            _cell(friday, 99, code=stock.code, raw_close=200),
            _without_preclose(_cell(monday, 100, code=stock.code, raw_close=218)),
            _without_preclose(_cell(tuesday, 105, code=stock.code, raw_close=110)),
            _cell(wednesday, 102, code=stock.code),
            _without_preclose(_cell(thursday, 102, code=stock.code, raw_close=112.2, locked=True)),
        )
    )
    _publish(tmp_path, cells, securities=stocks)
    _record_sources(tmp_path)
    reader = _reader(tmp_path)
    prices = Mock(wraps=reader._read_prices)
    monkeypatch.setattr(reader, "_read_prices", prices)
    dates = (monday, tuesday, thursday)
    precheck = tuple(reader.days(dates, lookback=0))
    assert [call.args[0] for call in prices.call_args_list] == [monday, friday, tuesday, thursday, wednesday]
    assert prices.call_args_list[1].kwargs["codes"] == frozenset({_STOCK.code})
    assert tuple(day.regime for day in precheck) == (1, -1, 0)
    full = tuple(reader.days(dates))
    assert tuple(day.regime for day in full) == tuple(day.regime for day in precheck)
    row, baostock, unknown = full[0].rows
    assert row.eligible and row.change_pct == 9 and not StudyHeatPasses(row, "B")
    assert not baostock.eligible and not unknown.eligible
    assert row.tomorrow_return_pct == 5 and row.tomorrow_raw_return_pct is None
    assert row.hit(PredictionTarget(Strategy.TOMORROW, 500)) is True
    prior = full[-1].rows[0].history[-2]
    assert prior is not None and prior.raw_preclose == 100
    assert full[-1].qualification.coverage.one_price_limit == 1
    totals = ProjectHistoryQualification(AggregateHistoryQualification(tuple(day.qualification for day in full)))["totals"]
    assert isinstance(totals, dict)
    assert totals["raw_preclose_missing"] == 9
    assert totals["tencent_previous_close_used"] == 3 and totals["preclose_unavailable"] == 6
    original = reader._read_prices(monday)[_STOCK.code].point
    assert original is not None and original.raw_preclose is None


def test_tencent_never_substitutes_a_carried_valuation_or_prelisting_close(tmp_path: Path) -> None:
    _publish(tmp_path, (
        _cell(_DATES[0]), _without_preclose(_cell(_DATES[1])), _suspended(_DATES[2]),
        _without_preclose(_cell(_DATES[3])), _without_preclose(_cell(_DATES[5])),
        BaoStockDailyCell(_STOCK.code, _DATES[6], "tencent_inferred_suspended", None, None),
        _without_preclose(_cell(_DATES[7])), _without_preclose(_cell(_DATES[8])),
    ), securities=(replace(_STOCK, listed_on=_DATES[1]),))
    _record_sources(tmp_path)
    reader = _reader(tmp_path)
    for lookback in (0, 1, 21, 60, 61, 120, 250, 251):
        days = tuple(reader.days(tuple(_DATES[i] for i in (1, 3, 5, 7, 8)), lookback=lookback))
        assert [day.rows[0].change_pct for day in days] == [None, None, None, None, 0]
        assert [day.qualification.coverage.tencent_previous_close for day in days] == [0, 0, 0, 0, 1]


def test_current_grouping_is_fixed_for_d25_only_and_does_not_create_historical_evidence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    other = replace(_STOCK, code="600002")
    _publish(tmp_path, tuple(_cell(day, code=code) for day in _DATES for code in (_STOCK.code, other.code)),
             securities=(_STOCK, other))
    now = _close(_DATES[-1]) + timedelta(days=1)
    current = CurrentIndustrySnapshotFixture((_STOCK.code,), observed_at=now)
    historical = CurrentIndustrySnapshotFixture(
        (other.code,), observed_at=_close(_DATES[-1]), sectors=(("C13", "农副食品加工业"),),
    )
    reads: list[datetime] = []

    def read(_cache: CurrentIndustryCache, at: datetime) -> CurrentIndustrySnapshot:
        reads.append(at)
        return current if at == now else historical

    monkeypatch.setattr(CurrentIndustryCache, "read_fresh_snapshot", read)
    reader = StudyHistory(
        tmp_path, sqlite_policy=SQLitePolicyFixture(), cancel_requested=lambda: False, current_industry_at=now,
    )
    days = tuple(reader.days((_DATES[0], _DATES[-1])))
    assert reads.count(now) == 1
    assert reader.industry_receipt is not None and reader.industry_receipt.missing == 1
    assert reader.industry_receipt.content_hash == current.project((_STOCK.code, other.code)).content_hash
    for day in days:
        assert tuple(row.industry for row in day.population(Strategy.D25)) == (
            current.members[0].reference.industry_id, None,
        )
    assert days[0].qualification.coverage.industry_visible == 0
    assert days[-1].qualification.coverage.industry_visible == 1
    assert days[-1].population(Strategy.TOMORROW)[1].industry == historical.members[0].reference.industry_id
    expired = StudyHistory(
        tmp_path, sqlite_policy=SQLitePolicyFixture(), cancel_requested=lambda: False,
        current_industry_at=now + timedelta(days=8),
    )
    assert expired.industry_receipt is not None and expired.industry_receipt.issue
    assert all(row.industry is None for row in next(expired.days((_DATES[-1],))).population(Strategy.D25))


def test_industry_publication_recheck_refuses_replacement_expiry_and_missing_evidence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _publish(tmp_path, tuple(_cell(day) for day in _DATES))
    now = _close(_DATES[-1])
    codes = (_STOCK.code, "600002")
    current = CurrentIndustrySnapshotFixture(codes, observed_at=now)
    read = Mock(return_value=current)
    monkeypatch.setattr(CurrentIndustryCache, "read_fresh_snapshot", read)
    reader = StudyHistory(
        tmp_path, sqlite_policy=SQLitePolicyFixture(), cancel_requested=lambda: False, current_industry_at=now,
    )
    later = now + timedelta(minutes=1)
    reader.check_industry_publication(later)
    with pytest.raises(ValueError, match="study_industry_publication_changed"):
        reader.check_industry_publication(current.refresh_after)
    for changed in (
        replace(current, publication_hash="a" * 64),
        CurrentIndustrySnapshotFixture(codes, observed_at=now, sectors=(("C13", "农副食品加工业"),)),
    ):
        read.return_value = changed
        with pytest.raises(ValueError, match="study_industry_publication_changed"):
            reader.check_industry_publication(later)
    read.side_effect = ValueError("current_industry_not_published")
    with pytest.raises(ValueError, match="study_industry_publication_changed"):
        reader.check_industry_publication(later)
    read.side_effect = RuntimeError("industry_query_cache_unavailable")
    with pytest.raises(ValueError, match="study_industry_publication_changed") as error:
        reader.check_industry_publication(later)
    assert error.value.__cause__ is read.side_effect


def test_regime_scan_reads_only_signal_dates_and_agrees_with_full_evaluation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _publish(tmp_path, tuple(_cell(day, close=99 if day == _DATES[0] else 101) for day in _DATES))
    reader = _reader(tmp_path)
    prices = Mock(wraps=reader._read_prices)
    monkeypatch.setattr(reader, "_read_prices", prices)
    dates = (_DATES[0], _DATES[3])
    precheck = tuple(reader.days(dates, lookback=0))
    assert [call.args[0] for call in prices.call_args_list] == list(dates)
    assert tuple(day.regime for day in precheck) == (-1, 1)
    assert all(day.rows[0].tomorrow_return_pct is None and day.rows[0].d25_return_pct is None for day in precheck)
    full = tuple(reader.days(dates))
    assert tuple(day.regime for day in full) == (-1, 1)
    assert full[0].rows[0].tomorrow_return_pct is not None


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


def test_zero_next_reference_blocks_tomorrow_only_and_does_not_change_signal_eligibility(tmp_path: Path) -> None:
    next_day = _cell(_DATES[1], 105)
    assert next_day.unadjusted is not None
    _publish(tmp_path, (
        _cell(_DATES[0]), replace(next_day, unadjusted=replace(next_day.unadjusted, preclose=0)),
        *(_cell(day, 101) for day in _DATES[2:6]),
    ))
    day, = _reader(tmp_path).days((_DATES[0],))
    row, = day.rows
    assert row.eligible and not row.confirmed_suspended
    assert row.hit(PredictionTarget(Strategy.TOMORROW, 500)) is None
    assert row.realized(Strategy.TOMORROW) is None and day.qualification.coverage.tomorrow_priced == 0
    assert row.hit(PredictionTarget(Strategy.D25, 100)) is True and row.realized(Strategy.D25) == 1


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


def test_adjacent_d25_histories_match_individual_reads_across_listing_and_signal_gaps(tmp_path: Path) -> None:
    other = replace(_STOCK, code="600002", listed_on=_DATES[2], delisted_on=_DATES[8])
    cells = (
        _cell(_DATES[0]), _suspended(_DATES[1]), _cell(_DATES[2], 102),
        _cell(_DATES[4], 103), BaoStockDailyCell(_STOCK.code, _DATES[5], "tencent_inferred_suspended", None, None),
        _cell(_DATES[6], 104), _without_preclose(_cell(_DATES[7], 105)), _cell(_DATES[8], 106),
        *(_cell(day, code=other.code) for day in _DATES[1:8]),
    )
    _publish(tmp_path, cells, securities=(_STOCK, other))
    _record_sources(tmp_path)
    reader = _reader(tmp_path)
    dates = _DATES[:6] + _DATES[7:]
    rolling = tuple(reader.days(dates, lookback=251))
    assert rolling == tuple(day for signal in dates for day in reader.days((signal,), lookback=251))
    assert rolling[2].rows[0].resumed
    assert rolling[2].rows[1].history[:2] == (None, None)
    assert rolling[2].rows[1].turnover_history_pct == (None, None, 3.0)
    assert len(rolling[-1].rows) == 1
    last = rolling[-1].rows[0]
    assert [position for position, _ in last.valuations] == [1, 3, 5]
    assert last.turnover_history_pct == (3.0, None, 3.0, None, 3.0, None, 3.0, 3.0, 3.0)
    assert last.history[-2] is not None and last.history[-2].raw_preclose == 104


def test_same_day_market_and_history_populations_have_distinct_denominators(tmp_path: Path) -> None:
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
    assert (counts.listed, counts.official, counts.matched, counts.history_only) == (4, 3, 2, 2)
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
    exclusions = ObserveHeat(second, PredictionTarget(Strategy.TOMORROW, 500), "B").company_exclusions
    assert exclusions is not None and exclusions.total.count == 0
    assert dict(second.rows[0].company)["pledge_ratio_pct"] == 0
    assert "basic_eps" not in dict(second.rows[0].company)
    later = CompanyFinancialScoringObservation(AdmissionObservation(), at + timedelta(seconds=1))
    with pytest.raises(ValueError, match="study_financial_cutoff_mismatch"):
        _company(facts, later, at, CompanyEventPolicyFixture())
    available = _company(facts, replace(later, available_at=at), at, CompanyEventPolicyFixture())
    assert available.financial and dict(available.values)["book_value_per_share"] == 9.0


def test_repeat_study_dates_keep_late_facts_separate_from_earlier_financial_receipts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _publish(tmp_path, tuple(_cell(day) for day in _DATES))
    at = _close(_DATES[2])
    writer = SQLiteCompanyFactsIndexFixture(tmp_path / "company/company_published.sqlite3")
    writer.initialize()
    writer.publish((BuildCompanyFacts(at=at),), {}, None, at)
    reader = _reader(tmp_path)
    company = reader._companies
    assert company is not None
    visit = Mock(wraps=company.visit)
    monkeypatch.setattr(company, "visit", visit)
    financial = CompanyFinancialScoringObservation(AdmissionObservation(), _close(_DATES[1]))
    original = company.read_financial_scoring_observations

    def scoring(
        codes: Sequence[str], *, as_of: datetime, cancel_requested: Callable[[], bool],
    ) -> tuple[CompanyFinancialScoringObservation, ...]:
        original(codes, as_of=as_of, cancel_requested=cancel_requested)
        return (financial,) if codes and as_of == financial.available_at else ()

    monkeypatch.setattr(company, "read_financial_scoring_observations", scoring)
    first, = reader.days(_DATES[:1])
    repeated, partial, visible = reader.days(_DATES[:3])
    assert first == repeated and first.qualification.coverage.company_after_cutoff == 1
    assert first.rows[0].company == ()
    assert partial.qualification.coverage.company_after_cutoff == 1
    assert dict(partial.rows[0].company)["book_value_per_share"] == 9.0
    assert "pledge_ratio_pct" not in dict(partial.rows[0].company)
    assert visible.qualification.coverage.company_after_cutoff == 0
    assert dict(visible.rows[0].company)["pledge_ratio_pct"] == 0
    assert visit.call_count == 3
    monkeypatch.setattr(
        "trader.download.infra.company_facts_reader.VerifySQLiteFile",
        Mock(side_effect=SqlitePublicationError("sqlite_publication_checksum_mismatch")),
    )
    with pytest.raises(SqlitePublicationError, match="sqlite_publication_checksum_mismatch"):
        tuple(reader.days(_DATES[:1]))


def test_announcements_from_a_locked_stock_do_not_prove_zero_eligible_exclusions(tmp_path: Path) -> None:
    stocks = (_STOCK, replace(_STOCK, code="600002"))
    _publish(tmp_path, (_cell(_DATES[0], 110, locked=True), _cell(_DATES[0], code="600002")), securities=stocks)
    at = _close(_DATES[0])
    writer = SQLiteCompanyFactsIndexFixture(tmp_path / "company/company_published.sqlite3")
    writer.initialize()
    writer.publish((BuildCompanyFacts(at=at),), {}, None, at)
    day, = _reader(tmp_path).days(_DATES[:1])
    coverage = day.qualification.coverage
    assert coverage.announcements_visible == coverage.eligible == coverage.one_price_limit == 1
    assert not day.rows[0].eligible and day.rows[1].eligible
    assert ObserveHeat(day, PredictionTarget(Strategy.TOMORROW, 500), "B").company_exclusions is None


def test_pre_heat_company_risks_keep_outcomes_separate_from_selected_stocks(tmp_path: Path) -> None:
    dates = tuple(day for i in range(34) if (day := date(2026, 9, 7) + timedelta(days=i)).weekday() < 5)[:24]
    stocks = (_STOCK, replace(_STOCK, code="600002"), replace(_STOCK, code="600003"))
    _publish(tmp_path, tuple(
        _cell(day, 105 if idx % 2 and stock.code != "600003" else 100, code=stock.code)
        for idx, day in enumerate(dates) for stock in stocks
    ), securities=stocks, dates=dates)
    at = _close(dates[-2])
    fraud = CompanyRiskEvent(
        "fraud", CompanyRiskType.FINANCIAL_FRAUD, 4, CompanySubject.ISSUER, CompanySeverityBasis.HARD,
        None, at, at, at, CompanyEventStatus.ONGOING, None, None, "财务造假", ("first",),
    )
    events = (
        fraud,
        replace(fraud, event_id="second-fraud", evidence_ids=("second",)),
        replace(fraud, event_id="delisting", risk_type=CompanyRiskType.FORCED_DELISTING, evidence_ids=("third",)),
    )
    writer = SQLiteCompanyFactsIndexFixture(tmp_path / "company/company_published.sqlite3")
    writer.initialize()
    writer.publish((replace(BuildCompanyFacts(at=at), risk_events=events),), dict.fromkeys(
        ("first", "second", "third"), "cninfo",
    ), None, at)
    reader = _reader(tmp_path)
    candidate = StudyCandidate("v2", PredictionTarget(Strategy.TOMORROW, 500), "lightgbm", 750, ())
    split = StudySplit(dates[:1], dates[1:2], dates[2:22], dates[22:])
    before, *evaluation = reader.days(dates[-3:])
    assert before.rows[0].eligible and not before.rows[0].company_exclusions
    assert ObserveHeat(before, candidate.target, "B").company_exclusions is None
    heat = tuple(ObserveHeat(day, candidate.target, "B") for day in evaluation)
    assert all(day.before.count == 2 for day in heat)
    assert evaluation[-1].qualification.coverage.announcements_visible == 0
    # Calibration includes the as-yet unaffected stock. Only the last two dates have exclusions.
    scores = np.array([1.0, 1.0, -1.0] * 20 + [1.0, -1.0] * 2)
    runner = StudyFitRunner(
        reader, TrainingMemoryBudget(1024**2), settings=StudySettingsFixture(),
        monotonic=lambda: 0, cpu_time=lambda: 0, fit=Mock(return_value=scores),
    )
    run = runner.run(candidate, (split,), 1024**2, lambda: None)
    assert run.unavailable is None
    assert all(day.eligible == ("600002", "600003") for day in run.forecasts)
    metrics = MeasureCandidate(candidate, run, candidate, None, (split,), dates, (0.002, 0.005, 0.01))
    assert all(day.selected.count == 2 and day.company_vetoes.count == 0 for day in metrics.days)
    report = DailyStudyReport(
        "heat", "a" * 64, "b" * 64, reader.snapshot_hash, "c" * 64, split.evaluation, 1024**2, 0,
        AggregateHistoryQualification(tuple(day.qualification for day in evaluation)), None, None,
        (StudyExecution(candidate, (split,), 1024**2, heat, None, metrics=metrics),), (), True, None,
    )
    output = json.dumps(ProjectDailyStudy(report))
    assert _STOCK.code not in output
    result = json.loads(output)["results"][0]
    expected = {"rows": 2, "hits": 1, "pending": 1, "mature_hit_rate": 1}
    for section in (result["heat"], result["metrics"]):
        assert section["pre_heat_company_exclusions"] == {
            **expected, "evidence_days": 2, "by_reason": {"financial_fraud": expected, "forced_delisting": expected},
        }
        first, second = (day["pre_heat_company_exclusions"] for day in section["daily"])
        assert first["hits"] == 1 and first["pending"] == 0
        assert second["pending"] == 1 and second["mature_hit_rate"] is None


def test_long_history_is_bounded_and_dates_or_publication_changes_are_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    dates = tuple(day for i in range(380) if (day := date(2025, 1, 1) + timedelta(days=i)).weekday() < 5)
    suspended = (dates[-252], dates[-3])
    _publish(tmp_path, tuple(_suspended(day) if day in suspended else _cell(day) for day in dates), dates=dates)
    reader = _reader(tmp_path)
    for lookback in (1, 21, 60, 61, 120, 250, 251):
        signal, = reader.days((dates[-1],), lookback=lookback)
        assert len(signal.rows[0].history) == lookback + 1
        if lookback == 251:
            first, second, last = reader.days(dates[-3:], lookback=lookback)
            assert last == signal
            assert [[i for i, _ in day.rows[0].valuations] for day in (first, second, last)] == [[2], [1, 250], [0, 249]]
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


def test_missing_history_and_cancellation_do_not_create_any_files(tmp_path: Path) -> None:
    with pytest.raises(HistorySnapshotInspectionError, match="history_snapshot_unavailable"):
        _reader(tmp_path)
    with pytest.raises(ResearchCancelledError):
        StudyHistory(tmp_path, sqlite_policy=SQLitePolicyFixture(), cancel_requested=lambda: True)
    assert not tuple(tmp_path.iterdir())
