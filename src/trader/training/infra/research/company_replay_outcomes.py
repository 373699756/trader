"""Settle sealed company replay arms from a common raw/qfq observation path."""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, datetime, time
from decimal import Decimal
from zoneinfo import ZoneInfo

from trader.infra.serialization.fields import AsSequence, IsFiniteNumber
from trader.infra.settings.parser import Boolean, Integer, RequireExactKeys, RequireMapping, Text
from trader.recommendation.domain.outcomes.models import OutcomeHorizons
from trader.recommendation.domain.outcomes.prediction_target import EvaluatePredictionTarget, PredictionTarget
from trader.recommendation.domain.outcomes.target_outcome import TargetOutcome
from trader.recommendation.domain.publication.models import Strategy
from trader.training.domain.evaluation.company_replay import CompanyReplayDay, CompanyReplayOutcome, CompanyReplaySelection
from trader.training.domain.evaluation.research_registration import IsSevereLoss

_SHANGHAI = ZoneInfo("Asia/Shanghai")


@dataclass(frozen=True)
class _Entry:
    qfq_close: Decimal | None
    anchor_qfq: Decimal | None
    tradable: bool | None
    atr20_qfq: Decimal | None


@dataclass(frozen=True)
class _Session:
    qfq_close: Decimal | None
    qfq_low: Decimal | None
    raw_close: Decimal | None
    raw_reference: Decimal | None
    suspended: bool | None
    untradable: bool | None


@dataclass(frozen=True)
class _Evidence:
    entry: _Entry
    sessions: tuple[_Session, ...]
    returns: tuple[float, ...] | None


def RealCompanyReplayDay(
    raw: Mapping[str, object],
    trade_date: date,
    signal_identity: str,
    target: PredictionTarget,
    horizons: tuple[date, ...],
    evaluation_at: datetime,
    selections: tuple[CompanyReplaySelection, ...],
    benchmark_codes: tuple[str, ...],
    *,
    entry_quotes: tuple[tuple[str, float | None], ...],
) -> CompanyReplayDay:
    """Use all future sessions through maturity, including D+1 for D25 path risk.

    Benchmark eligibility and fixed seats originate solely from the blind replay.
    The settlement file cannot supply winners, weights, hits or returns.
    """
    RequireExactKeys(
        raw,
        {
            "trade_date", "signal_identity", "strategy", "settled_at", "maturity_date", "prediction_target_bps",
            "source_identity", "outcomes",
        },
        "real_company_replay_settlement",
    )
    intervals = OutcomeHorizons(target.strategy)
    settled_at = datetime.fromisoformat(Text(raw, "settled_at"))
    Text(raw, "source_identity")
    if (
        len(horizons) != intervals[-1] or tuple(sorted(set(horizons))) != horizons or horizons[0] <= trade_date
        or raw["trade_date"] != trade_date.isoformat() or raw["maturity_date"] != horizons[-1].isoformat()
        or not signal_identity.strip() or raw["signal_identity"] != signal_identity
        or raw["strategy"] != target.strategy.value
        or Integer(raw, "prediction_target_bps", minimum=0) != target.threshold_bps
        or evaluation_at.utcoffset() is None or settled_at.utcoffset() is None
        or not datetime.combine(horizons[-1], time(15), _SHANGHAI) <= settled_at <= evaluation_at
    ):
        raise ValueError("company replay settlement does not match the sealed signal and maturity")

    selected = {code for selection in selections for code in selection.fixed}
    universe = selected.union(benchmark_codes)
    if len(set(benchmark_codes)) != len(benchmark_codes) or any(
        len(code) != 6 or not code.isascii() or not code.isdigit() for code in benchmark_codes
    ):
        raise ValueError("company replay benchmark population is invalid")
    anchors = dict(entry_quotes)
    if len(anchors) != len(entry_quotes) or any(
        len(code) != 6 or not code.isascii() or not code.isdigit() for code in anchors
    ):
        raise ValueError("company replay entry quotes are invalid")
    observations: dict[str, _Evidence] = {}
    for item in _rows(raw, "outcomes", len(universe)):
        RequireExactKeys(item, {"code", "entry", "sessions"}, "company_replay_path")
        code = Text(item, "code")
        if code != item["code"] or code not in universe or code in observations:
            raise ValueError("company replay settlement member is unexpected or duplicated")
        entry = _entry(RequireMapping(item, "entry"), trade_date, anchors.get(code))
        sessions = tuple(
            _session(row, day)
            for row, day in zip(_rows(item, "sessions", len(horizons)), horizons, strict=True)
        )
        observations[code] = _Evidence(entry, sessions, _returns(entry, sessions, intervals))

    benchmark = _benchmark(observations, benchmark_codes)
    return CompanyReplayDay(
        trade_date, selections,
        tuple(_outcome(code, observations[code], target, intervals, benchmark) for code in sorted(selected)),
    )


def _rows(raw: Mapping[str, object], key: str, count: int) -> tuple[Mapping[str, object], ...]:
    items = AsSequence(raw[key])
    if items is None or len(items) != count:
        raise ValueError(f"company replay settlement requires the complete {key} list")
    return tuple(RequireMapping({"row": item}, "row") for item in items)


def _price(value: object) -> Decimal | None:
    if value is None:
        return None
    try:
        if not IsFiniteNumber(value) or value <= 0:
            raise ValueError("company replay price must be positive and finite")
    except OverflowError as error:
        raise ValueError("company replay price out of range") from error
    return Decimal(str(value))


def _flag(row: Mapping[str, object], key: str) -> bool | None:
    return None if row[key] is None else Boolean(row, key)


def _untradable(suspended: bool | None, blocked: bool | None, raw_close: Decimal | None) -> bool | None:
    if suspended is True or blocked is True:
        return True
    if suspended is None or blocked is None or raw_close is None:
        return None
    return False


def _entry(row: Mapping[str, object], day: date, quote: float | None) -> _Entry:
    RequireExactKeys(
        row, {"trade_date", "raw_close", "qfq_close", "suspended", "buy_blocked", "atr20_qfq"}, "company_replay_entry",
    )
    if row["trade_date"] != day.isoformat():
        raise ValueError("company replay entry date mismatch")
    raw_close = _price(row["raw_close"])
    qfq_close = _price(row["qfq_close"])
    blocked = _untradable(_flag(row, "suspended"), _flag(row, "buy_blocked"), raw_close)
    # Only the blinded quote can establish the entry. The close pair supplies
    # the adjustment factor, and the target label still uses the signal close.
    raw_anchor = _price(quote)
    anchor = None
    if raw_anchor is not None and raw_close is not None and qfq_close is not None:
        anchor = raw_anchor * qfq_close / raw_close
    return _Entry(qfq_close, anchor, None if blocked is None else not blocked, _price(row["atr20_qfq"]))


def _session(row: Mapping[str, object], day: date) -> _Session:
    RequireExactKeys(
        row, {"trade_date", "raw_close", "raw_reference", "qfq_close", "qfq_low", "suspended", "sell_blocked"},
        "company_replay_session",
    )
    if row["trade_date"] != day.isoformat():
        raise ValueError("company replay settlement session date mismatch")
    raw_close, qfq_close, qfq_low = _price(row["raw_close"]), _price(row["qfq_close"]), _price(row["qfq_low"])
    if qfq_low is not None and qfq_close is not None and qfq_low > qfq_close:
        raise ValueError("company replay low exceeds the comparable close")
    suspended = _flag(row, "suspended")
    return _Session(
        qfq_close, qfq_low, raw_close, _price(row["raw_reference"]), suspended,
        _untradable(suspended, _flag(row, "sell_blocked"), raw_close),
    )


def _returns(
    entry: _Entry, sessions: tuple[_Session, ...], intervals: tuple[int, ...],
) -> tuple[float, ...] | None:
    if entry.tradable is not True or entry.anchor_qfq is None:
        return None
    previous: Decimal | None = entry.qfq_close
    result: list[float] = []
    for offset, session in enumerate(sessions, start=1):
        # Carry only for a positively identified inability to sell. A carried
        # valuation cannot supply a missing label, a low or a trading status.
        if session.qfq_close is not None or session.untradable is not True:
            previous = session.qfq_close
        if offset not in intervals:
            continue
        if previous is None or session.untradable is None:
            return None
        value = float(previous / entry.anchor_qfq - 1)
        if not math.isfinite(value):
            raise ValueError("company replay return out of range")
        result.append(value)
    return tuple(result)


def _benchmark(
    observations: Mapping[str, _Evidence], codes: tuple[str, ...],
) -> tuple[float, ...] | None:
    members: list[tuple[float, ...]] = []
    for code in codes:
        record = observations[code]
        if record.entry.tradable is False:
            continue
        if record.returns is None:
            return None
        members.append(record.returns)
    if not members:
        return None
    return tuple(math.fsum(value / len(members) for value in period) for period in zip(*members, strict=True))


def _hit(record: _Evidence, target: PredictionTarget, intervals: tuple[int, ...]) -> bool | None:
    first = record.sessions[0]
    if target.strategy is Strategy.TOMORROW and first.suspended is None:
        return None
    outcome = EvaluatePredictionTarget(
        target, record.entry.qfq_close, tuple(record.sessions[offset - 1].qfq_close for offset in intervals),
        confirmed_suspended=first.suspended is True, next_raw_reference=first.raw_reference, next_raw_close=first.raw_close,
    )
    return None if outcome is TargetOutcome.PENDING else outcome is TargetOutcome.HIT


def _severe_loss(record: _Evidence, strategy: Strategy) -> bool | None:
    entry = record.entry
    if entry.tradable is not True or entry.anchor_qfq is None or entry.atr20_qfq is None:
        return None
    low = entry.anchor_qfq  # The signal day ends at the anchor. Its earlier low is ineligible.
    for session in record.sessions:
        if session.qfq_low is None:
            return None
        low = min(low, session.qfq_low)
    return IsSevereLoss(
        "tomorrow" if strategy is Strategy.TOMORROW else "d25", float((low - entry.anchor_qfq) / entry.atr20_qfq),
    )


def _outcome(
    code: str, record: _Evidence, target: PredictionTarget, intervals: tuple[int, ...],
    benchmark: tuple[float, ...] | None,
) -> CompanyReplayOutcome:
    exits = tuple(record.sessions[offset - 1].untradable for offset in intervals)
    excess = None
    if benchmark is not None and record.returns is not None:
        excess = tuple(value - average for value, average in zip(record.returns, benchmark, strict=True))
    return CompanyReplayOutcome(
        code=code, hit=_hit(record, target, intervals), entry_tradable=record.entry.tradable,
        exit_untradable=None if None in exits else any(exits),
        severe_loss=_severe_loss(record, target.strategy), pre_cost_excess_returns=excess,
    )


__all__ = ["RealCompanyReplayDay"]
