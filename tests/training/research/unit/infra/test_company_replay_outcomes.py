"""Only the blinded population and independently priced sessions determine outcomes."""

from __future__ import annotations

from dataclasses import replace
from datetime import date, datetime
from zoneinfo import ZoneInfo

import pytest

from trader.recommendation.domain.outcomes.prediction_target import PredictionTarget
from trader.recommendation.domain.publication.models import Strategy
from trader.training.domain.evaluation.company_replay import (
    COMPANY_REPLAY_ARMS,
    CompanyReplayDay,
    CompanyReplayRejection,
    CompanyReplaySelection,
    EvaluateCompanyReplay,
    FallbackPrediction,
    ReplaySignal,
)
from trader.training.infra.research.company_replay_outcomes import (
    CompanyReplayPriceLedger,
    FallbackPredictions,
    RealCompanyReplayDay,
)

_TRADE = date(2026, 12, 18)
_DAYS = tuple(date(2026, 12, day) for day in range(21, 26))
_EVALUATED = datetime(2026, 12, 25, 16, tzinfo=ZoneInfo("Asia/Shanghai"))
_BENCHMARK = ("600001", "600002", "600003")
_CLOSE = _EVALUATED.replace(day=18, hour=15)
_FIXED = ReplaySignal(
    "600001", 20.0, _CLOSE, "fixed", "executable", 2.0,
    board="main", industry="A", rank_before_board=1, rank=1, tied_for_seat=None, local_score=90.0,
    ranking_score=70.0, target_probability=0.7, filter_reasons=(), skip_reason=None, action_reason="ready",
)
_SIGNALS = (
    _FIXED,
    replace(_FIXED, code="600002", stage="below_top_six", detail=None, rank_before_board=7, rank=None, action_reason=None),
    replace(_FIXED, code="600003", stage="board_cap", detail=None, rank_before_board=5, rank=None, action_reason=None),
    replace(
        _FIXED, code="600004", stage="rejected", detail=None, atr20_pct=None, rank_before_board=None, rank=None,
        local_score=None, ranking_score=None, target_probability=None, filter_reasons=("risk",), action_reason=None,
    ),
)
_ARMS = tuple(CompanyReplaySelection(arm, ("600001",), ("600001",)) for arm in COMPANY_REPLAY_ARMS)
_TOMORROW = PredictionTarget(Strategy.TOMORROW, 500)
_D25 = PredictionTarget(Strategy.D25, 100)


def _path(code: str, closes: tuple[float, ...], *, blocked: bool = False) -> dict[str, object]:
    return {
        "code": code,
        "entry": {
            "trade_date": _TRADE.isoformat(), "raw_close": 20, "qfq_close": 10,
            "suspended": False, "buy_blocked": blocked,
        },
        "sessions": [
            {
                "trade_date": day.isoformat(), "raw_close": price * 2, "raw_reference": previous * 2, "qfq_close": price,
                "qfq_low": min(9.7, price), "suspended": False, "sell_blocked": False,
            }
            for day, price, previous in zip(_DAYS[:len(closes)], closes, (10.0, *closes[:-1]), strict=True)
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
    *, signals: tuple[ReplaySignal, ...] = _SIGNALS,
) -> CompanyReplayDay:
    return RealCompanyReplayDay(
        raw, _TRADE, "sealed", target, _DAYS[:1] if target == _TOMORROW else _DAYS, _EVALUATED, _ARMS, _BENCHMARK,
        signals=signals, ledger=CompanyReplayPriceLedger(),
    )


def _paths() -> list[dict[str, object]]:
    return [_path("600001", (10.5,)), _path("600002", (10.1,)), _path("600003", (11.0,), blocked=True)]


@pytest.mark.parametrize("first, second, net", (
    (10.22, 10.18, 0.0), (10.21, 10.17, 0.0), (10.23, 10.18, 0.0005), (10.21, 10.18, -0.0005),
))
def test_rejected_seat_must_strictly_beat_20bp_after_tradable_benchmark(
    first: float, second: float, net: float,
) -> None:
    paths = [_path("600001", (first,)), _path("600002", (second,)), _paths()[-1]]
    day = _settle(_raw(_TOMORROW, paths))
    rejected = CompanyReplaySelection("risk", (), (), (CompanyReplayRejection("600001", ("risk",)),))
    metrics = EvaluateCompanyReplay((replace(day, selections=(_ARMS[0], rejected, *_ARMS[2:])),))
    assert metrics.risk_effects[0].profitable_at_20bp == int(net > 0)
    assert metrics.seats[0].mean_selected_net_excess_returns[0] == net


def test_fallback_uses_locked_members_and_exact_closes_without_trade_or_benchmark_assumptions() -> None:
    later = replace(_FIXED, source_time=_CLOSE.replace(minute=1).astimezone(ZoneInfo("UTC")))
    paths = [_path("600001", (10.5,), blocked=True), _path("600002", (9.5,))]
    sessions = paths[1]["sessions"]
    assert isinstance(sessions, list)
    sessions[0]["sell_blocked"] = True
    result = FallbackPredictions(
        _raw(_TOMORROW, paths), _TRADE, "sealed", _TOMORROW, _DAYS[:1], _EVALUATED,
        signals=(_SIGNALS[1], later),
    )
    assert result == (FallbackPrediction("600002", False, -5, True), FallbackPrediction("600001", True, 5, False))


def test_fallback_preserves_missing_and_disputed_prices_and_confirmed_suspension() -> None:
    paths = _paths()
    entry, conflict, suspension = paths[0]["entry"], paths[1]["sessions"], paths[2]["sessions"]
    assert isinstance(entry, dict) and isinstance(conflict, list) and isinstance(suspension, list)
    entry["raw_close"] = None
    conflict[0]["raw_close"] = 21
    suspension[0].update(suspended=True, sell_blocked=True, raw_close=None, qfq_close=None, qfq_low=None)
    result = FallbackPredictions(
        _raw(_TOMORROW, paths), _TRADE, "sealed", _TOMORROW, _DAYS[:1], _EVALUATED, signals=_SIGNALS[:3],
    )
    assert result == (
        FallbackPrediction("600001", None, None, None),
        FallbackPrediction("600002", None, None, None),
        FallbackPrediction("600003", False, None, None),
    )


def test_fallback_d25_checks_all_dates_and_uses_only_four_paired_closes() -> None:
    paths = [_path("600001", (8, 10, 10.2, 10, 10.2)), _path("600002", (12, 9.8, 9.6, 9.4, 9.2))]
    raw = _raw(_D25, paths)
    result = FallbackPredictions(raw, _TRADE, "sealed", _D25, _DAYS, _EVALUATED, signals=_SIGNALS[:2])
    assert result == (FallbackPrediction("600001", True, 1, False), FallbackPrediction("600002", False, -5, True))
    with pytest.raises(ValueError, match="maturity"):
        FallbackPredictions(raw, _TRADE, "sealed", _D25, _DAYS[1:], _EVALUATED, signals=_SIGNALS[:2])
    with pytest.raises(ValueError, match="maturity"):
        FallbackPredictions(
            raw, _TRADE, "sealed", _D25, _DAYS, _EVALUATED.replace(hour=14, minute=59), signals=_SIGNALS[:2],
        )
    sessions = paths[1]["sessions"]
    assert isinstance(sessions, list)
    sessions[3].update(qfq_close=None, sell_blocked=True)
    result = FallbackPredictions(raw, _TRADE, "sealed", _D25, _DAYS, _EVALUATED, signals=_SIGNALS[:2])
    assert result[1] == FallbackPrediction("600002", None, None, None)
    sessions[0]["trade_date"] = _DAYS[1].isoformat()
    with pytest.raises(ValueError, match="session date"):
        FallbackPredictions(raw, _TRADE, "sealed", _D25, _DAYS, _EVALUATED, signals=_SIGNALS[:2])


def test_fallback_rejects_unbound_members_and_unverified_closing_quotes() -> None:
    raw = _raw(_TOMORROW, _paths()[:1])
    for signals in (
        (), (_FIXED, _FIXED), (_SIGNALS[1],), _SIGNALS[:2], (replace(_FIXED, price=None),),
        (replace(_FIXED, source_time=_CLOSE.replace(hour=14, minute=59)),),
        (replace(_FIXED, source_time=_CLOSE.replace(day=19)),),
        (replace(_FIXED, source_time=_CLOSE.replace(tzinfo=None)),),
    ):
        with pytest.raises(ValueError):
            FallbackPredictions(raw, _TRADE, "sealed", _TOMORROW, _DAYS[:1], _EVALUATED, signals=signals)
    with pytest.raises(ValueError, match="signal raw close"):
        FallbackPredictions(
            raw, _TRADE, "sealed", _TOMORROW, _DAYS[:1], _EVALUATED, signals=(replace(_FIXED, price=20.01),),
        )
    with pytest.raises(ValueError, match="sealed signal"):
        FallbackPredictions(raw, _TRADE, "other", _TOMORROW, _DAYS[:1], _EVALUATED, signals=(_FIXED,))


def test_blinded_raw_entry_converts_to_qfq_but_does_not_redefine_the_close_target() -> None:
    raw = _raw(_TOMORROW, _paths())
    intraday = replace(_SIGNALS[0], source_time=_CLOSE.replace(hour=14, minute=59))
    result = _settle(raw, signals=(replace(intraday, price=19.4), *_SIGNALS[1:])).outcomes[0]
    assert result.severe_loss is False and result.hit is True
    assert result.pre_cost_excess_returns == pytest.approx(((10.5 / 9.7 - 1 - 0.01) / 2,))
    later = _settle(raw, signals=(replace(intraday, price=21), *_SIGNALS[1:])).outcomes[0]
    assert later.hit is True and later.pre_cost_excess_returns == pytest.approx((-0.005,))
    unknown = _settle(raw, signals=(replace(intraday, price=None), *_SIGNALS[1:])).outcomes[0]
    assert unknown.hit is True and unknown.severe_loss is None and unknown.pre_cost_excess_returns is None
    for invalid in (_SIGNALS[1:], (*_SIGNALS, _SIGNALS[0])):
        with pytest.raises(ValueError, match="quotes"):
            _settle(raw, signals=invalid)
    for index in (0, 1):
        changed = list(_SIGNALS)
        changed[index] = replace(changed[index], price=19.99)
        with pytest.raises(ValueError, match="signal raw close"):
            _settle(raw, signals=tuple(changed))


def test_cases_keep_only_verified_missed_hits_and_selected_close_losses() -> None:
    paths = [_path("600001", (9.5,)), _path("600002", (10.5,)), _path("600003", (11.0,), blocked=True)]
    day = _settle(_raw(_TOMORROW, paths))
    stages = {stage.stage: stage for stage in day.baseline_stages}
    assert not stages["rejected"].cases
    selected, = stages["fixed"].cases
    assert selected.signal == _FIXED and selected.close_return_pct == -5 and selected.hit is False
    assert stages["below_top_six"].cases[0].close_return_pct == 5
    capped, = stages["board_cap"].cases
    assert capped.signal == _SIGNALS[2] and capped.hit and capped.entry_tradable is False
    assert all(
        len(stage.cases) == (stage.losses_at_least_five_percent if stage.stage == "fixed" else stage.hits)
        for stage in day.baseline_stages
    )
    for close in (9.5001, 9.4999):
        paths[0] = _path("600001", (close,))
        result = _settle(_raw(_TOMORROW, paths))
        fixed = next(stage for stage in result.baseline_stages if stage.stage == "fixed")
        assert len(fixed.cases) == int(close < 9.5)
    with pytest.raises(ValueError, match="fixed stages"):
        _settle(_raw(_TOMORROW, paths), signals=(replace(_FIXED, stage="execution_gate"), *_SIGNALS[1:]))


def test_case_percentages_use_d25_four_closes_and_exclude_conflicting_tomorrow_labels() -> None:
    paths = [
        _path("600001", (12, 9.8, 9.6, 9.4, 9.2)), _path("600002", (8, 10, 10.2, 10, 10.2)),
        _path("600003", (12, 10, 10, 10, 10)),
    ]
    day = _settle(_raw(_D25, paths), _D25)
    assert {
        case.signal.code: case.close_return_pct for stage in day.baseline_stages for case in stage.cases
    } == {"600001": -5, "600002": 1}
    paths = _paths()
    sessions = paths[2]["sessions"]
    assert isinstance(sessions, list)
    sessions[0]["raw_close"] = 20
    day = _settle(_raw(_TOMORROW, paths))
    assert not any(stage.cases for stage in day.baseline_stages)
    capped = next(stage for stage in day.baseline_stages if stage.stage == "board_cap")
    assert capped.unknown_targets == capped.unknown_close_returns == 1
    first = EvaluateCompanyReplay((day,)).baseline_rank_bands[0]
    assert first.count == 2 and first.known_targets == first.hits == 1
    assert first.expected_hits is None


def test_rank_bands_overlap_actual_seats_and_keep_unpriced_or_untradable_members() -> None:
    paths = [_path("600001", (9.5,)), _path("600002", (10.5,)), _path("600003", (11.0,), blocked=True)]
    signals = (
        replace(_FIXED, rank_before_board=7), replace(_SIGNALS[1], rank_before_board=1, atr20_pct=None),
        _SIGNALS[2], replace(_SIGNALS[3], stage="below_top_six", rank_before_board=20),
    )
    day = _settle(_raw(_TOMORROW, paths), signals=signals)
    first, following, fixed, executable = EvaluateCompanyReplay((day,)).baseline_rank_bands
    assert first.count == first.hits == 2 and first.fixed == 0
    assert first.expected_hits == pytest.approx(1.4)
    assert first.untradable_entries == 1 and first.known_entries == 2
    assert first.known_mae == 1 and first.worst_known_mae_pct == pytest.approx(-3)
    assert first.known_risk_outcomes == 0
    assert first.mean_net_excess_returns == pytest.approx((0.024, 0.0225, 0.02))
    assert following.count == 2 and following.fixed == following.executable == 1
    assert following.known_targets == following.known_closes == following.losses_at_least_five_percent == 1
    assert following.expected_hits is following.mean_net_excess_returns is following.mean_close_return_pct is None
    assert fixed.severe_losses == 1 and fixed.worst_known_mae_pct == -5
    assert fixed.mean_net_excess_returns == pytest.approx((-0.052, -0.055, -0.06))
    assert executable.mean_net_excess_returns == fixed.mean_net_excess_returns


def test_original_stages_keep_unknown_rejections_and_exact_negative_boundary() -> None:
    paths = [_path("600001", (10.5,)), _path("600002", (9.5,)), _path("600003", (9.5001,), blocked=True)]
    day = _settle(_raw(_TOMORROW, paths))
    stages = {stage.stage: stage for stage in day.baseline_stages}
    assert stages["below_top_six"].losses_at_least_five_percent == 1
    assert stages["board_cap"].losses_at_least_five_percent == 0
    assert stages["fixed"].hits == 1 and stages["fixed"].detail == "executable"
    assert stages["rejected"].unknown_targets == stages["rejected"].unknown_close_returns == 1
    assert len(day.outcomes) == 1


@pytest.mark.parametrize(("suspended", "sell_blocked"), ((False, False), (None, True)))
def test_unselected_raw_and_adjusted_disagreement_does_not_establish_benchmark(
    suspended: bool | None, sell_blocked: bool,
) -> None:
    paths = _paths()
    sessions = paths[1]["sessions"]
    assert isinstance(sessions, list)
    sessions[0].update(qfq_close=10.5, suspended=suspended, sell_blocked=sell_blocked)
    day = _settle(_raw(_TOMORROW, paths))
    lost = next(stage for stage in day.baseline_stages if stage.stage == "below_top_six")
    assert lost.unknown_targets == lost.unknown_close_returns == 1
    assert day.outcomes[0].hit is True and day.outcomes[0].pre_cost_excess_returns is None
    assert EvaluateCompanyReplay((day,)).seats[0].unknown_return_days == 1


def test_zero_reference_cannot_skip_tomorrow_cross_check_but_absent_reference_can() -> None:
    paths = _paths()
    sessions = paths[0]["sessions"]
    assert isinstance(sessions, list)
    sessions[0]["raw_reference"] = 0
    day = _settle(_raw(_TOMORROW, paths))
    fixed = next(stage for stage in day.baseline_stages if stage.stage == "fixed")
    assert fixed.unknown_targets == fixed.unknown_close_returns == 1
    assert day.outcomes[0].hit is None and day.outcomes[0].pre_cost_excess_returns is None
    sessions[0]["raw_reference"] = None
    result = _settle(_raw(_TOMORROW, paths)).outcomes[0]
    assert result.hit is True and result.pre_cost_excess_returns == pytest.approx((0.02,))


def test_d25_four_close_mean_ignores_first_day_and_requires_paired_observations() -> None:
    paths = [_path(code, (12, 9.8, 9.6, 9.4, 9.2)) for code in _BENCHMARK]
    raw = _raw(_D25, paths)
    day = _settle(raw, _D25)
    assert sum(stage.losses_at_least_five_percent for stage in day.baseline_stages) == 3
    sessions = paths[0]["sessions"]
    assert isinstance(sessions, list)
    for key in ("raw_close", "suspended"):
        old = sessions[2][key]
        sessions[2][key] = None
        assert _settle(raw, _D25).outcomes[0].hit is None
        sessions[2][key] = old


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
    sessions[0].update(suspended=True, qfq_close=None, raw_close=None, qfq_low=None, raw_reference=0)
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
    metrics = EvaluateCompanyReplay((day,))
    assert metrics.seats[0].mean_selected_net_excess_returns == pytest.approx((0.003, 0, -0.005))
    fixed = next(group for group in metrics.baseline_rank_bands if group.group == "fixed")
    assert fixed.worst_known_mae_pct == -5 and fixed.severe_losses == 1
    assert fixed.mean_close_return_pct == 1 and fixed.mean_net_excess_returns == metrics.seats[0].mean_selected_net_excess_returns

    sessions[1]["qfq_close"] = None
    (carried,) = _settle(_raw(_D25, paths), _D25).outcomes
    assert carried.hit is None
    assert carried.pre_cost_excess_returns == pytest.approx((-0.03, 0.01, 0.01, -0.01))


def test_missing_benchmark_status_or_atr_preserves_unknown_and_failed_entries_cost_nothing() -> None:
    paths = _paths()
    first, second = paths[0]["entry"], paths[1]["entry"]
    assert isinstance(first, dict) and isinstance(second, dict)
    second["suspended"] = None
    signals = (replace(_SIGNALS[0], atr20_pct=None), *_SIGNALS[1:])
    day = _settle(_raw(_TOMORROW, paths), signals=signals)
    assert day.outcomes[0].hit is True and day.outcomes[0].severe_loss is None
    assert day.outcomes[0].pre_cost_excess_returns is None
    assert EvaluateCompanyReplay((day,)).seats[0].unknown_return_days == 1
    first["buy_blocked"] = True
    failed = _settle(_raw(_TOMORROW, paths))
    assert EvaluateCompanyReplay((failed,)).seats[0].mean_selected_net_excess_returns == (0, 0, 0)


def test_only_blinded_atr_can_establish_the_risk_label() -> None:
    paths = _paths()
    raw = _raw(_TOMORROW, paths)
    for pct, expected in ((None, None), (0, None), (-1, None), (2, True), (4, False)):
        signals = (replace(_SIGNALS[0], atr20_pct=pct), *_SIGNALS[1:])
        assert _settle(raw, signals=signals).outcomes[0].severe_loss is expected
    entry = paths[0]["entry"]
    assert isinstance(entry, dict)
    entry["atr20_qfq"] = 0.4
    with pytest.raises(ValueError, match="company_replay_entry"):
        _settle(raw)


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
        ("raw_reference", False), ("raw_reference", -1), ("raw_close", 0), ("qfq_close", 0), ("qfq_low", 0),
        ("suspended", 0), ("pre_cost_excess_returns", [0.05]),
    ):
        paths = _paths()
        sessions = paths[0]["sessions"]
        assert isinstance(sessions, list)
        sessions[0][key] = value
        with pytest.raises(ValueError):
            _settle(_raw(_TOMORROW, paths))
