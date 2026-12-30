"""Compare study history with the training sampler over one isolated price publication."""

from collections import deque
from dataclasses import replace
from datetime import date, datetime, time, timedelta
from pathlib import Path
from types import MappingProxyType
from zoneinfo import ZoneInfo

import pytest

from tests.helpers.download.published_history import PublishHistoryFixture
from tests.helpers.download.qfq import DailyPriceCell
from tests.helpers.shared.configuration import SQLitePolicyFixture
from trader.download.domain.baostock_daily import BaoStockCalendar, BaoStockDailyCell, BaoStockSourceVersions
from trader.download.domain.history_control import HistorySecurityIdentity, HistorySnapshot
from trader.download.domain.history_reference import HistoryStEvidence
from trader.download.domain.history_sync import HistorySupplierContext
from trader.download.domain.published_history import ProjectHistoryCell
from trader.download.domain.security_master import ListedSecurity
from trader.download.infra.history_snapshot_reader import HistorySnapshotReader
from trader.recommendation.domain.outcomes.prediction_target import PredictionTarget
from trader.recommendation.domain.publication.models import Strategy
from trader.training.domain.evaluation.study_inputs import StudyDay
from trader.training.domain.evaluation.study_schedule import StudyCandidate
from trader.training.domain.evaluation.study_selection import RankStudySignals, StudyRanking, StudySignal
from trader.training.infra.d25.contracts import StandardD25Profile
from trader.training.infra.history.aligned_training_rows import AlignTrainingRows
from trader.training.infra.research.study_features import BuildStudyPopulation
from trader.training.infra.research.study_history import StudyHistory, _align_prices, _bar
from trader.training.infra.sample_builder import _finalize_sample_day, _pending_sample

_DATES = tuple(day for i in range(370) if (day := date(2024, 1, 2) + timedelta(days=i)).weekday() < 5)[:260]
_SIGNAL = 254
_PRECEDING = _DATES[_SIGNAL - 61:_SIGNAL]
_TARGET = PredictionTarget(Strategy.D25, 100)
_V2 = StudyCandidate("v2", _TARGET, "lightgbm", 1000, ())
_CODES = ("600001", "600002", "600003")


def _cell(code: str, index: int) -> BaoStockDailyCell:
    day = _DATES[index]
    cell = DailyPriceCell(code, day, price=10 + index * (0.01 if code == "600001" else 0.02))
    if code == "600001" and index in (3, 4):
        return BaoStockDailyCell(code, day, "unknown_missing", None, None)
    if code == "600002" and index in (_SIGNAL - 1, _SIGNAL + 2):
        return BaoStockDailyCell(code, day, "tencent_inferred_suspended", None, None)
    if code == "600001" and index in (_SIGNAL - 1, _SIGNAL + 2):
        assert cell.unadjusted is not None and cell.qfq is not None
        return BaoStockDailyCell(
            code,
            day,
            "supplier_marked_suspended",
            replace(cell.unadjusted, volume=0, amount=0, trading_status="suspended"),
            replace(cell.qfq, volume=0, amount=0, trading_status="suspended"),
        )
    return cell


@pytest.fixture(scope="module")
def publication(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, HistorySnapshot, StudyHistory]:
    tmp_path = tmp_path_factory.mktemp("study_prices")
    stocks = tuple(
        ListedSecurity(code, "测试", "main", _DATES[240] if code == "600003" else date(2011, 1, 1), None, "fixture")
        for code in _CODES
    )
    context = HistorySupplierContext(
        BaoStockCalendar(_DATES),
        stocks,
        BaoStockSourceVersions("1", "3.10", ()),
        st_evidence=tuple(HistoryStEvidence(code, _DATES[-1], "unknown") for code in _CODES),
    )
    cells = tuple(
        _cell(stock.code, index) for index, day in enumerate(_DATES) for stock in stocks
        if day >= stock.listed_on and not (stock.code == "600002" and index == _SIGNAL - 2)
    )
    anchor = datetime.combine(_DATES[-1], time(15), ZoneInfo("Asia/Shanghai"))
    snapshot = PublishHistoryFixture(tmp_path / "history", context, cells, anchor)
    return tmp_path, snapshot, StudyHistory(tmp_path, sqlite_policy=SQLitePolicyFixture(), cancel_requested=lambda: False)


def _signal(source: StudyHistory) -> StudyDay:
    day, = source.days((_DATES[_SIGNAL],), lookback=251)
    return replace(day, d25_industries=MappingProxyType(dict.fromkeys(_CODES, "capco:C")))


def test_study_window_reads_only_codes_needing_a_prior_and_replays_all_171_gaps(
    publication: tuple[Path, HistorySnapshot, StudyHistory], monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = publication[2]
    stocks = {item.code: item for item in source._source.universe.securities}
    day = _DATES[172]
    queried = []
    # The first stock has 171 consecutive inferred suspensions before the missing window opener.
    # The second has a trade on the first day of the window. The third is not listed yet.
    first = {
        _CODES[0]: _bar(ProjectHistoryCell(BaoStockDailyCell(_CODES[0], day, "unknown_missing", None, None))),
        _CODES[1]: _bar(ProjectHistoryCell(_cell(_CODES[1], 172))),
    }

    def read(prior_day: date, *, codes: frozenset[str]):
        queried.append((prior_day, codes))
        cell = _cell(_CODES[0], 0) if prior_day == _DATES[0] else BaoStockDailyCell(
            _CODES[0], prior_day, "tencent_inferred_suspended", None, None,
        )
        return {_CODES[0]: _bar(ProjectHistoryCell(cell))}

    monkeypatch.setattr(source, "_read_prices", read)
    previous = source._window_prior(172, first, stocks)
    assert queried == [(date_, frozenset({_CODES[0]})) for date_ in reversed(_DATES[:172])]
    prior = previous[_CODES[0]].valuation
    assert prior is not None and prior.trade_date == _DATES[171]
    _align_prices(day, first, previous, stocks)
    valuation = first[_CODES[0]].valuation
    assert valuation is not None and valuation.trade_date == day
    assert valuation.close == 10 and first[_CODES[0]].point is None
    assert first[_CODES[1]].valuation is None


def test_listing_boundaries_one_sided_and_reconstructed_rows_break_price_carry() -> None:
    code = _CODES[0]
    first, second, third = _DATES[:3]
    stock = HistorySecurityIdentity(code, "测试", "main", first, None)
    prior = {code: _bar(ProjectHistoryCell(_cell(code, 0)))}
    missing = _bar(ProjectHistoryCell(BaoStockDailyCell(code, second, "unknown_missing", None, None)))
    for security in (replace(stock, listed_on=second), replace(stock, delisted_on=second)):
        prices = {code: missing}
        _align_prices(second, prices, prior, {code: security})
        assert prices[code].valuation is None
    raw = _cell(code, 1)
    assert raw.qfq is not None
    for blocked in (
        replace(raw, status="qfq_missing", qfq=None),
        replace(raw, status="unadjusted_missing", unadjusted=None),
        replace(raw, qfq=replace(raw.qfq, reconstructed_from=third)),
    ):
        prices = {code: _bar(ProjectHistoryCell(blocked))}
        _align_prices(second, prices, prior, {code: stock})
        assert prices[code].point is prices[code].valuation is prices[code].comparable_close is None
        next_day = {code: _bar(ProjectHistoryCell(BaoStockDailyCell(code, third, "unknown_missing", None, None)))}
        _align_prices(third, next_day, prices, {code: stock})
        assert next_day[code].valuation is None


def test_valuation_restores_model_windows_without_inventing_trades_or_labels(
    publication: tuple[Path, HistorySnapshot, StudyHistory],
) -> None:
    tmp_path, snapshot, source = publication
    signal = _signal(source)
    first, second, new = signal.rows
    assert first.resumed and not first.resumed_after_inferred and first.d25_return_pct is not None
    assert not second.resumed and second.resumed_after_inferred and second.d25_return_pct is None
    assert first.history[:2] == (None, None) and first.history[-2] is None
    assert second.history[-3:-1] == (None, None) and second.turnover_history_pct[-3:-1] == (None, None)
    assert [item.kind for _, item in first.valuations] == ["estimated", "estimated", "suspended"]
    assert [item.kind for _, item in second.valuations] == ["estimated", "estimated"]
    assert first.valuations[0][1].close == 10.02  # Last trade before the 252-day research input.
    assert new.listed_sessions == 15 and not new.valuations

    reader = HistorySnapshotReader(tmp_path / "history", sqlite_policy=SQLitePolicyFixture())
    dates = _DATES[:_SIGNAL + 1]
    rows = reader.iter_training_rows(snapshot, dates, _CODES[:2], industry_snapshot=None)
    aligned = tuple(AlignTrainingRows(rows, dates))
    profile = StandardD25Profile("v2")
    samples = []
    for stock in (first, second):
        history = tuple(row for row in aligned if row.code == stock.code)[-profile.history_sessions - 1:]
        points = deque(row.point for row in history if row.point is not None)
        assert len(points) == profile.history_sessions + 1
        assert tuple((p.trade_date, p.qfq_close_price, p.qfq_amount) for p in points) == tuple(
            (p.trade_date, p.qfq_close_price, p.qfq_amount)
            for p in stock.model_history()[-profile.history_sessions - 1:] if p is not None
        )
        sample = _pending_sample(replace(history[-1], industry="capco:C"), points, _SIGNAL, frozenset(dates), profile, None)
        assert sample is not None
        samples.append(sample)
    expected = _finalize_sample_day(samples, profile, _TARGET)
    population = BuildStudyPopulation(signal, _V2, _PRECEDING, lambda: None)
    for actual, reference in zip(population.rows[:2], expected, strict=True):
        assert actual.valuation_restored and actual.features == pytest.approx(reference.features)
    assert population.rows[2].short_listing and population.rows[2].features is None
    original = replace(signal, rows=tuple(replace(row, valuations=()) for row in signal.rows))
    assert all(item.features is None for item in BuildStudyPopulation(original, _V2, _PRECEDING, lambda: None).rows)

    gap, suspended = source.days(_DATES[_SIGNAL - 2:_SIGNAL])
    assert gap.qualification.coverage.no_row == 1
    assert not gap.rows[1].eligible and gap.rows[1].history[-1] is None
    assert suspended.qualification.coverage.suspended == suspended.qualification.coverage.inferred_suspended == 1
    assert not any(row.eligible or row.d25_return_pct is not None for row in suspended.rows[:2])


def test_model_history_is_isolated_from_future_outcomes_and_signal_only_models(
    publication: tuple[Path, HistorySnapshot, StudyHistory],
) -> None:
    _, _, source = publication
    day = _signal(source)
    for candidate in (
        StudyCandidate("v1", _TARGET, "logistic", 750, ()),
        StudyCandidate("v3", _TARGET, "lambdarank", 750, ()),
        StudyCandidate("v5", _TARGET, "sequence_audit", 61, ()),
        StudyCandidate("v5", PredictionTarget(Strategy.TOMORROW, 500), "sequence_audit", 61, ()),
    ):
        rows = BuildStudyPopulation(day, candidate, _PRECEDING, lambda: None).rows
        assert all(item.valuation_restored for item in rows[:2])
        assert rows[2].short_listing and rows[2].features is None
    tomorrow = StudyCandidate("v2", PredictionTarget(Strategy.TOMORROW, 500), "lightgbm", 1000, ())
    assert not any(item.valuation_restored for item in BuildStudyPopulation(day, tomorrow, _PRECEDING, lambda: None).rows)

    def compare(observation: StudyDay) -> tuple[tuple[tuple[float, ...] | None, ...], StudyRanking]:
        rows = BuildStudyPopulation(observation, _V2, _PRECEDING, lambda: None).rows
        signals = tuple(
            StudySignal(row.security.code, row.security.board, row.security.industry, 0, 0.5 + row.features[0], None)
            for row in rows if row.features is not None
        )
        return tuple(row.features for row in rows), RankStudySignals(_V2, signals)

    masked = replace(day, rows=(replace(day.rows[0], d25_return_pct=None), *day.rows[1:]))
    expected = compare(day)
    assert set(expected[1].selected) == set(_CODES[:2]) and compare(masked) == expected
