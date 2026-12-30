"""V9 independent windows, price alignment and sealed model round trips on synthetic bars."""

from dataclasses import replace
from datetime import date, datetime, time, timedelta
from math import sin
from pathlib import Path
from zoneinfo import ZoneInfo

import numpy as np
import pytest

from tests.helpers.download.published_history import PublishHistoryFixture
from tests.helpers.shared.configuration import SQLitePolicyFixture
from trader.download.domain.baostock_daily import (
    BaoStockCalendar,
    BaoStockDailyCell,
    BaoStockDailySide,
    BaoStockSourceVersions,
)
from trader.download.domain.history_reference import HistoryStEvidence
from trader.download.domain.history_sync import HistorySupplierContext
from trader.download.domain.security_master import ListedSecurity
from trader.infra.settings.data_paths import DataPaths
from trader.recommendation.domain.market.models import MarketQuote
from trader.recommendation.domain.outcomes.prediction_target import PredictionTarget
from trader.recommendation.domain.publication.models import Strategy
from trader.recommendation.infra.v6_sources import V6SourceReader
from trader.recommendation.infra.v9_board import V9Board
from trader.training.application.research_audit import ResearchDecisionAudit, ResearchPopulationAudit
from trader.training.domain.v9 import V9_FEATURES, V9Outcomes
from trader.training.infra.v9 import LoadV9, TrainV9
from trader.training.infra.v9_history import ReadV9History, ReadV9Samples, V9OnlineFeatures, _aligned_anchor

_DATES = tuple(date(2023, 1, 1) + timedelta(days=i) for i in range(615))
_CODES = ("600001", "600002", "600003", "600004")
_NOW = datetime.combine(_DATES[-1], time(17), ZoneInfo("Asia/Shanghai"))
_SIGNAL = _NOW + timedelta(days=1)


def _cell(index: int, stock: int) -> BaoStockDailyCell:
    code = _CODES[stock]
    day = _DATES[0] + timedelta(days=index)
    close = 20 + sin((index + stock) / (3 + stock))
    previous = 20 + sin((index - 1 + stock) / (3 + stock))
    low = close * (0.9 if (index + 5 * stock) % 19 == 0 else 0.995)
    volume = 10000 + stock * 100 + index
    common = (close, close * 1.005, low, close, volume, close * volume)
    return BaoStockDailyCell(
        code, day, "complete",
        BaoStockDailySide(code, day, "unadjusted", *common, previous, (close / previous - 1) * 100, 2.5, "trading"),
        BaoStockDailySide(code, day, "qfq", *common, None, None, None, "trading"),
    )


@pytest.fixture(scope="module")
def publication(tmp_path_factory: pytest.TempPathFactory) -> Path:
    root = tmp_path_factory.mktemp("v9") / "history"
    context = HistorySupplierContext(
        BaoStockCalendar(_DATES),
        tuple(ListedSecurity(code, "样本", "main", _DATES[0], None, "fixture") for code in _CODES),
        BaoStockSourceVersions("1", "3.10", ()),
        st_evidence=tuple(HistoryStEvidence(code, _DATES[-1], "unknown") for code in _CODES),
    )
    cells = tuple(_cell(day, stock) for day in range(len(_DATES)) for stock in range(len(_CODES)))
    PublishHistoryFixture(root, context, cells, _NOW)
    return root


def _quote(index: int, at: datetime, stock: int = 0) -> MarketQuote:
    raw = _cell(index, stock).unadjusted
    assert raw is not None
    source = at.replace(hour=15, minute=1)
    return MarketQuote(
        raw.code, "样本", raw.close_price, raw.preclose, raw.open_price, raw.high_price, raw.low_price,
        raw.pct_change, None, None, None, raw.turnover, raw.amount, None, None, "样本", "test", source, source,
        "observed", volume=raw.volume,
    )


def _audit(quote: MarketQuote) -> ResearchPopulationAudit:
    risks = (
        "major_shareholder_reduction", "financial_fraud_history", "official_investigation_history",
        "major_illegal_history", "fund_occupation_history", "illegal_guarantee_history", "forced_delisting_risk",
        "unlock_risk", "pledge_risk", "financial_deterioration",
    )
    decision = ResearchDecisionAudit(
        quote.received_time, quote.price, quote.amount, 40.0, None, 0.2, None, None, 0.3, 0.5,
    )
    return ResearchPopulationAudit(
        quote.code, "main", quote.industry, quote.received_time, quote.source_time, quote.source, quote.data_version,
        False, None, None, None, False, tuple((key, None) for key in risks), (), (), "observe_only", True, decision,
    )


def test_v9_missing_reference_requires_independent_price_confirmation() -> None:
    assert _aligned_anchor(
        np.full(5, 10.), np.array([np.nan, np.nan, np.nan, 10.01, 10.02]), np.full(5, 11.),
        np.array([5., 4., np.nan, 5., 5.]), np.full(5, 5.5),
    ).tolist() == [True, False, False, True, False]


def test_v9_severe_loss_uses_all_future_lows_but_d25_return_excludes_tomorrow() -> None:
    closes = np.array([[100., 80., 101., 102., 103., 104.]])
    lows = np.array([[75., 100., 101., 102., 103.]])
    returns, severe = V9Outcomes(Strategy.D25, closes, lows, np.array([0.1]))
    assert returns[0] == pytest.approx(0.025)
    assert severe.tolist() == [True]
    tomorrow, severe = V9Outcomes(Strategy.TOMORROW, closes[:, :2], lows[:, :1], np.array([0.2]))
    assert tomorrow[0] == pytest.approx(-0.2)
    assert severe.tolist() == [False]


@pytest.mark.slow_training
@pytest.mark.parametrize(("strategy", "days", "horizon"), ((Strategy.TOMORROW, 250, 1), (Strategy.D25, 500, 5)))
def test_v9_published_samples_and_model_round_trip(
    publication: Path, tmp_path: Path, strategy: Strategy, days: int, horizon: int, monkeypatch: pytest.MonkeyPatch,
) -> None:
    policy = SQLitePolicyFixture()
    samples = ReadV9Samples(publication, strategy, days, _NOW, policy, lambda: None)
    assert len(V9_FEATURES) == 40
    assert samples.groups == (4,) * (days + 40)
    assert samples.dates[-1] == _DATES[-horizon - 1]
    assert samples.dates[days] - samples.dates[days - 1] == timedelta(days=6)
    assert samples.dates[-20] - samples.dates[-21] == timedelta(days=6)
    np.testing.assert_allclose(samples.excess.reshape(-1, 4).mean(axis=1), 0, atol=1e-12)
    model_root = tmp_path / "v9" / "models"
    receipt = TrainV9(
        publication, model_root, strategy, sqlite_policy=policy, now=lambda: _NOW, check=lambda: None, fit_dates=days,
    )
    model = LoadV9(model_root, strategy, fit_dates=days)
    assert model.model_hash == receipt.model_hash and model.source_cutoff == _DATES[-1]
    assert receipt.validation_rows == receipt.calibration_rows == 80
    history = ReadV9History(
        publication, trade_dates=_DATES[-60:], codes=frozenset(_CODES), as_of=_SIGNAL, sqlite_policy=policy,
    )
    quote = _quote(len(_DATES), _SIGNAL)
    predictions = model.predict(history, (quote,))
    assert len(predictions) == 1 and 0 <= predictions[0].severe_loss_probability <= 1
    assert LoadV9(model_root, strategy).predict(history, (quote,)) == predictions
    assert model.predict(history, (replace(quote, received_time=_SIGNAL + timedelta(seconds=1)),)) == ()
    assert model.predict(history, (replace(quote, volume=None),)) == ()
    with pytest.raises(ValueError, match="v9_model_not_visible"):
        model.predict(replace(history, as_of=_NOW - timedelta(hours=1)), (quote,))
    with pytest.raises(ValueError, match="v9_model_identity_mismatch"):
        LoadV9(model_root, strategy, fit_dates=750 - days)
    board = V9Board(tmp_path, publication, policy, lambda: _SIGNAL, 180)
    quotes = tuple(_quote(len(_DATES), _SIGNAL, stock) for stock in range(len(_CODES)))
    population = tuple(_audit(item) for item in quotes)
    sources = V6SourceReader(DataPaths(tmp_path), sqlite_policy=policy)
    monkeypatch.setattr(sources, "v9_close", lambda *args: (population, quotes, "a" * 64, _SIGNAL))
    result = board.close(
        PredictionTarget(strategy, 500 if horizon == 1 else 100), (*_DATES[-60:], _SIGNAL.date()), _SIGNAL, sources,
    )
    assert result.model_hash == receipt.model_hash
    assert {seat.code for seat in result.seats} == set(_CODES)
    first = next(seat.candidate for seat in result.seats if seat.code == quote.code)
    assert first.disposition == "observe_only"
    assert first.predicted_return == predictions[0].expected_excess
    path = model_root / strategy.value / "model.json"
    original = path.read_bytes()
    path.write_bytes(original.replace(receipt.model_hash.encode(), b"0" * 64))
    with pytest.raises(ValueError, match="v9_model_hash_mismatch"):
        LoadV9(model_root, strategy)


@pytest.mark.slow_training
def test_v9_feature_parity_and_visibility(publication: Path) -> None:
    policy = SQLitePolicyFixture()
    samples = ReadV9Samples(publication, Strategy.TOMORROW, 250, _NOW, policy, lambda: None)
    with pytest.raises(ValueError, match="v9_history_not_visible"):
        ReadV9History(
            publication, trade_dates=_DATES[-62:-2], codes=frozenset(_CODES),
            as_of=_NOW - timedelta(days=1), sqlite_policy=policy,
        )
    history = ReadV9History(
        publication, trade_dates=_DATES[-60:], codes=frozenset(_CODES), as_of=_SIGNAL, sqlite_policy=policy,
    )
    # Reconstruct a past signal from the same sixty preceding prices, without its future label.
    index = len(_DATES) - 2
    bars = []
    for prior in range(index - 60, index):
        raw = _cell(prior, 0).unadjusted
        assert raw is not None
        assert raw.open_price is not None and raw.high_price is not None and raw.low_price is not None
        assert raw.close_price is not None and raw.volume is not None and raw.amount is not None and raw.turnover is not None
        bars.append((raw.open_price, raw.high_price, raw.low_price, raw.close_price, raw.volume, raw.amount, raw.turnover))
    observed = _NOW - timedelta(days=1)
    replay = replace(
        history, dates=_DATES[index - 60:index], observed_at=observed, as_of=observed,
        rows=((_CODES[0], tuple(bars)),),
    )
    codes, columns = V9OnlineFeatures(replay, (_quote(index, observed),))
    assert codes == (_CODES[0],)
    np.testing.assert_array_equal(samples.features[-4], columns[0])
    signal_time = observed.replace(hour=11, minute=30)
    snapshot = replace(replay, as_of=signal_time, observed_at=signal_time - timedelta(days=1))
    quote = _quote(index, observed)
    assert quote.volume and quote.amount and quote.turnover_rate
    half_day = replace(
        quote, volume=quote.volume / 2, amount=quote.amount / 2, turnover_rate=quote.turnover_rate / 2,
        source_time=signal_time, received_time=signal_time,
    )
    np.testing.assert_array_equal(V9OnlineFeatures(snapshot, (half_day,))[1], columns)
    assert V9OnlineFeatures(replay, (half_day,))[0] == ()
    assert V9OnlineFeatures(replay, (replace(quote, volume=quote.volume * 100),))[0] == ()
    flat = (10., 10., 10., 10., 10., 100., 1.)
    flat_history = replace(replay, rows=((quote.code, (flat,) * 60),))
    flat_quote = replace(
        quote, previous_close=10., open_price=10., low=10., high=10., price=10., volume=10., amount=100.,
    )
    assert V9OnlineFeatures(flat_history, (flat_quote,))[0] == ()
