"""Project one completed reference observation and verify the four meta files together."""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from os.path import samestat
from pathlib import Path
from typing import Literal, cast

from trader.download.domain.current_industry import (
    CurrentIndustryGap,
    CurrentIndustryMember,
    CurrentIndustryReference,
    CurrentIndustrySnapshot,
    IndustryRefreshSchedule,
)
from trader.download.domain.history_reference import HistoryStEvidence
from trader.download.domain.prepared_reference import PreparedReference, PreparedReferenceObservation
from trader.download.domain.security_eligibility import IsStSecurityName
from trader.download.domain.security_master import LISTING_BOARDS, ListedSecurity, ListingBoard
from trader.download.infra.current_industry_publication import BuildCurrentIndustryObservation, CurrentIndustryCache
from trader.download.infra.reference_index import SQLiteReferenceIndex
from trader.download.infra.shared_projection_file import BuildProjectionFile, SharedProjectionFile
from trader.infra.market_data.observations import JsonScalar, SourceObservation
from trader.infra.serialization.canonical import CanonicalJsonBytes, ContentHash
from trader.infra.serialization.fields import IsSha256Text
from trader.infra.serialization.shared_manifest import REFERENCE_FILES
from trader.infra.sqlite_policy import SQLiteIoPolicy

_SECURITY_SOURCE = "exchange_security_master"
_ST_SOURCE = "sina_company_name_history"
_UNBOUND = "reference_industry_unbound"
_OFFSET = timedelta(hours=8)
_NATIVE_FIELDS = (
    "industry_native_code", "industry_standard_code", "industry_latest_marker",
    "industry_source_requested_from", "industry_source_requested_to", "industry_taxonomy_received_at",
    "industry_section_name", "industry_subcategory_name", "industry_category_native_name", "industry_middle_name",
)


@dataclass(frozen=True, slots=True)
class ReferenceSnapshot:
    observation: PreparedReferenceObservation
    source_evidence: tuple[HistoryStEvidence, ...]
    industry: CurrentIndustrySnapshot | None
    industry_rows: tuple[SourceObservation, ...]


@dataclass(frozen=True, slots=True)
class ReferenceProjection:
    snapshot: ReferenceSnapshot
    files: tuple[SharedProjectionFile, ...]


def ReferenceManifestMetadata(snapshot: ReferenceSnapshot) -> dict[str, object]:
    """Keep common observation dates out of the per-security rows."""
    reference = snapshot.observation.reference
    industry = snapshot.industry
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
        "industry_version": reference.industry_version,
        "industry_included": industry is not None,
        "industry": None if industry is None else {
            "source": industry.source,
            "classification": industry.classification,
            "observed_at": industry.observed_at.isoformat(),
            "refresh_after": industry.refresh_after.isoformat(),
            "content_hash": industry.content_hash,
            "observations_sha256": ContentHash(snapshot.industry_rows),
            "effective_dates_sha256": ContentHash(tuple(
                (item.code, item.reference.effective_date) for item in industry.members
            )),
        },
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


def _industry_rows(snapshot: ReferenceSnapshot) -> Iterator[Mapping[str, object]]:
    industry = snapshot.industry
    gaps = {gap.code: gap.reason for gap in industry.gaps} if industry is not None else {}
    observations = {row.subject_key: row for row in snapshot.industry_rows}
    for security in snapshot.observation.reference.official_universe:
        code = security.code
        member = industry.member(code) if industry is not None else None
        if member is None:
            yield {
                "code": code, "industry_id": None, "name": None, "effective_date": None,
                "reason": _UNBOUND if industry is None else gaps[code], "observation": None,
            }
        else:
            observation = observations[code]
            yield {
                "code": code, "industry_id": member.reference.industry_id, "name": member.name,
                "effective_date": member.reference.effective_date, "reason": None,
                "observation": {
                    "received_at": observation.source_time, "response_sha256": observation.payload_hash,
                    "fields": {name: observation.fields[name] for name in _NATIVE_FIELDS},
                },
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
    _require(set(value) == {"open_dates", "meta"})
    meta, dates = value["meta"], value["open_dates"]
    if not isinstance(meta, dict) or not isinstance(dates, list):
        raise ValueError("invalid_reference_calendar")
    _require(set(meta) == {
        "publication", "checked_at", "completed_at", "next_check_at", "security_source", "st_source",
        "st_evidence_sha256", "calendar_source", "calendar_start", "calendar_end", "sessions", "securities",
        "industry_version", "industry_included", "industry",
    })
    checked, completed = _stamp(meta["checked_at"], cutoff), _stamp(meta["completed_at"], cutoff)
    _require(checked <= completed and checked.date() == completed.date() and meta["next_check_at"] is None)
    _require(meta["security_source"] == _SECURITY_SOURCE and meta["st_source"] == _ST_SOURCE
             and meta["calendar_source"] == "reference_publication")
    version, industry = meta["industry_version"], meta["industry"]
    _require(meta["industry_included"] is (version is not None))
    if version is None:
        _require(industry is None)
    else:
        _require(isinstance(version, str) and re.fullmatch("industry-query:[0-9a-f]{64}", version) is not None)
        if not isinstance(industry, dict) or set(industry) != {
            "classification", "source", "observed_at", "refresh_after", "content_hash", "effective_dates_sha256",
            "observations_sha256",
        }:
            raise ValueError("invalid_industry_metadata")
        _require(industry["source"] == "cninfo_industry" and isinstance(industry["classification"], str))
        _require(IsSha256Text(industry["content_hash"]) and IsSha256Text(industry["effective_dates_sha256"]))
        _require(IsSha256Text(industry["observations_sha256"]))
        observed = _stamp(industry["observed_at"], checked)
        refresh = _stamp(industry["refresh_after"], None)
        _require(completed < refresh == IndustryRefreshSchedule(refresh.day).next_refresh(observed))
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


def _industry_day(value: Mapping[str, object], cutoff: datetime | None) -> date | None:
    _require(set(value) == {"code", "industry_id", "name", "effective_date", "reason", "observation"})
    reason, name, identifier = value["reason"], value["name"], value["industry_id"]
    if reason is not None:
        _require(reason in (
            "current_standard_absent", "current_latest_record_absent", "industry_records_empty",
            "current_industry_not_published", _UNBOUND,
        ))
        _require(name is None and identifier is None and value["effective_date"] is None and value["observation"] is None)
        return None
    _require(isinstance(name, str) and name.isprintable() and 1 <= len(name) <= 128
             and isinstance(identifier, str) and re.fullmatch("capco:[A-S][0-9]{2}" + re.escape(name), identifier) is not None)
    day = _day(value["effective_date"])
    _require(cutoff is None or day <= cutoff.date())
    observation = value["observation"]
    if not isinstance(observation, dict) or set(observation) != {"received_at", "response_sha256", "fields"}:
        raise ValueError("invalid_industry_observation")
    received = _stamp(observation["received_at"], cutoff)
    _require(IsSha256Text(observation["response_sha256"]))
    fields = observation["fields"]
    if not isinstance(fields, dict) or set(fields) != set(_NATIVE_FIELDS):
        raise ValueError("invalid_industry_source_fields")
    _require(all(item is None or isinstance(item, str) for item in fields.values()))
    _require(bool(fields["industry_native_code"]) and fields["industry_latest_marker"] == "1"
             and fields["industry_standard_code"] == "008001")
    _require(_day(fields["industry_source_requested_from"]) <= day
             <= _day(fields["industry_source_requested_to"]) <= received.date())
    _stamp(fields["industry_taxonomy_received_at"], cutoff)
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
    if name == "industry.jsonl":
        _industry_day(value, cutoff)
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
    """Rebuild the published identities, checking each security against its ST and industry rows."""
    _require(set(files) == set(REFERENCE_FILES) and cutoff.utcoffset() == _OFFSET)
    _require(all(isinstance(data, bytes) and 0 < len(data) <= 16 * 1024**2 for data in files.values()))
    meta, days, checked, completed = _calendar(_object(files["calendar.json"]), cutoff)
    if metadata is not None:
        _require(CanonicalJsonBytes(meta) == CanonicalJsonBytes(metadata))
    securities = files["securities.jsonl"]
    statuses = files["st.jsonl"]
    classifications = files["industry.jsonl"]
    _require(securities.count(b"\n") == statuses.count(b"\n") == classifications.count(b"\n") == meta["securities"])
    industry = cast(Mapping[str, str] | None, meta["industry"])
    version = cast(str | None, meta["industry_version"])
    observed = _stamp(industry["observed_at"], checked) if industry is not None else None
    members = []
    industry_rows = []
    gaps = []
    universe = []
    sources = []
    for security_line, st_line, industry_line in zip(
        securities.splitlines(True), statuses.splitlines(True), classifications.splitlines(True), strict=True,
    ):
        item, st, row = _object(security_line), _object(st_line), _object(industry_line)
        security = _security(item)
        _require(_listing(security, checked.date()) == item["listing_status"])
        _require(_code(st) == security.code and IsStSecurityName(security.name) == st.get("current_st"))
        source_day = _st(st, checked) or checked.date()
        sources.append(HistoryStEvidence(security.code, source_day, cast(Literal["ever_st", "clear", "unknown"], st["status"])))
        universe.append(security)
        _require(_code(row) == security.code)
        effective = _industry_day(row, observed)
        _require((row["reason"] == _UNBOUND) == (industry is None))
        if effective is None:
            gaps.append(CurrentIndustryGap(security.code, cast(str, row["reason"])))
        elif industry is not None and version is not None and observed is not None:
            binding = CurrentIndustryReference(
                cast(str, row["industry_id"]), industry["classification"], effective, industry["source"], version,
            )
            members.append(CurrentIndustryMember(security.code, binding, cast(str, row["name"])))
            original = cast(Mapping[str, object], row["observation"])
            industry_rows.append(BuildCurrentIndustryObservation(
                security.code, binding, observed, _stamp(original["received_at"], observed),
                cast(str, original["response_sha256"]), cast(Mapping[str, JsonScalar], original["fields"]),
            ))
    evidence = tuple(replace(item, checked_on=checked.date()) for item in sources)
    reference = PreparedReference(tuple(universe), evidence, checked, days, version)
    grouping = None
    if industry is not None and version is not None and observed is not None:
        grouping = CurrentIndustrySnapshot(
            tuple(members), tuple(gaps), observed, _stamp(industry["refresh_after"], None),
            industry["source"], industry["classification"], version.removeprefix("industry-query:"),
        )
    snapshot = ReferenceSnapshot(
        PreparedReferenceObservation(reference, completed), tuple(sources), grouping, tuple(industry_rows),
    )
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
    observation, evidence = publication
    reference = observation.reference
    industry = None
    industry_rows: tuple[SourceObservation, ...] = ()
    if reference.industry_version is not None:
        path = database.with_name("industry.sqlite3")
        if path.is_symlink() or not path.is_file() or path.stat().st_nlink != 1:
            raise ValueError("reference_industry_database_invalid")
        original = path.stat()
        current, observations = CurrentIndustryCache(path, sqlite_policy=sqlite_policy).read_fresh_publication(
            observation.completed_at, cancel_requested=cancel_requested,
        )
        check()
        if reference.industry_version != "industry-query:" + current.publication_hash or not samestat(original, path.stat()):
            raise ValueError("reference_industry_mismatch")
        industry = current.project(tuple(item.code for item in reference.official_universe))
        by_code = {item.subject_key: item for item in observations}
        industry_rows = tuple(by_code[item.code] for item in industry.members)
    snapshot = ReferenceSnapshot(observation, evidence, industry, industry_rows)
    files = (
        BuildProjectionFile("calendar.json", ({
            "open_dates": reference.open_dates, "meta": ReferenceManifestMetadata(snapshot),
        },), check),
        BuildProjectionFile("securities.jsonl", (
            _issue(item, reference.checked_at.date()) for item in reference.official_universe
        ), check),
        BuildProjectionFile("st.jsonl", (
            _status(item, evidence) for item, evidence in zip(reference.official_universe, snapshot.source_evidence, strict=True)
        ), check),
        BuildProjectionFile("industry.jsonl", _industry_rows(snapshot), check),
    )
    if ValidateReferenceProjection({item.name: item.contents for item in files}, cutoff=cutoff) != snapshot:
        raise ValueError("reference_projection_replay_mismatch")
    check()
    if not samestat(stamp, database.stat()) or index.read_completed(cutoff, cancel_requested=cancel_requested) != publication:
        raise ValueError("reference_publication_changed")
    return ReferenceProjection(snapshot, files)


__all__ = [
    "ReadReferenceProjection", "ReferenceManifestMetadata", "ReferenceProjection", "ReferenceSnapshot",
    "ValidateReferenceProjection", "ValidateReferenceProjectionRow",
]
