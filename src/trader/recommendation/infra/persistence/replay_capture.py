"""Bounded immutable replay files, written only by the research trace writer."""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime
from itertools import chain
from pathlib import Path

from trader.infra.atomic_files.json import SyncDirectory
from trader.infra.clock.shanghai import InShanghaiTime
from trader.infra.regular_file import OpenRegularFile, ReadRegularFile
from trader.infra.serialization.fields import IsSha256Text
from trader.infra.serialization.sealing import PublishImmutable
from trader.infra.settings.parser import Integer, RequireExactKeys, RequireMapping, Text
from trader.recommendation.domain.market.epochs import CompanyAdoption
from trader.recommendation.domain.market.models import MarketQuote
from trader.recommendation.infra.persistence.replay_native import (
    MAX_REPLAY_NATIVE_BYTES,
    MAX_SOURCE_QUOTE_BYTES,
    DecodeReplayNative,
    DecodeSourceQuotes,
    EncodeReplayNative,
    EncodeSourceQuotes,
)
from trader.recommendation.infra.persistence.trace_codec import DecodedPayloadBytes, PersistedPayloadBytes, Sha256
from trader.training.application.research_audit import ReplayCapture

_MAX_COMPRESSED_BYTES = 64 * 1024**2
_MAX_HEADER = 4096
_MAX_FILES = 2048
_MAX_DAY_BYTES = 256 * 1024**2
_MAX_TOTAL_BYTES = 8 * 1024**3


@dataclass(frozen=True, slots=True)
class PreparedCapture:
    trade_date: date
    digest: str
    payload: bytes


def _header(source: ReplayCapture) -> bytes:
    native = source.native
    company = source.company
    zone = native.evaluated_at.utcoffset()
    if (
        type(source.sequence) is not int or source.sequence < 0
        or not source.discovery_version or source.discovery_version.strip() != source.discovery_version
        or source.reference_identity is not None and not IsSha256Text(source.reference_identity)
        or company is not None and not IsSha256Text(company.publication)
    ):
        raise ValueError("invalid_replay_header")
    if (
        source.discovery_at.utcoffset() != zone or source.discovery_at.date() != native.trade_date
        or source.discovery_at > native.evaluated_at
        or any(max(row.observed_at, row.quote.source_time, row.quote.received_time) > source.discovery_at
               for row in native.market_features)
    ):
        raise ValueError("replay_time_mismatch")
    if company is not None and (
        company.observed_at.utcoffset() != zone or company.adopted_at.utcoffset() != zone
        or not company.observed_at <= company.adopted_at <= source.discovery_at
        or any(company.adopted_at > row.observed_at for row in chain(native.market_features, native.candidate_features))
    ):
        raise ValueError("replay_adoption_time_mismatch")
    header = json.dumps({
        "sequence": source.sequence,
        "discovery_at": source.discovery_at.isoformat(),
        "discovery_version": source.discovery_version,
        "reference": source.reference_identity,
        "company": None if company is None else {
            "publication": company.publication,
            "observed_at": company.observed_at.isoformat(),
            "adopted_at": company.adopted_at.isoformat(),
        },
    }, sort_keys=True, separators=(",", ":")).encode()
    if len(header) > _MAX_HEADER:
        raise ValueError("replay_header_capacity")
    return header


def PrepareCapture(source: ReplayCapture) -> PreparedCapture:
    original = b"\n".join((
        _header(source), EncodeSourceQuotes(source.market_quotes, source.directed_quotes), EncodeReplayNative(source.native),
    ))
    compressed = PersistedPayloadBytes(original)
    if len(compressed) > _MAX_COMPRESSED_BYTES:
        raise ValueError("replay_capture_capacity")
    return PreparedCapture(source.native.trade_date, Sha256(original), compressed)


def _file(root: Path, day: date, digest: str) -> Path:
    if type(day) is not date or not IsSha256Text(digest):
        raise ValueError("invalid_replay_identity")
    directory = root / "replay"
    if any(part.is_symlink() for part in (directory, *directory.parents)):
        raise ValueError("unsafe_replay_directory")
    path = directory / f"{day.isoformat()}-{digest}.bin"
    if path.is_symlink():
        raise ValueError("unsafe_replay_file")
    return path


def _read(path: Path, digest: str) -> bytes:
    content = DecodedPayloadBytes(
        ReadRegularFile(path, maximum_bytes=_MAX_COMPRESSED_BYTES),
        maximum_bytes=MAX_REPLAY_NATIVE_BYTES + MAX_SOURCE_QUOTE_BYTES + _MAX_HEADER + 2,
    )
    if Sha256(content) != digest:
        raise ValueError("replay_digest_mismatch")
    return content


def WriteCapture(root: Path, day: date, capture: PreparedCapture) -> None:
    """Caller holds the profile writer lock. Orphans count against the same limits."""
    if capture.trade_date != day:
        raise ValueError("replay_time_mismatch")
    if not 0 < len(capture.payload) <= _MAX_COMPRESSED_BYTES:
        raise ValueError("replay_capture_capacity")
    path = _file(root, day, capture.digest)
    if path.exists():
        _read(path, capture.digest)
        return
    directory = path.parent
    if not directory.exists():
        directory.mkdir()
        SyncDirectory(root)
    total = daily = len(capture.payload)
    for count, item in enumerate(directory.iterdir(), start=1):
        if count >= _MAX_FILES or item.is_symlink() or not item.is_file():
            raise ValueError("replay_directory_capacity")
        size = item.stat().st_size
        total += size
        if item.name.startswith(day.isoformat()):
            daily += size
    if total > _MAX_TOTAL_BYTES or daily > _MAX_DAY_BYTES:
        raise ValueError("replay_storage_capacity")
    if not PublishImmutable(path, capture.payload, temporary_prefix=f"{day.isoformat()}-"):
        raise FileExistsError("concurrent replay capture publication")
    SyncDirectory(directory)


def CopyReplayCapture(source: Path, target: Path, day: date, digest: str, *, check: Callable[[], None]) -> None:
    """Copy the original bytes into private staging. Admission still verifies the decoded digest."""
    with OpenRegularFile(_file(source, day, digest), maximum_bytes=_MAX_COMPRESSED_BYTES, check=check) as stream:
        capture = PreparedCapture(day, digest, stream.read())
    check()
    WriteCapture(target, day, capture)


def _quote_bounds(original: bytes) -> tuple[int, int]:
    offset = original.find(b"\n", 0, _MAX_HEADER + 1)
    if offset < 1:
        raise ValueError("invalid_replay_header")
    boundary = original.find(b"\n", offset + 1, offset + MAX_SOURCE_QUOTE_BYTES + 2)
    if boundary < 0:
        raise ValueError("invalid_replay_source_quotes")
    return offset, boundary


def ReadReplayQuotes(root: Path, day: date, digest: str) -> tuple[tuple[MarketQuote, ...], tuple[MarketQuote, ...]]:
    """Authenticate the whole capture, decoding only its two original quote sets."""
    original = _read(_file(root, day, digest), digest)
    offset, boundary = _quote_bounds(original)
    return DecodeSourceQuotes(original[offset + 1:boundary])


def ReadReplayCapture(root: Path, day: date, digest: str) -> ReplayCapture:
    original = _read(_file(root, day, digest), digest)
    offset, boundary = _quote_bounds(original)
    try:
        raw = RequireMapping({"header": json.loads(original[:offset])}, "header")
    except RecursionError as exc:
        raise ValueError("invalid_replay_header") from exc
    RequireExactKeys(raw, {"sequence", "discovery_at", "discovery_version", "reference", "company"}, "replay_header")
    company = None
    if raw["company"] is not None:
        fields = RequireMapping(raw, "company")
        RequireExactKeys(fields, {"publication", "observed_at", "adopted_at"}, "replay_company")
        company = CompanyAdoption(
            Text(fields, "publication"), InShanghaiTime(datetime.fromisoformat(Text(fields, "observed_at"))),
            InShanghaiTime(datetime.fromisoformat(Text(fields, "adopted_at"))),
        )
    discovery_at = InShanghaiTime(datetime.fromisoformat(Text(raw, "discovery_at")))
    market, directed = DecodeSourceQuotes(original[offset + 1:boundary])
    native = DecodeReplayNative(original[boundary + 1:])
    if native.trade_date != day:
        raise ValueError("replay_time_mismatch")
    capture = ReplayCapture(
        native, Integer(raw, "sequence", minimum=0), discovery_at, Text(raw, "discovery_version"),
        company, None if raw["reference"] is None else Text(raw, "reference"),
        market, directed,
    )
    # Reject duplicate keys and values normalized by the field parsers.
    if _header(capture) != original[:offset]:
        raise ValueError("invalid_replay_header")
    return capture
