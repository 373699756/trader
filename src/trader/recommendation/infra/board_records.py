"""Read and publish immutable research boards, separate from production freezes."""

from __future__ import annotations

import json
from collections import Counter
from datetime import date, datetime, time
from pathlib import Path
from zoneinfo import ZoneInfo

from trader.infra.atomic_files.json import SyncDirectory
from trader.infra.regular_file import ReadRegularFile
from trader.infra.serialization.canonical_codec import CanonicalDigest, CanonicalText, EncodeCanonicalValue
from trader.infra.serialization.fields import IsFiniteNumber, IsInteger, IsSha256Text
from trader.infra.serialization.research_trace_validation import (
    Integer,
    ListValue,
    ObjectValue,
    OptionalText,
    Strings,
    Text,
)
from trader.infra.serialization.sealing import PublishImmutable
from trader.recommendation.application.research_boards import V8Anchor, V8Close, V8Result
from trader.recommendation.domain.market.models import Board
from trader.recommendation.domain.outcomes.prediction_target import ParsePredictionTargetIdentity, PredictionTarget
from trader.recommendation.domain.publication.freeze_identity import PredictionTargetSuffix
from trader.recommendation.domain.publication.models import ScoredDisposition, Strategy
from trader.recommendation.domain.v6_ranking import V6_BASE_PROFILES, V6Ranking, V6Seat, V6Weights, WeightedRank
from trader.recommendation.domain.v8 import V8_UNIVERSE_SIZE, V8_WEIGHT_SHA256, V8Basket, V8Exit, V8Position
from trader.recommendation.domain.v9 import V9Candidate, V9Ranking, V9Score, V9Seat, V9WeightedRank
from trader.recommendation.infra.v6_settings import ParseV6Weights

_SHANGHAI = ZoneInfo("Asia/Shanghai")
_MAX_BYTES = 64 * 1024
_MAX_ENTRIES = 32_768


class BoardRecordError(ValueError):
    """Short diagnostics suitable for the research board's status."""


def _v6_payload(result: V6Ranking) -> dict[str, object]:
    """Omit unobserved evidence without inferring it from today's settings."""
    raw = ObjectValue(EncodeCanonicalValue(result), "result")
    if result.weights is None:
        del raw["weights"]
    if result.veto_count is None:
        del raw["veto_count"]
    if result.generated_at is None:
        del raw["generated_at"]
    if result.percentile_count is None:
        del raw["percentile_count"]
    for item in ListValue(raw["seats"], "seats"):
        seat = ObjectValue(item, "seat")
        for key in ("v5_probability", "v5_percentile"):
            if seat[key] is None:
                del seat[key]
        if not seat["voter_downside"] and not seat["voter_neutral"]:
            del seat["voter_downside"], seat["voter_neutral"]
    return raw


def _encode(identity: str, result: V6Ranking | V8Result | V9Ranking) -> bytes:
    raw = _v6_payload(result) if isinstance(result, V6Ranking) else EncodeCanonicalValue(result)
    payload = {"identity": identity, "result": raw}
    return CanonicalText({"payload": payload, "sha256": CanonicalDigest(payload)}).encode("utf-8")


def _decode(content: bytes) -> tuple[str, dict[str, object]]:
    if len(content) > _MAX_BYTES:
        raise ValueError("record_too_large")
    envelope = ObjectValue(json.loads(content), "record")
    payload = ObjectValue(envelope.get("payload"), "payload")
    if (
        set(envelope) != {"payload", "sha256"}
        or set(payload) != {"identity", "result"}
        or Text(envelope, "sha256") != CanonicalDigest(payload)
        or CanonicalText(envelope).encode("utf-8") != content
    ):
        raise ValueError("record_identity_mismatch")
    return Text(payload, "identity"), ObjectValue(payload["result"], "result")


def _number(
    raw: dict[str, object], key: str, *, low: float = -float("inf"), high: float = float("inf"),
) -> float:
    value = raw.get(key)
    if not IsFiniteNumber(value) or not low <= value <= high:
        raise ValueError("invalid_number")
    return float(value)


def _stamp(raw: dict[str, object], key: str) -> datetime:
    at = datetime.fromisoformat(Text(raw, key))
    if at.utcoffset() is None:
        raise ValueError("missing_time_zone")
    return at.astimezone(_SHANGHAI)


def _code(raw: dict[str, object]) -> str:
    code = Text(raw, "code")
    if not (len(code) == 6 and code.isascii() and code.isdigit()):
        raise ValueError("invalid_stock_code")
    return code


def _voter_probabilities(raw: dict[str, object], key: str) -> tuple[float, ...]:
    if key not in raw:
        return ()
    values = ListValue(raw[key], key)
    if len(values) != 3 or not all(IsFiniteNumber(value) for value in values):
        raise ValueError("invalid_voter_probabilities")
    return tuple(float(value) for value in values if IsFiniteNumber(value))


def _seat(raw: dict[str, object], *, include_v5: bool) -> V6Seat:
    board = Board(Text(raw, "board"))
    disposition = ScoredDisposition(Text(raw, "disposition"))
    price = _number(raw, "price")
    if board is Board.UNSUPPORTED or disposition is ScoredDisposition.REJECT or price <= 0:
        raise ValueError("invalid_seat")
    return V6Seat(
        code=_code(raw), board=board.value, industry=Text(raw, "industry"),
        price=price, amount=_number(raw, "amount", low=0), quote_source_time=_stamp(raw, "quote_source_time"),
        local_score=_number(raw, "local_score", low=0, high=100),
        v1_probability=_number(raw, "v1_probability", low=0, high=1),
        v2_probability=_number(raw, "v2_probability", low=0, high=1),
        v3_probability=_number(raw, "v3_probability", low=0, high=1),
        v3_ranking_score=_number(raw, "v3_ranking_score", low=0, high=100),
        v5_probability=_number(raw, "v5_probability", low=0, high=1) if include_v5 else None,
        voter_downside=_voter_probabilities(raw, "voter_downside"),
        voter_neutral=_voter_probabilities(raw, "voter_neutral"),
        disposition=disposition.value, execution_gate=OptionalText(raw.get("execution_gate")),
        rank=Integer(raw, "rank"), score=_number(raw, "score", low=0, high=100),
        local_percentile=_number(raw, "local_percentile", low=0, high=100),
        v1_percentile=_number(raw, "v1_percentile", low=0, high=100),
        v2_percentile=_number(raw, "v2_percentile", low=0, high=100),
        v3_percentile=_number(raw, "v3_percentile", low=0, high=100),
        v5_percentile=_number(raw, "v5_percentile", low=0, high=100) if include_v5 else None,
    )


def _verify_v6_scores(seats: tuple[V6Seat, ...], common: int, weights: V6Weights | None) -> None:
    # A float score can hide differences in the exact weighted ranks.
    coefficients = weights.coefficients() if weights is not None else None
    scale = 2 * max(1, common - 1)
    order: list[tuple[float, str]] = []
    for seat in seats:
        if coefficients is None:
            order.append((-seat.score, seat.code))
            continue
        percentiles: tuple[float, ...] = (
            seat.local_percentile, seat.v1_percentile, seat.v2_percentile, seat.v3_percentile,
        )
        if seat.v5_percentile is not None:
            percentiles += (seat.v5_percentile,)
        ranks = tuple(round(value * scale / 100) for value in percentiles)
        if any(
            value != (50 if common == 1 else rank * 100 / scale)
            for value, rank in zip(percentiles, ranks, strict=True)
        ):
            raise ValueError("invalid_v6_percentile")
        weighted = WeightedRank(coefficients, ranks if seat.v5_percentile is not None else (*ranks, 0))
        if seat.score != weighted * 100 / (scale * sum(coefficients)):
            raise ValueError("invalid_v6_score")
        order.append((-weighted, seat.code))
    if order != sorted(order):
        raise ValueError("invalid_v6_order")


def _v6(content: bytes, strategy: Strategy, day: date) -> tuple[V6Ranking, PredictionTarget]:
    identity, raw = _decode(content)
    target = ParsePredictionTargetIdentity(identity)
    if target is None or target.strategy is not strategy or target.identity != identity:
        raise ValueError("record_identity_mismatch")
    observed_at = _stamp(raw, "observed_at")
    generated_at = _stamp(raw, "generated_at") if "generated_at" in raw else None
    population = Integer(raw, "population_count")
    common = Integer(raw, "common_count")
    veto_count = Integer(raw, "veto_count") if "veto_count" in raw else None
    percentile_count = Integer(raw, "percentile_count") if "percentile_count" in raw else None
    remaining = common - (veto_count or 0)
    weights = ParseV6Weights(raw["weights"]) if "weights" in raw else None
    profiles = weights.profiles if weights is not None else V6_BASE_PROFILES
    include_v5 = "v5" in profiles
    versions = Strings(raw.get("source_versions"), "source_versions")
    counts = ListValue(raw.get("source_counts"), "source_counts")
    seats = tuple(
        _seat(ObjectValue(item, "seat"), include_v5=include_v5) for item in ListValue(raw.get("seats"), "seats")
    )
    if (
        len(counts) != len(profiles) or len(versions) != len(profiles)
        or observed_at < datetime.combine(day, time(15), tzinfo=_SHANGHAI)
        or (generated_at is None) != (percentile_count is None)
        or (generated_at is not None and (
            generated_at < observed_at or percentile_count != common or veto_count is None or weights is None
        ))
        or common < 1 or not 0 <= remaining <= common
        or not (1 if remaining else 0) <= len(seats) <= min(6, remaining)
        or any(bool(seat.voter_downside) != (veto_count is not None) for seat in seats)
        or any(seat.downside_votes >= 2 for seat in seats if seat.voter_downside)
        or len({seat.code for seat in seats}) != len(seats)
        or max(Counter(seat.board for seat in seats).values(), default=0) > 4
        or any(seat.rank != rank or seat.quote_source_time > observed_at or seat.quote_source_time.date() != day
               for rank, seat in enumerate(seats, 1))
    ):
        raise ValueError("invalid_v6_ranking")
    # Frozen pre-change votes affected both admission and the ranking population.
    # Verify their recorded scores on that basis without assigning new evidence.
    _verify_v6_scores(seats, remaining if percentile_count is None else percentile_count, weights)
    prefix = f"freeze:{target.strategy.value}:{day.isoformat()}:local:"
    for version, profile in zip(versions, profiles, strict=True):
        suffix = PredictionTargetSuffix(
            target.strategy, target.identity, profile if target.strategy is Strategy.TOMORROW else None,
        )
        sequence = version.removeprefix(prefix).removesuffix(suffix)
        if not sequence.isascii() or not sequence.isdigit() or version != prefix + sequence + suffix:
            raise ValueError("invalid_v6_source_identity")
    source_counts: list[int] = []
    for count in counts:
        if not IsInteger(count) or not common <= count <= population:
            raise ValueError("invalid_source_counts")
        source_counts.append(count)
    result = V6Ranking(
        target.strategy, day, observed_at, population, common,
        tuple(source_counts), tuple(versions), seats, weights=weights, veto_count=veto_count,
        percentile_count=percentile_count, generated_at=generated_at,
    )
    if raw != _v6_payload(result):
        raise ValueError("invalid_v6_fields")
    return result, target


def _v6_for_target(content: bytes, target: PredictionTarget, day: date) -> V6Ranking:
    result, original = _v6(content, target.strategy, day)
    if original != target:
        raise ValueError("record_identity_mismatch")
    return result


def _position(raw: dict[str, object]) -> V8Position:
    return V8Position(
        code=_code(raw), industry=Text(raw, "industry"), rank=Integer(raw, "rank"),
        score=_number(raw, "score"), weight=_number(raw, "weight"), reason=Text(raw, "reason"),
        price=_number(raw, "price"),
    )


def _exit(raw: dict[str, object]) -> V8Exit:
    return V8Exit(code=_code(raw), reason=Text(raw, "reason"))


def _close(raw: dict[str, object], day: date, positions: tuple[V8Position, ...], observed: datetime) -> V8Close:
    digest = Text(raw, "capture_digest")
    signal = _stamp(raw, "signal_at") if raw.get("signal_at") is not None else None
    cutoff = datetime.combine(day, time(15), tzinfo=_SHANGHAI)
    anchors = []
    for item in ListValue(raw.get("anchors"), "anchors"):
        fields = ObjectValue(item, "anchor")
        stamp = _stamp(fields, "source_time")
        board = Board(Text(fields, "board"))
        if not cutoff <= stamp <= observed or stamp.date() != day or board is Board.UNSUPPORTED:
            raise ValueError("invalid_v8_anchor")
        anchors.append(V8Anchor(_code(fields), Text(fields, "name"), board.value, stamp, _number(fields, "pct_change")))
    if (
        not IsSha256Text(digest) or not positions
        or (signal is not None and (signal.date() != day or signal >= cutoff))
        or tuple(item.code for item in anchors) != tuple(row.code for row in positions)
    ):
        raise ValueError("invalid_v8_close")
    tomorrow = ParsePredictionTargetIdentity(Text(raw, "tomorrow_target"))
    d25 = ParsePredictionTargetIdentity(Text(raw, "d25_target"))
    if tomorrow is None or tomorrow.strategy is not Strategy.TOMORROW or d25 is None or d25.strategy is not Strategy.D25:
        raise ValueError("invalid_v8_targets")
    return V8Close(digest, signal, tuple(anchors), tomorrow.identity, d25.identity)


def _v8(content: bytes, day: date) -> V8Result:
    identity, raw = _decode(content)
    if identity != V8_WEIGHT_SHA256:
        raise ValueError("record_identity_mismatch")
    basket = ObjectValue(raw.get("basket"), "basket")
    positions = tuple(_position(ObjectValue(x, "position")) for x in ListValue(basket.get("positions"), "positions"))
    exits = tuple(_exit(ObjectValue(x, "exit")) for x in ListValue(basket.get("exits"), "exits"))
    universe = Integer(basket, "universe_size")
    observed_at = _stamp(raw, "observed_at")
    generated_at = _stamp(raw, "generated_at")
    source = Text(raw, "source_hash")
    previous = OptionalText(raw.get("previous_date"))
    prior = date.fromisoformat(previous) if previous else None
    ranks = [item.rank for item in positions if item.rank]
    if (
        not IsSha256Text(source)
        or not datetime.combine(day, time(15), tzinfo=_SHANGHAI) <= observed_at <= generated_at
        or (prior is not None and prior >= day)
        or not 1 <= universe <= V8_UNIVERSE_SIZE
        or len(positions) > min(5, universe) or len(exits) > 5
        or len({item.code for item in positions} | {item.code for item in exits}) != len(positions) + len(exits)
        or len(ranks) != len(set(ranks))
        or any(count > 3 for count in Counter(item.industry for item in positions).values())
        or any(item.reason not in {"ineligible", "outside_universe", "industry_limit", "outside_top50"} for item in exits)
    ):
        raise ValueError("invalid_v8_basket")
    for item in positions:
        if (
            item.price <= 0 or item.weight != 1.0 / len(positions)
            or item.reason not in {"new_entry", "restricted_hold", "retained_top50"}
            or not 0 <= item.rank <= universe
            or (item.rank == 0) != (item.reason == "restricted_hold")
            or (item.reason == "retained_top50" and item.rank > 50)
        ):
            raise ValueError("invalid_v8_position")
    close = _close(ObjectValue(raw.get("close"), "close"), day, positions, observed_at)
    result = V8Result(day, observed_at, generated_at, source, prior, V8Basket(positions, exits, universe), close)
    if raw != EncodeCanonicalValue(result):
        raise ValueError("invalid_v8_fields")
    return result


def _v9_seat(raw: dict[str, object]) -> V9Seat:
    row = ObjectValue(raw.get("candidate"), "candidate")
    candidate = V9Candidate(
        code=_code(row), name=Text(row, "name"), board=Board(Text(row, "board")).value,
        industry=Text(row, "industry"), price=_number(row, "price"), amount=_number(row, "amount"),
        quote_source_time=_stamp(row, "quote_source_time"),
        disposition=ScoredDisposition(Text(row, "disposition")).value,
        execution_gate=OptionalText(row.get("execution_gate")),
        predicted_return=_number(row, "predicted_return"), rank_score=_number(row, "rank_score"),
        risk_probability=_number(row, "risk_probability", low=0, high=1),
    )
    if (
        candidate.price <= 0 or candidate.amount <= 0 or candidate.board == Board.UNSUPPORTED.value
        or candidate.disposition == ScoredDisposition.REJECT.value
    ):
        raise ValueError("invalid_v9_seat")
    return V9Seat(
        candidate, Integer(raw, "rank"), _number(raw, "score", low=0, high=100),
        _number(raw, "return_percentile", low=0, high=100),
        _number(raw, "rank_percentile", low=0, high=100), _number(raw, "safety_percentile", low=0, high=100),
    )


def _v9(content: bytes, strategy: Strategy, day: date) -> V9Ranking:
    identity, raw = _decode(content)
    target = ParsePredictionTargetIdentity(identity)
    seats = tuple(_v9_seat(ObjectValue(row, "seat")) for row in ListValue(raw.get("seats"), "seats"))
    result = V9Ranking(
        strategy, day, identity, _stamp(raw, "observed_at"), _stamp(raw, "generated_at"), _stamp(raw, "trained_at"),
        date.fromisoformat(Text(raw, "source_cutoff")), Text(raw, "model_hash"), Text(raw, "source_hash"),
        Integer(raw, "population_count"), Integer(raw, "common_count"), seats,
    )
    close = datetime.combine(day, time(15), tzinfo=_SHANGHAI)
    if (
        target is None or target.strategy is not strategy or target.identity != identity
        or raw != EncodeCanonicalValue(result)
        or not IsSha256Text(result.source_hash) or not IsSha256Text(result.model_hash)
        or result.source_cutoff >= day or result.observed_at.date() != day
        or not datetime.combine(result.source_cutoff, time(15), tzinfo=_SHANGHAI) <= result.trained_at <= close
        or not close <= result.observed_at <= result.generated_at
        or not 1 <= len(seats) <= 6 or not len(seats) <= result.common_count <= result.population_count
        or len({seat.code for seat in seats}) != len(seats)
        or any(n > 4 for n in Counter(seat.candidate.board for seat in seats).values())
    ):
        raise ValueError("invalid_v9_result")
    scale = 2 * max(1, result.common_count - 1)
    order = []
    for index, seat in enumerate(seats, 1):
        if seat.rank != index or not close <= seat.quote_source_time <= result.observed_at:
            raise ValueError("invalid_v9_rank")
        values = (seat.return_percentile, seat.rank_percentile, seat.safety_percentile)
        ranks = tuple(round(value * scale / 100) for value in values)
        if any(
            rank * 100 / scale != value or (result.common_count == 1 and rank != 1)
            for value, rank in zip(values, ranks, strict=True)
        ):
            raise ValueError("invalid_v9_percentile")
        weighted = V9WeightedRank(*ranks)
        if seat.score != V9Score(weighted, scale):
            raise ValueError("invalid_v9_score")
        order.append((-weighted, seat.code))
    if order != sorted(order):
        raise ValueError("invalid_v9_order")
    return result


def _read(path: Path) -> bytes | None:
    try:
        return ReadRegularFile(path, maximum_bytes=_MAX_BYTES)
    except FileNotFoundError:
        return None


def _publish(path: Path, content: bytes) -> bytes:
    if PublishImmutable(path, content):
        SyncDirectory(path.parent)
    # A concurrent process may have won. Only return the verified winning bytes.
    winner = _read(path)
    if winner is None:
        raise OSError("missing_publication")
    return winner


_INVALID = (TypeError, ValueError, OverflowError, RecursionError)


class BoardRecords:
    """One immutable file per day and board. Reads do not create directories."""

    def __init__(self, root: Path) -> None:
        self._root = root

    def _v6_path(self, strategy: Strategy, day: date) -> Path:
        return self._root / "v6" / strategy.value / f"{day.isoformat()}.json"

    def _v8_path(self, day: date) -> Path:
        return self._root / "v8" / f"{day.isoformat()}.json"

    def read_v6_history(self, strategy: Strategy, day: date) -> tuple[V6Ranking, PredictionTarget] | None:
        try:
            content = _read(self._v6_path(strategy, day))
            return _v6(content, strategy, day) if content is not None else None
        except _INVALID as exc:
            raise BoardRecordError("v6_record_invalid") from exc
        except OSError as exc:
            raise BoardRecordError("v6_record_unavailable") from exc

    def read_v6(self, target: PredictionTarget, day: date) -> V6Ranking | None:
        saved = self.read_v6_history(target.strategy, day)
        if saved is None:
            return None
        result, original = saved
        if original != target:
            raise BoardRecordError("v6_record_invalid")
        return result

    def publish_v6(self, target: PredictionTarget, result: V6Ranking) -> V6Ranking:
        try:
            if result.generated_at is None or result.percentile_count != result.common_count:
                raise ValueError("v6_generation_and_common_percentiles_required")
            content = _encode(target.identity, result)
            _v6_for_target(content, target, result.trade_date)
            winner = _publish(self._v6_path(target.strategy, result.trade_date), content)
            return _v6_for_target(winner, target, result.trade_date)
        except _INVALID as exc:
            raise BoardRecordError("v6_record_invalid") from exc
        except OSError as exc:
            raise BoardRecordError("v6_record_unavailable") from exc

    def read_v8(self, day: date) -> V8Result | None:
        try:
            content = _read(self._v8_path(day))
            return _v8(content, day) if content is not None else None
        except _INVALID as exc:
            raise BoardRecordError("v8_record_invalid") from exc
        except OSError as exc:
            raise BoardRecordError("v8_record_unavailable") from exc

    def publish_v8(self, result: V8Result) -> V8Result:
        try:
            content = _encode(V8_WEIGHT_SHA256, result)
            _v8(content, result.trade_date)
            return _v8(_publish(self._v8_path(result.trade_date), content), result.trade_date)
        except _INVALID as exc:
            raise BoardRecordError("v8_record_invalid") from exc
        except OSError as exc:
            raise BoardRecordError("v8_record_unavailable") from exc

    def read_v9(self, strategy: Strategy, day: date) -> V9Ranking | None:
        try:
            content = _read(self._root / "v9" / strategy.value / f"{day.isoformat()}.json")
            return _v9(content, strategy, day) if content is not None else None
        except _INVALID as exc:
            raise BoardRecordError("v9_record_invalid") from exc
        except OSError as exc:
            raise BoardRecordError("v9_record_unavailable") from exc

    def publish_v9(self, result: V9Ranking) -> V9Ranking:
        try:
            content = _encode(result.target_identity, result)
            _v9(content, result.strategy, result.trade_date)
            path = self._root / "v9" / result.strategy.value / f"{result.trade_date.isoformat()}.json"
            return _v9(_publish(path, content), result.strategy, result.trade_date)
        except _INVALID as exc:
            raise BoardRecordError("v9_record_invalid") from exc
        except OSError as exc:
            raise BoardRecordError("v9_record_unavailable") from exc

    def dates(self, strategy: Strategy | None = None, *, v9: bool = False) -> tuple[date, ...]:
        lane = ("v9" if v9 else "v6") if strategy is not None else "v8"
        folder = self._root / lane / strategy.value if strategy is not None else self._root / lane
        dates = []
        try:
            for index, path in enumerate(folder.iterdir()):
                if index >= _MAX_ENTRIES:
                    raise BoardRecordError(f"{lane}_record_scan_limit")
                if path.suffix != ".json":
                    continue
                stamp = date.fromisoformat(path.stem)
                if stamp.isoformat() != path.stem:
                    raise BoardRecordError(f"{lane}_record_invalid")
                dates.append(stamp)
        except FileNotFoundError:
            return ()
        except BoardRecordError:
            raise
        except ValueError as exc:
            raise BoardRecordError(f"{lane}_record_invalid") from exc
        except OSError as exc:
            raise BoardRecordError(f"{lane}_record_unavailable") from exc
        return tuple(sorted(dates, reverse=True))

    def previous_v8(self, day: date) -> V8Result | None:
        prior = next((stamp for stamp in self.dates() if stamp < day), None)
        if prior is None:
            return None
        result = self.read_v8(prior)
        if result is None:
            raise BoardRecordError("v8_record_unavailable")
        return result


__all__ = ["BoardRecords", "BoardRecordError"]
