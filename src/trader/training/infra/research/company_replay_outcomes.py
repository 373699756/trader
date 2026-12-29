"""Verify published raw/qfq paths for strict replay and post-close prediction diagnostics."""

from __future__ import annotations

import sys
from collections import defaultdict
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, datetime, time
from decimal import Decimal
from fractions import Fraction
from zoneinfo import ZoneInfo

from trader.infra.serialization.fields import AsSequence, IsFiniteNumber
from trader.infra.settings.parser import Boolean, Integer, RequireExactKeys, RequireMapping, Text
from trader.recommendation.domain.outcomes.models import OutcomeHorizons
from trader.recommendation.domain.outcomes.prediction_target import (
    ComparableCloseReturn,
    EvaluatePredictionTarget,
    PredictionTarget,
)
from trader.recommendation.domain.outcomes.target_outcome import TargetOutcome
from trader.recommendation.domain.publication.models import Strategy
from trader.training.domain.evaluation.company_replay import (
    CompanyReplayDay,
    CompanyReplayOutcome,
    CompanyReplaySelection,
    FallbackPrediction,
    ReplayRankMember,
    ReplaySignal,
    ReplayStageCase,
    ReplayStageMetrics,
)
from trader.training.domain.evaluation.research_registration import IsSevereLoss

_SHANGHAI = ZoneInfo("Asia/Shanghai")


@dataclass(frozen=True)
class _Entry:
    qfq_close: Decimal | None
    anchor_qfq: Fraction | None
    tradable: bool | None
    atr20_qfq: Fraction | None
    raw_close: Decimal | None
    suspended: bool | None


@dataclass(frozen=True)
class _Session:
    qfq_close: Decimal | None
    qfq_low: Decimal | None
    raw_close: Decimal | None
    raw_reference: Decimal | None
    suspended: bool | None
    untradable: bool | None
    sell_blocked: bool | None


@dataclass(frozen=True)
class _Evidence:
    entry: _Entry
    sessions: tuple[_Session, ...]
    returns: tuple[Fraction, ...] | None
    hit: bool | None
    close_return_pct: Fraction | None

    @property
    def down_five(self) -> bool | None:
        return None if self.close_return_pct is None else self.close_return_pct <= -5


def _conflict(left: Decimal | bool | None, right: Decimal | bool | None) -> bool:
    return left is not None and right is not None and left != right


def _invalid_low(low: Decimal | None, close: Decimal | None) -> bool:
    return low is not None and close is not None and low > close


def _check_overlap(previous: _Session, current: _Entry | _Session) -> None:
    if (
        _conflict(previous.raw_close, current.raw_close)
        or _conflict(previous.qfq_close, current.qfq_close)
        or _conflict(previous.suspended, current.suspended)
        or _invalid_low(previous.qfq_low, current.qfq_close)
        or isinstance(current, _Session) and (
            _conflict(previous.raw_reference, current.raw_reference)
            or _conflict(previous.qfq_low, current.qfq_low)
            or _conflict(previous.sell_blocked, current.sell_blocked)
            or _invalid_low(current.qfq_low, previous.qfq_close)
        )
    ):
        raise ValueError("company replay overlapping settlement observations conflict")


class CompanyReplayPriceLedger:
    """Compare overlapping windows of one ordered file without filling unknown values."""

    def __init__(self) -> None:
        self._days: dict[date, dict[tuple[str, str], tuple[_Session, ...]]] = {}

    def start_day(self, trade_date: date) -> None:
        # The current entry can still overlap an earlier window's last exit.
        for day in tuple(self._days):
            if day < trade_date:
                del self._days[day]

    def check(
        self, source: str, code: str, trade_date: date, entry: _Entry,
        horizons: tuple[date, ...], sessions: tuple[_Session, ...],
    ) -> None:
        key = source, code
        for previous in self._days.get(trade_date, {}).get(key, ()):
            _check_overlap(previous, entry)
        for day, session in zip(horizons, sessions, strict=True):
            observations = self._days.setdefault(day, {})
            prior = observations.get(key, ())
            if session in prior:
                continue
            # A partial row cannot erase a known fact from another signal.
            for previous in prior:
                _check_overlap(previous, session)
            observations[key] = (*prior, session)


def _entry_quotes(signals: tuple[ReplaySignal, ...], universe: set[str]) -> dict[str, ReplaySignal]:
    anchors = {signal.code: signal for signal in signals}
    if len(anchors) != len(signals) or not universe.issubset(anchors) or any(
        len(code) != 6 or not code.isascii() or not code.isdigit() or signal.source_time.utcoffset() is None
        for code, signal in anchors.items()
    ):
        raise ValueError("company replay entry quotes are invalid")
    return anchors


def _observations(
    raw: Mapping[str, object],
    trade_date: date,
    signal_identity: str,
    target: PredictionTarget,
    horizons: tuple[date, ...],
    evaluation_at: datetime,
    *,
    universe: set[str],
    anchors: Mapping[str, ReplaySignal],
    ledger: CompanyReplayPriceLedger | None,
) -> dict[str, _Evidence]:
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
    source = Text(raw, "source_identity")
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

    if ledger is not None:
        ledger.start_day(trade_date)
    observations: dict[str, _Evidence] = {}
    for item in _rows(raw, "outcomes", len(universe)):
        RequireExactKeys(item, {"code", "entry", "sessions"}, "company_replay_path")
        code = Text(item, "code")
        if code != item["code"] or code not in universe or code in observations:
            raise ValueError("company replay settlement member is unexpected or duplicated")
        entry = _entry(RequireMapping(item, "entry"), trade_date, anchors[code])
        sessions = tuple(
            _session(row, day)
            for row, day in zip(_rows(item, "sessions", len(horizons)), horizons, strict=True)
        )
        # Only strict settlement has a ledger and can use a carried valuation for a blocked exit.
        returns = None
        if ledger is not None:
            ledger.check(source, code, trade_date, entry, horizons, sessions)
            returns = _returns(entry, sessions, intervals)
        observations[code] = _evaluate(entry, sessions, target, intervals, returns=returns)
    return observations


def FallbackPredictions(
    raw: Mapping[str, object],
    trade_date: date,
    signal_identity: str,
    target: PredictionTarget,
    horizons: tuple[date, ...],
    evaluation_at: datetime,
    *,
    signals: tuple[ReplaySignal, ...],
) -> tuple[FallbackPrediction, ...]:
    """Check only the locked union of fallback seats, preserving signal order and unknown prices."""
    universe = {signal.code for signal in signals}
    anchors = _entry_quotes(signals, universe)
    close = datetime.combine(trade_date, time(15), _SHANGHAI)
    if not signals or any(
        signal.price is None or signal.source_time < close or signal.source_time.astimezone(_SHANGHAI).date() != trade_date
        for signal in signals
    ):
        raise ValueError("company replay fallback requires same-day closing quotes")
    observations = _observations(
        raw, trade_date, signal_identity, target, horizons, evaluation_at,
        universe=universe, anchors=anchors, ledger=None,
    )
    predictions = []
    for signal in signals:
        record = observations[signal.code]
        change = record.close_return_pct
        predictions.append(FallbackPrediction(
            signal.code, record.hit, float(change) if change is not None else None, record.down_five,
        ))
    return tuple(predictions)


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
    ledger: CompanyReplayPriceLedger,
    signals: tuple[ReplaySignal, ...],
) -> CompanyReplayDay:
    """Use all future sessions through maturity, including D+1 for D25 path risk.

    Benchmark eligibility and fixed seats originate solely from the blind replay.
    The settlement file cannot supply winners, weights, hits or returns.
    """
    selected = {code for selection in selections for code in selection.fixed}
    universe = selected.union(benchmark_codes)
    if len(set(benchmark_codes)) != len(benchmark_codes) or any(
        len(code) != 6 or not code.isascii() or not code.isdigit() for code in benchmark_codes
    ):
        raise ValueError("company replay benchmark population is invalid")
    anchors = _entry_quotes(signals, universe)
    if not selections or {row.code for row in signals if row.stage == "fixed"} != set(selections[0].fixed):
        raise ValueError("company replay fixed stages differ from baseline seats")
    observations = _observations(
        raw, trade_date, signal_identity, target, horizons, evaluation_at,
        universe=universe, anchors=anchors, ledger=ledger,
    )

    intervals = OutcomeHorizons(target.strategy)
    benchmark = _benchmark(observations, benchmark_codes)
    retained = tuple(
        row for row in signals if row.stage == "fixed" or row.rank_before_board in range(1, 21)
    )
    compared = selected.union(row.code for row in retained)
    outcomes = {
        code: _outcome(code, record, target, intervals, benchmark)
        for code, record in observations.items() if code in compared
    }
    members = []
    for signal in retained:
        record = observations.get(signal.code)
        change = record.close_return_pct if record else None
        adverse = _adverse_move(record) if record else None
        members.append(ReplayRankMember(
            signal, outcomes.get(signal.code), float(change) if change is not None else None,
            record.down_five if record else None,
            float(adverse * 100 / record.entry.anchor_qfq)
            if adverse is not None and record and record.entry.anchor_qfq is not None else None,
        ))
    return CompanyReplayDay(
        trade_date, selections,
        tuple(outcomes[code] for code in sorted(selected)),
        _stages(trade_date, signals, observations),
        tuple(members),
    )


def _stages(
    trade_date: date, signals: tuple[ReplaySignal, ...], observations: Mapping[str, _Evidence],
) -> tuple[ReplayStageMetrics, ...]:
    groups: defaultdict[tuple[str, str | None], list[_Evidence | None]] = defaultdict(list)
    cases: defaultdict[tuple[str, str | None], list[ReplayStageCase]] = defaultdict(list)
    for signal in signals:
        # A hard rejection outside both the benchmark and the four seat lists has no outcome evidence.
        record = observations.get(signal.code)
        groups[signal.stage, signal.detail].append(record)
        if record is None or record.hit is None or record.close_return_pct is None:
            continue
        qualifies = record.down_five if signal.stage == "fixed" else record.hit
        if qualifies:
            cases[signal.stage, signal.detail].append(ReplayStageCase(
                signal, float(record.close_return_pct), record.hit, record.entry.tradable,
            ))
    return tuple(
        ReplayStageMetrics(
            trade_date, stage, detail, len(rows),
            sum(row is not None and row.hit is True for row in rows),
            sum(row is None or row.hit is None for row in rows),
            sum(row is not None and row.down_five is True for row in rows),
            sum(row is None or row.down_five is None for row in rows),
            tuple(cases[stage, detail]),
        )
        for (stage, detail), rows in sorted(groups.items(), key=lambda pair: (pair[0][0], pair[0][1] or ""))
    )


def _rows(raw: Mapping[str, object], key: str, count: int) -> tuple[Mapping[str, object], ...]:
    items = AsSequence(raw[key])
    if items is None or len(items) != count:
        raise ValueError(f"company replay settlement requires the complete {key} list")
    return tuple(RequireMapping({"row": item}, "row") for item in items)


def _price(value: object, *, allow_zero: bool = False) -> Decimal | None:
    if value is None:
        return None
    try:
        if not IsFiniteNumber(value) or value < 0 or (value == 0 and not allow_zero):
            raise ValueError("company replay price is invalid")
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


def _entry(row: Mapping[str, object], day: date, signal: ReplaySignal) -> _Entry:
    RequireExactKeys(
        row, {"trade_date", "raw_close", "qfq_close", "suspended", "buy_blocked"}, "company_replay_entry",
    )
    if row["trade_date"] != day.isoformat():
        raise ValueError("company replay entry date mismatch")
    raw_close = _price(row["raw_close"])
    qfq_close = _price(row["qfq_close"])
    suspended = _flag(row, "suspended")
    blocked = _untradable(suspended, _flag(row, "buy_blocked"), raw_close)
    # Only the blinded quote can establish the entry. The close pair supplies
    # the adjustment factor, and the target label still uses the signal close.
    raw_anchor = _price(signal.price)
    if signal.source_time >= datetime.combine(day, time(15), _SHANGHAI) and _conflict(raw_anchor, raw_close):
        raise ValueError("company replay closing quote differs from the signal raw close")
    anchor = None
    if raw_anchor is not None and raw_close is not None and qfq_close is not None:
        anchor = Fraction(raw_anchor) * Fraction(qfq_close) / Fraction(raw_close)
    atr = None
    if anchor is not None and signal.atr20_pct is not None and signal.atr20_pct > 0:
        atr = anchor * Fraction(str(signal.atr20_pct)) / 100
    return _Entry(qfq_close, anchor, None if blocked is None else not blocked, atr, raw_close, suspended)


def _session(row: Mapping[str, object], day: date) -> _Session:
    RequireExactKeys(
        row, {"trade_date", "raw_close", "raw_reference", "qfq_close", "qfq_low", "suspended", "sell_blocked"},
        "company_replay_session",
    )
    if row["trade_date"] != day.isoformat():
        raise ValueError("company replay settlement session date mismatch")
    raw_close, qfq_close, qfq_low = _price(row["raw_close"]), _price(row["qfq_close"]), _price(row["qfq_low"])
    if _invalid_low(qfq_low, qfq_close):
        raise ValueError("company replay low exceeds the comparable close")
    suspended = _flag(row, "suspended")
    sell_blocked = _flag(row, "sell_blocked")
    return _Session(
        qfq_close, qfq_low, raw_close, _price(row["raw_reference"], allow_zero=True), suspended,
        _untradable(suspended, sell_blocked, raw_close), sell_blocked,
    )


def _returns(
    entry: _Entry, sessions: tuple[_Session, ...], intervals: tuple[int, ...],
) -> tuple[Fraction, ...] | None:
    if entry.tradable is not True or entry.anchor_qfq is None:
        return None
    previous: Decimal | None = entry.qfq_close
    result: list[Fraction] = []
    for offset, session in enumerate(sessions, start=1):
        # Carry only for a positively identified inability to sell. A carried
        # valuation cannot supply a missing label, a low or a trading status.
        if session.qfq_close is not None or session.untradable is not True:
            previous = session.qfq_close
        if offset not in intervals:
            continue
        if previous is None or session.untradable is None:
            return None
        value = Fraction(previous) / entry.anchor_qfq - 1
        if abs(value) > sys.float_info.max:
            raise ValueError("company replay return out of range")
        result.append(value)
    return tuple(result)


def _benchmark(
    observations: Mapping[str, _Evidence], codes: tuple[str, ...],
) -> tuple[Fraction, ...] | None:
    members: list[tuple[Fraction, ...]] = []
    for code in codes:
        record = observations[code]
        if record.entry.tradable is False:
            continue
        if record.returns is None:
            return None
        members.append(record.returns)
    if not members:
        return None
    # Subtract the tradable mean and costs before any rounding at the reporting boundary.
    return tuple(sum(period, Fraction()) / len(members) for period in zip(*members, strict=True))


def _evaluate(
    entry: _Entry, sessions: tuple[_Session, ...], target: PredictionTarget, intervals: tuple[int, ...],
    *, returns: tuple[Fraction, ...] | None,
) -> _Evidence:
    first = sessions[0]
    exits = tuple(sessions[offset - 1] for offset in intervals)
    closes = tuple(item.qfq_close for item in exits)
    outcome = EvaluatePredictionTarget(
        target, entry.qfq_close, closes,
        confirmed_suspended=first.suspended is True, next_raw_reference=first.raw_reference, next_raw_close=first.raw_close,
    )
    change = ComparableCloseReturn(entry.qfq_close, closes, sessions=len(intervals))
    if outcome is TargetOutcome.PENDING and change is not None:
        # Even a zero-volume day with unknown suspension cannot price the benchmark on conflicting evidence.
        return _Evidence(entry, sessions, None, None, None)
    if (
        entry.suspended is not False or entry.raw_close is None
        or any(item.suspended is None for item in exits)
        or target.strategy is Strategy.D25 and any(item.raw_close is None for item in exits)
    ):
        return _Evidence(entry, sessions, returns, None, None)
    hit = None if outcome is TargetOutcome.PENDING else outcome is TargetOutcome.HIT
    return _Evidence(entry, sessions, returns, hit, None if change is None else change * 100)


def _adverse_move(record: _Evidence) -> Fraction | None:
    entry = record.entry
    if entry.tradable is not True or entry.anchor_qfq is None:
        return None
    low = entry.anchor_qfq  # The signal day ends at the anchor. Its earlier low is ineligible.
    for session in record.sessions:
        if session.qfq_low is None:
            return None
        low = min(low, Fraction(session.qfq_low))
    return low - entry.anchor_qfq


def _severe_loss(record: _Evidence, strategy: Strategy) -> bool | None:
    move = _adverse_move(record)
    atr = record.entry.atr20_qfq
    if move is None or atr is None:
        return None
    return IsSevereLoss("tomorrow" if strategy is Strategy.TOMORROW else "d25", float(move / atr))


def _outcome(
    code: str, record: _Evidence, target: PredictionTarget, intervals: tuple[int, ...],
    benchmark: tuple[Fraction, ...] | None,
) -> CompanyReplayOutcome:
    exits = tuple(record.sessions[offset - 1].untradable for offset in intervals)
    excess = None
    if benchmark is not None and record.returns is not None:
        excess = tuple(value - average for value, average in zip(record.returns, benchmark, strict=True))
    return CompanyReplayOutcome(
        code=code, hit=record.hit, entry_tradable=record.entry.tradable,
        exit_untradable=None if None in exits else any(exits),
        severe_loss=_severe_loss(record, target.strategy), pre_cost_excess_returns=excess,
    )


__all__ = ["CompanyReplayPriceLedger", "FallbackPredictions", "RealCompanyReplayDay"]
