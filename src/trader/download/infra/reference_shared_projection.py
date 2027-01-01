"""Project one completed reference observation and recheck the three staged files together."""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from os.path import samestat
from pathlib import Path
from typing import Literal, cast

from trader.download.domain.history_reference import HistoryStEvidence
from trader.download.domain.prepared_reference import PreparedReference, PreparedReferenceObservation
from trader.download.domain.security_eligibility import IsStSecurityName
from trader.download.domain.security_master import LISTING_BOARDS, ListedSecurity, ListingBoard
from trader.download.infra.reference_index import SQLiteReferenceIndex
from trader.download.infra.shared_projection_file import BuildProjectionFile, SharedProjectionFile
from trader.infra.serialization.canonical import CanonicalJsonBytes, ContentHash
from trader.infra.serialization.fields import IsSha256Text
from trader.infra.sqlite_policy import SQLiteIoPolicy

REFERENCE_FILES = ("calendar.json", "securities.jsonl", "st.jsonl")
_SECURITY_SOURCE = "exchange_security_master"
_ST_SOURCE = "sina_company_name_history"
_OFFSET = timedelta(hours=8)


@dataclass(frozen=True, slots=True)
class ReferenceSnapshot:
    observation: PreparedReferenceObservation
    source_evidence: tuple[HistoryStEvidence, ...]


@dataclass(frozen=True, slots=True)
class ReferenceProjection:
    snapshot: ReferenceSnapshot
    files: tuple[SharedProjectionFile, ...]


def ReferenceManifestMetadata(snapshot: ReferenceSnapshot) -> dict[str, object]:
    """Keep common observation dates out of the per-security rows."""
    reference = snapshot.observation.reference
    return {
        "publication": reference.identity,
        "checked_at": reference.checked_at.isoformat(),
        "completed_at": snapshot.observation.completed_at.isoformat(),
        "next_check_at": None,
        "security_source": _SECURITY_SOURCE,
        "st_source": _ST_SOURCE,
        "st_evidence_sha256": ContentHash(snapshot.source_evidence),
        "calendar_source": "reference_publication",
        "calendar_start": reference.open_dates[0].isoformat(),
        "calendar_end": reference.open_dates[-1].isoformat(),
        "sessions": len(reference.open_dates),
        "securities": len(reference.official_universe),
        # This opaque query identity belongs to the formal publication hash. No industry claims are exported.
        "industry_version": reference.industry_version,
        "industry_included": False,
    }


def _listing(security: ListedSecurity, day: date) -> str:
    if day < security.listed_on:
        return "not_listed"
    if security.delisted_on is not None and day >= security.delisted_on:
        return "delisted"
    return "listed"


def _issue(security: ListedSecurity, day: date) -> dict[str, object]:
    if security.source_version != _SECURITY_SOURCE:
        raise ValueError("reference_security_source_invalid")
    return {
        "code": security.code, "name": security.name, "board": security.board, "market": security.exchange,
        "listed_on": security.listed_on, "delisted_on": security.delisted_on, "listing_status": _listing(security, day),
    }


def _status(security: ListedSecurity, evidence: HistoryStEvidence) -> dict[str, object]:
    return {
        "code": security.code, "current_st": IsStSecurityName(security.name), "status": evidence.status,
        "ever_st_checked_on": evidence.checked_on if evidence.status == "ever_st" else None,
    }


def _require(ok: bool) -> None:
    if not ok:
        raise ValueError("invalid_reference_projection")


def _day(value: object) -> date:
    if not isinstance(value, str):
        raise ValueError("invalid_reference_day")
    day = date.fromisoformat(value)
    _require(day.isoformat() == value)
    return day


def _stamp(value: object, cutoff: datetime | None) -> datetime:
    if not isinstance(value, str):
        raise ValueError("invalid_reference_stamp")
    stamp = datetime.fromisoformat(value)
    _require(stamp.utcoffset() == _OFFSET and stamp.isoformat() == value)
    if cutoff is not None and (cutoff.utcoffset() != _OFFSET or stamp > cutoff):
        raise ValueError("reference_observation_after_cutoff")
    return stamp


def _calendar(
    value: Mapping[str, object], cutoff: datetime | None,
) -> tuple[Mapping[str, object], tuple[date, ...], datetime, datetime]:
    _require(set(value) == {"open_dates", "reference"})
    meta, dates = value["reference"], value["open_dates"]
    if not isinstance(meta, dict) or not isinstance(dates, list):
        raise ValueError("invalid_reference_calendar")
    _require(set(meta) == {
        "publication", "checked_at", "completed_at", "next_check_at", "security_source", "st_source",
        "st_evidence_sha256", "calendar_source", "calendar_start", "calendar_end", "sessions", "securities",
        "industry_version", "industry_included",
    })
    checked, completed = _stamp(meta["checked_at"], cutoff), _stamp(meta["completed_at"], cutoff)
    _require(checked <= completed and checked.date() == completed.date() and meta["next_check_at"] is None)
    _require(meta["security_source"] == _SECURITY_SOURCE and meta["st_source"] == _ST_SOURCE
             and meta["calendar_source"] == "reference_publication" and meta["industry_included"] is False)
    industry = meta["industry_version"]
    _require(industry is None or isinstance(industry, str) and re.fullmatch("industry-query:[0-9a-f]{64}", industry) is not None)
    _require(IsSha256Text(meta["publication"]) and IsSha256Text(meta["st_evidence_sha256"]))
    _require(type(meta["securities"]) is int and 1 <= meta["securities"] <= 12000)
    _require(type(meta["sessions"]) is int and 1 <= meta["sessions"] == len(dates) <= 20000)
    days = tuple(_day(day) for day in dates)
    _require(days == tuple(sorted(set(days))) and days[-1] >= checked.date())
    _require(days[0] == _day(meta["calendar_start"]) and days[-1] == _day(meta["calendar_end"]))
    return meta, days, checked, completed


def _code(value: Mapping[str, object]) -> str:
    code = value.get("code")
    if not isinstance(code, str) or not re.fullmatch("[0-9]{6}", code):
        raise ValueError("invalid_reference_code")
    return code


def _security(value: Mapping[str, object]) -> ListedSecurity:
    _require(set(value) == {"code", "name", "board", "market", "listed_on", "delisted_on", "listing_status"})
    name = value["name"]
    if not isinstance(name, str) or name != name.strip() or not 1 <= len(name) <= 128 or not name.isprintable():
        raise ValueError("invalid_reference_name")
    _require(value["board"] in LISTING_BOARDS and value["listing_status"] in ("not_listed", "listed", "delisted"))
    end = value["delisted_on"]
    security = ListedSecurity(_code(value), name, cast(ListingBoard, value["board"]), _day(value["listed_on"]),
                              _day(end) if end is not None else None, _SECURITY_SOURCE)
    _require(value["market"] == security.exchange)
    return security


def _st(value: Mapping[str, object], cutoff: datetime | None) -> date | None:
    _require(set(value) == {"code", "current_st", "status", "ever_st_checked_on"})
    _require(type(value["current_st"]) is bool and value["status"] in ("clear", "unknown", "ever_st"))
    stamp = value["ever_st_checked_on"]
    _require((stamp is not None) == (value["status"] == "ever_st"))
    if stamp is None:
        return None
    day = _day(stamp)
    _require(cutoff is None or day <= cutoff.date())
    return day


def ValidateReferenceProjectionRow(
    name: str, value: Mapping[str, object], *, cutoff: datetime | None = None,
) -> tuple[str, ...]:
    """Check the per-file allowlist. Group validation also checks the original publication and all bindings."""
    if not isinstance(value, Mapping) or cutoff is not None and cutoff.utcoffset() != _OFFSET:
        raise ValueError("invalid_reference_projection")
    if name == "calendar.json":
        _calendar(value, cutoff)
        return ()
    if name == "securities.jsonl":
        return (_security(value).code,)
    if name == "st.jsonl":
        _st(value, cutoff)
        return (_code(value),)
    raise ValueError("unexpected_reference_projection_file")


def _object(raw: bytes) -> Mapping[str, object]:
    try:
        value = json.loads(raw.decode("utf-8"))
        if not isinstance(value, dict) or CanonicalJsonBytes(value, ascii_only=False) + b"\n" != raw:
            raise ValueError("noncanonical_reference_projection")
    except RecursionError as exc:
        raise ValueError("invalid_reference_projection") from exc
    return value


def ValidateReferenceProjection(
    files: Mapping[str, bytes], metadata: Mapping[str, object] | None = None, *, cutoff: datetime,
) -> ReferenceSnapshot:
    """Rebuild the published identity from canonical bytes and verify source dates, ST and listing status."""
    _require(set(files) == set(REFERENCE_FILES) and cutoff.utcoffset() == _OFFSET)
    _require(all(isinstance(data, bytes) and 0 < len(data) <= 16 * 1024**2 for data in files.values()))
    meta, days, checked, completed = _calendar(_object(files["calendar.json"]), cutoff)
    if metadata is not None:
        _require(CanonicalJsonBytes(meta) == CanonicalJsonBytes(metadata))
    securities = files["securities.jsonl"]
    statuses = files["st.jsonl"]
    _require(securities.count(b"\n") == statuses.count(b"\n") == meta["securities"])
    universe = []
    sources = []
    for security_line, st_line in zip(securities.splitlines(True), statuses.splitlines(True), strict=True):
        item, st = _object(security_line), _object(st_line)
        security = _security(item)
        _require(_listing(security, checked.date()) == item["listing_status"])
        _require(_code(st) == security.code and IsStSecurityName(security.name) == st.get("current_st"))
        source_day = _st(st, checked) or checked.date()
        sources.append(HistoryStEvidence(security.code, source_day, cast(Literal["ever_st", "clear", "unknown"], st["status"])))
        universe.append(security)
    evidence = tuple(replace(item, checked_on=checked.date()) for item in sources)
    reference = PreparedReference(tuple(universe), evidence, checked, days, cast(str | None, meta["industry_version"]))
    snapshot = ReferenceSnapshot(PreparedReferenceObservation(reference, completed), tuple(sources))
    _require(ReferenceManifestMetadata(snapshot) == meta)
    return snapshot


def ReadReferenceProjection(
    database: Path, *, cutoff: datetime, sqlite_policy: SQLiteIoPolicy, cancel_requested: Callable[[], bool],
) -> ReferenceProjection:
    """Use the observation completed by the requested Shanghai cutoff, never an in-progress ST collection."""
    def check() -> None:
        if cancel_requested():
            raise InterruptedError("reference_projection_cancelled")

    check()
    _require(cutoff.utcoffset() == _OFFSET)
    stamp = database.stat()
    index = SQLiteReferenceIndex(database, sqlite_policy=sqlite_policy)
    publication = index.read_completed(cutoff, cancel_requested=cancel_requested)
    if publication is None:
        raise ValueError("reference_observation_missing")
    snapshot = ReferenceSnapshot(*publication)
    reference = snapshot.observation.reference
    files = (
        BuildProjectionFile("calendar.json", ({
            "open_dates": reference.open_dates, "reference": ReferenceManifestMetadata(snapshot),
        },), check),
        BuildProjectionFile("securities.jsonl", (
            _issue(item, reference.checked_at.date()) for item in reference.official_universe
        ), check),
        BuildProjectionFile("st.jsonl", (
            _status(item, evidence) for item, evidence in zip(reference.official_universe, snapshot.source_evidence, strict=True)
        ), check),
    )
    if ValidateReferenceProjection({item.name: item.contents for item in files}, cutoff=cutoff) != snapshot:
        raise ValueError("reference_projection_replay_mismatch")
    check()
    if not samestat(stamp, database.stat()) or index.read_completed(cutoff, cancel_requested=cancel_requested) != publication:
        raise ValueError("reference_publication_changed")
    return ReferenceProjection(snapshot, files)


__all__ = [
    "REFERENCE_FILES", "ReadReferenceProjection", "ReferenceManifestMetadata", "ReferenceProjection", "ReferenceSnapshot",
    "ValidateReferenceProjection", "ValidateReferenceProjectionRow",
]
