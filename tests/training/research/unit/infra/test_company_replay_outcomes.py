"""Only the blinded population and independently priced sessions determine outcomes."""

from __future__ import annotations

from datetime import date, datetime
from zoneinfo import ZoneInfo

import pytest

from trader.recommendation.domain.outcomes.prediction_target import PredictionTarget
from trader.recommendation.domain.publication.models import Strategy
from trader.training.domain.evaluation.company_replay import (
    COMPANY_REPLAY_ARMS,
    CompanyReplayDay,
    CompanyReplaySelection,
    EvaluateCompanyReplay,
)
from trader.training.infra.research.company_replay_outcomes import RealCompanyReplayDay

_TRADE = date(2026, 12, 18)
_DAYS = tuple(date(2026, 12, day) for day in range(21, 26))
_EVALUATED = datetime(2026, 12, 25, 16, tzinfo=ZoneInfo("Asia/Shanghai"))
_BENCHMARK = ("600001", "600002", "600003")
_QUOTES = tuple((code, 20.0) for code in _BENCHMARK)
_ARMS = tuple(CompanyReplaySelection(arm, ("600001",), ("600001",)) for arm in COMPANY_REPLAY_ARMS)
_TOMORROW = PredictionTarget(Strategy.TOMORROW, 500)
_D25 = PredictionTarget(Strategy.D25, 100)


def _path(code: str, closes: tuple[float, ...], *, blocked: bool = False) -> dict[str, object]:
    return {
        "code": code,
        "entry": {
            "trade_date": _TRADE.isoformat(), "raw_close": 20, "qfq_close": 10,
            "suspended": False, "buy_blocked": blocked, "atr20_qfq": 0.2,
        },
        "sessions": [
            {
                "trade_date": day.isoformat(), "raw_close": price * 2, "raw_reference": 20, "qfq_close": price,
                "qfq_low": min(9.7, price), "suspended": False, "sell_blocked": False,
            }
            for day, price in zip(_DAYS[:len(closes)], closes, strict=True)
        ],
    }


def _raw(target: PredictionTarget, paths: list[dict[str, object]]) -> dict[str, object]:
    maturity = _DAYS[0] if target == _TOMORROW else _DAYS[-1]
    return {
        "trade_date": _TRADE.isoformat(), "strategy": target.strategy.value,
        "prediction_target_bps": target.threshold_bps, "maturity_date": maturity.isoformat(),
        "signal_identity": "sealed", "source_identity": "paired-source-snapshot", "outcomes": paths,
        "settled_at": f"{maturity.isoformat()}T15:00:00+08:00",
    }


def _settle(
    raw: dict[str, object], target: PredictionTarget = _TOMORROW,
    *, quotes: tuple[tuple[str, float | None], ...] = _QUOTES,
) -> CompanyReplayDay:
    return RealCompanyReplayDay(
        raw, _TRADE, "sealed", target, _DAYS[:1] if target == _TOMORROW else _DAYS, _EVALUATED, _ARMS, _BENCHMARK,
        entry_quotes=quotes,
    )


def _paths() -> list[dict[str, object]]:
    return [_path("600001", (10.5,)), _path("600002", (10.1,)), _path("600003", (11.0,), blocked=True)]


def test_blinded_raw_entry_converts_to_qfq_but_does_not_redefine_the_close_target() -> None:
    raw = _raw(_TOMORROW, _paths())
    result = _settle(raw, quotes=(("600001", 19.4), *_QUOTES[1:])).outcomes[0]
    assert result.severe_loss is False and result.hit is True
    assert result.pre_cost_excess_returns == pytest.approx(((10.5 / 9.7 - 1 - 0.01) / 2,))
    later = _settle(raw, quotes=(("600001", 21), *_QUOTES[1:])).outcomes[0]
    assert later.hit is True and later.pre_cost_excess_returns == pytest.approx((-0.005,))
    for missing in (_QUOTES[1:], (("600001", None), *_QUOTES[1:])):
        unknown = _settle(raw, quotes=missing).outcomes[0]
        assert unknown.hit is True and unknown.severe_loss is None and unknown.pre_cost_excess_returns is None
    with pytest.raises(ValueError, match="quotes"):
        _settle(raw, quotes=(*_QUOTES, _QUOTES[0]))


def test_tomorrow_uses_exact_hit_and_risk_boundaries_and_complete_tradable_population() -> None:
    paths = _paths()
    day = _settle(_raw(_TOMORROW, paths))
    (result,) = day.outcomes
    assert result.hit is True and result.severe_loss is True
    assert result.pre_cost_excess_returns == pytest.approx((0.02,))
    assert EvaluateCompanyReplay((day,)).seats[0].mean_selected_net_excess_returns == pytest.approx((0.018, 0.015, 0.01))

    sessions = paths[0]["sessions"]
    assert isinstance(sessions, list)
    sessions[0]["raw_close"] = 20.99
    assert _settle(_raw(_TOMORROW, paths)).outcomes[0].hit is None
    sessions[0].update(suspended=True, qfq_close=None, raw_close=None, qfq_low=None)
    (suspended,) = _settle(_raw(_TOMORROW, paths)).outcomes
    assert suspended.hit is False and suspended.exit_untradable is True and suspended.severe_loss is None
    assert suspended.pre_cost_excess_returns == pytest.approx((-0.005,))


def test_d25_includes_first_day_risk_then_four_separately_benchmarked_exits() -> None:
    paths = [
        _path("600001", (9.5, 10.3, 10.2, 10, 9.9)),
        _path("600002", (9.8, 10.1, 10, 9.8, 10.1)),
        _path("600003", (11,) * 5, blocked=True),
    ]
    sessions = paths[0]["sessions"]
    assert isinstance(sessions, list)
    sessions[1]["sell_blocked"] = True
    day = _settle(_raw(_D25, paths), _D25)
    (result,) = day.outcomes
    assert result.hit is True and result.severe_loss is True and result.exit_untradable is True
    assert result.pre_cost_excess_returns == pytest.approx((0.01, 0.01, 0.01, -0.01))
    assert EvaluateCompanyReplay((day,)).seats[0].mean_selected_net_excess_returns == pytest.approx((0.003, 0, -0.005))

    sessions[1]["qfq_close"] = None
    (carried,) = _settle(_raw(_D25, paths), _D25).outcomes
    assert carried.hit is None
    assert carried.pre_cost_excess_returns == pytest.approx((-0.03, 0.01, 0.01, -0.01))


def test_missing_benchmark_status_or_atr_preserves_unknown_and_failed_entries_cost_nothing() -> None:
    paths = _paths()
    first, second = paths[0]["entry"], paths[1]["entry"]
    assert isinstance(first, dict) and isinstance(second, dict)
    second["suspended"] = None
    first["atr20_qfq"] = None
    day = _settle(_raw(_TOMORROW, paths))
    assert day.outcomes[0].hit is True and day.outcomes[0].severe_loss is None
    assert day.outcomes[0].pre_cost_excess_returns is None
    assert EvaluateCompanyReplay((day,)).seats[0].unknown_return_days == 1
    first["buy_blocked"] = True
    failed = _settle(_raw(_TOMORROW, paths))
    assert EvaluateCompanyReplay((failed,)).seats[0].mean_selected_net_excess_returns == (0, 0, 0)


@pytest.mark.parametrize(("key", "value"), (
    ("settled_at", "2026-12-21T14:59:59+08:00"), ("settled_at", "2026-12-25T16:00:01+08:00"),
    ("settled_at", "2026-12-21T15:00:00"), ("prediction_target_bps", 499), ("strategy", "d25"),
    ("signal_identity", "another"), ("maturity_date", "2026-12-22"), ("benchmark_returns", [0.05]),
))
def test_rejects_unbound_early_late_or_self_reported_settlement(key: str, value: object) -> None:
    raw = _raw(_TOMORROW, _paths())
    raw[key] = value
    with pytest.raises(ValueError):
        _settle(raw)


def test_rejects_partial_or_duplicate_constituents_and_inconsistent_sessions() -> None:
    paths = _paths()
    for incomplete in (paths[:2], [paths[0], paths[1], paths[1]]):
        with pytest.raises(ValueError):
            _settle(_raw(_TOMORROW, incomplete))
    for key, value in (
        ("trade_date", "2026-12-22"), ("qfq_low", 11), ("raw_close", True), ("qfq_close", float("inf")),
        ("suspended", 0), ("pre_cost_excess_returns", [0.05]),
    ):
        paths = _paths()
        sessions = paths[0]["sessions"]
        assert isinstance(sessions, list)
        sessions[0][key] = value
        with pytest.raises(ValueError):
            _settle(_raw(_TOMORROW, paths))
