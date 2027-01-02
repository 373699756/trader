"""Reject unknown fields and invalid scalar shapes before admitting a staged Company row."""

from __future__ import annotations

import re
from collections.abc import Mapping
from datetime import date, datetime, timedelta
from typing import cast
from urllib.parse import urlsplit

from trader.download.domain.company_events import (
    CompanyDataState,
    CompanyEventStatus,
    CompanyPositiveStatus,
    CompanyPositiveType,
    CompanyRiskType,
    CompanySubject,
    RepurchasePurpose,
)
from trader.download.domain.company_exclusions import CompanyExclusionReason, CompanyExclusionSource
from trader.download.infra.company_facts_protocol import REVIEW_REASONS, REVIEW_SCOPES, CompanyIdentifier
from trader.infra.serialization.canonical import ContentHash
from trader.infra.serialization.fields import IsFiniteNumber, IsInteger, IsSha256Text

_FIELDS = (
    "basic_eps", "book_value_per_share", "revenue_growth_pct", "net_profit_growth_pct",
    "core_profit_growth_pct", "roe_pct", "parent_net_profit", "core_net_profit",
)
_USES = ("financial", "latest_financial", "d25")


def _require(ok: bool) -> None:
    if not ok:
        raise ValueError("invalid_company_projection_row")


def _object(value: object, keys: str) -> Mapping[str, object]:
    if not isinstance(value, Mapping) or set(value) != set(keys.split()):
        raise ValueError("invalid_company_projection_fields")
    return cast(Mapping[str, object], value)


def _items(value: object) -> list[object]:
    if not isinstance(value, list):
        raise ValueError("invalid_company_projection_list")
    return cast(list[object], value)


def _day(value: object) -> str:
    if not isinstance(value, str) or date.fromisoformat(value).isoformat() != value:
        raise ValueError("invalid_company_projection_date")
    return value


def _time(value: object, cutoff: datetime | None = None) -> datetime:
    if not isinstance(value, str):
        raise ValueError("invalid_company_projection_time")
    moment = datetime.fromisoformat(value)
    _require(moment.utcoffset() == timedelta(hours=8) and moment.isoformat() == value)
    if cutoff is not None and moment > cutoff:
        raise ValueError("company_observation_after_cutoff")
    return moment


def _optional_time(value: object, cutoff: datetime | None = None) -> None:
    if value is not None:
        _time(value, cutoff)


def _optional_day(value: object) -> None:
    if value is not None:
        _day(value)


def _ratio(value: object) -> None:
    _require(value is None or IsFiniteNumber(value) and 0 <= value <= 100)


def _identifier(value: object) -> str:
    identity = CompanyIdentifier(value)
    _require(not any(char in identity for char in ("\\", "/", "?", "#", "@")))
    return identity


def _coverage(value: Mapping[str, object], cutoff: datetime | None) -> None:
    row = _object(value, "code announcement unlock publication published_at pending_document_count reviews links")
    if row["publication"] is not None:
        publication = _object(row["publication"], "sha256 extraction_sha256 published_at include_positives review_cutoff")
        _require(IsSha256Text(publication["sha256"]) and IsSha256Text(publication["extraction_sha256"]))
        _require(type(publication["include_positives"]) is bool)
        cutoff = _time(publication["published_at"], _time(publication["review_cutoff"], cutoff))
    _time(row["published_at"], cutoff)
    _require(IsInteger(row["pending_document_count"]) and row["pending_document_count"] >= 0)
    for raw in _items(row["reviews"]):
        review = _object(raw, "scope reason evidence_id detected_at")
        _require(review["scope"] in tuple(REVIEW_SCOPES) and review["reason"] in tuple(REVIEW_REASONS))
        if review["evidence_id"] is not None:
            _identifier(review["evidence_id"])
        _time(review["detected_at"], cutoff)
    for raw in _items(row["links"]):
        link = _object(raw, "source record_sha256 evidence_id title url published_at body_checked")
        _identifier(link["evidence_id"])
        _identifier(link["source"])
        _require(IsSha256Text(link["record_sha256"]) and type(link["body_checked"]) is bool)
        _require(isinstance(link["title"], str) and len(link["title"]) <= 4000)
        url = link["url"]
        if not isinstance(url, str) or len(url) > 8192:
            raise ValueError("invalid_company_document_url")
        if url:
            parts = urlsplit(url)
            _require(parts.scheme in ("https", "http") and bool(parts.hostname)
                     and parts.username is None and not parts.query and not parts.fragment and "\\" not in url)
        _time(link["published_at"], cutoff)
    for scope in ("announcement", "unlock"):
        window = _object(value[scope], "state checked_at end reasons" + (" start" if scope == "announcement" else ""))
        _status(window)
        _optional_time(window["checked_at"], cutoff)
        _optional_day(window["end"])
        if scope == "announcement":
            _optional_day(window["start"])


def _status(row: Mapping[str, object]) -> None:
    _require(row["state"] in tuple(state.value for state in CompanyDataState))
    reasons = _items(row["reasons"])
    _require(all(isinstance(reason, str) and reason in REVIEW_REASONS for reason in reasons))


def _financial(value: Mapping[str, object], cutoff: datetime | None) -> None:
    row = _object(value, "code state reasons formal_published_at d25_state reports review_only")
    _status(row)
    _optional_time(row["formal_published_at"], cutoff)
    _require(row["d25_state"] in ("conflict", "available", "unavailable"))
    used: set[str] = set()
    for item in _items(row["reports"]):
        report = _object(item, "uses report_date disclosed_at values formal_references scoring_observation")
        _day(report["report_date"])
        _time(report["disclosed_at"], cutoff)
        uses = _items(report["uses"])
        _require(bool(uses) and uses == [use for use in _USES if use in uses and use not in used])
        used.update(role for role in _USES if role in uses)
        numbers = _object(report["values"], " ".join(_FIELDS))
        _require(all(number is None or IsFiniteNumber(number) for number in numbers.values()))
        for proof in _items(report["formal_references"]):
            reference = _object(proof, "fields adopted_at supplier_sha256 revision_sha256 original_sha256")
            fields = _items(reference["fields"])
            _require(bool(fields) and fields == [f for f in _FIELDS if f in fields and numbers[f] is not None])
            _require(all(IsSha256Text(reference[k]) for k in ("supplier_sha256", "revision_sha256", "original_sha256")))
            _time(reference["adopted_at"], cutoff)
            _require("financial" in uses or "latest_financial" in uses)
        _require(("d25" in uses) == (report["scoring_observation"] is not None))
        if "d25" in uses:
            observation = _object(report["scoring_observation"],
                                  "record_sha256 security_identity currency notice_at updated_at observed_at available_at")
            _require(observation["currency"] == "CNY" and isinstance(observation["security_identity"], str)
                     and re.fullmatch(r"[0-9]{6}\.(?:SH|SZ|BJ)", observation["security_identity"]) is not None)
            _require(IsSha256Text(observation["record_sha256"]))
            _optional_time(observation["updated_at"], cutoff)
            _require(_time(observation["notice_at"]) <= _time(observation["observed_at"]) <= _time(observation["available_at"], cutoff))
    _require(("d25" in used) == (row["d25_state"] == "available"))
    _require(("financial" in used) == ("latest_financial" in used) == (row["formal_published_at"] is not None))


def _positive(row: Mapping[str, object], cutoff: datetime | None) -> None:
    _require(row["type"] in tuple(kind.value for kind in CompanyPositiveType))
    _require(row["status"] in tuple(status.value for status in CompanyPositiveStatus))
    _optional_time(row["cancelled_at"], cutoff)
    _require(row["not_eligible_reason"] is None or row["not_eligible_reason"] in tuple(REVIEW_REASONS))
    for step in _items(row["milestones"]):
        milestone = _object(step, "level qualified_at measured_pct evidence_id")
        _require(IsInteger(milestone["level"]) and 1 <= milestone["level"] <= 3)
        _time(milestone["qualified_at"], cutoff)
        _require(IsFiniteNumber(milestone["measured_pct"]))
        _identifier(milestone["evidence_id"])
    if row["type"] == CompanyPositiveType.OPERATING_CONTRACT.value:
        contract = _object(row["measurements"], "amount_cny annual_revenue_cny revenue_report_date revenue_disclosed_at "
                           "amount_to_revenue_pct binding_confirmed amount_basis")
        _optional_time(contract["revenue_disclosed_at"], cutoff)
        _optional_day(contract["revenue_report_date"])
        _require(type(contract["binding_confirmed"]) is bool and contract["amount_basis"] in ("comparable", "unknown"))
        for key in ("amount_cny", "annual_revenue_cny", "amount_to_revenue_pct"):
            number = contract[key]
            _require(number is None or IsFiniteNumber(number) and number >= 0)
    else:
        buyback = row["type"] == CompanyPositiveType.SHARE_REPURCHASE.value
        metrics = _object(row["measurements"], "actual_pct purpose" if buyback else "actual_pct")
        _ratio(metrics["actual_pct"])
        if buyback:
            _require(metrics["purpose"] in tuple(reason.value for reason in RepurchasePurpose))


def _event(value: Mapping[str, object], cutoff: datetime | None) -> str:
    common = "code event_key kind "
    key = value.get("event_key")
    if not IsSha256Text(key):
        raise ValueError("invalid_company_event_key")
    if value.get("kind") == "exclusion":
        row = _object(value, common + "reason source source_key effective_at evidence_sha256")
        _require(row["reason"] in tuple(reason.name.lower() for reason in CompanyExclusionReason))
        _require(row["source"] in tuple(source.name.lower() for source in CompanyExclusionSource))
        _time(row["effective_at"])
        _require(IsSha256Text(row["evidence_sha256"]))
        reason = CompanyExclusionReason[cast(str, row["reason"]).upper()]
        source = CompanyExclusionSource[cast(str, row["source"]).upper()]
        _require(ContentHash(("exclusion", int(reason), int(source), _identifier(row["source_key"]))) == key)
        return key
    common += "event_id type level subject first_disclosed_at last_disclosed_at status evidence_ids "
    if value.get("kind") == "positive":
        row = _object(value, common + "cancelled_at measurements milestones not_eligible_reason")
        _positive(row, cutoff)
        _require(IsInteger(row["level"]) and 0 <= row["level"] <= 3)
    else:
        row = _object(value, common + "effective_at expires_at resolved_at reduction case_id confirmed_at")
        _require(IsInteger(row["level"]) and 1 <= row["level"] <= 4)
        _require(row["kind"] == "risk" and row["type"] in tuple(kind.value for kind in CompanyRiskType))
        _require(row["status"] in tuple(status.value for status in CompanyEventStatus))
        _time(row["effective_at"])
        _optional_time(row["expires_at"])
        _optional_time(row["resolved_at"], cutoff)
        if row["case_id"] is not None:
            _identifier(row["case_id"])
        if row["confirmed_at"] is not None:
            _require(row["level"] == 4 and _time(row["confirmed_at"], cutoff)
                     >= max(_time(row["last_disclosed_at"]), _time(row["effective_at"])))
        if row["reduction"] is not None:
            plan = _object(row["reduction"], "start_date end_date planned_pct completed_at")
            _optional_day(plan["start_date"])
            _optional_day(plan["end_date"])
            _optional_time(plan["completed_at"], cutoff)
            _ratio(plan["planned_pct"])
    _require(ContentHash((row["kind"], _identifier(row["event_id"]))) == key)
    _require(row["subject"] in tuple(subject.value for subject in CompanySubject))
    _require(_time(row["first_disclosed_at"]) <= _time(row["last_disclosed_at"], cutoff))
    evidence = [_identifier(item) for item in _items(row["evidence_ids"])]
    _require(bool(evidence) and len(set(evidence)) == len(evidence))
    return key


def _review(value: Mapping[str, object], name: str, cutoff: datetime | None) -> None:
    if value.get("review_only") is None:
        return
    base = "day observed_at source_sha256 "
    financial = name == "financial.jsonl"
    suffix = ("disclosure_id status field_status values" if financial else
              "ratio_pct shares share_type prior_day prior_pct change_pct_points denominator")
    row = _object(value["review_only"], base + suffix)
    day = date.fromisoformat(_day(row["day"]))
    observed = _time(row["observed_at"], cutoff)
    _require(IsSha256Text(row["source_sha256"]))
    if name != "unlock.jsonl":
        _require(day <= observed.date())
    if financial:
        _require(_identifier(row["disclosure_id"]).isdigit())
        _require(row["status"] in ("supplier_observation", "review_update", "changed_record", "existing_conflict", "revision_pending"))
        flags = _object(row["field_status"], " ".join(_FIELDS))
        numbers = _object(row["values"], " ".join(_FIELDS))
        for field, number in numbers.items():
            if flags[field] in ("unverified", "not_applicable", "not_disclosed"):
                _require(number is None)
            else:
                _require(IsFiniteNumber(number) and flags[field] in (
                    "supplier", "reported", "risk_only", "calculated_from_reports", "reported_correction",
                ))
        return
    ratio = row["ratio_pct"]
    if not IsFiniteNumber(ratio) or not 0 <= ratio <= 100:
        raise ValueError("invalid_review_ratio")
    if name == "unlock.jsonl":
        _require(value["day"] == row["day"] and row["denominator"] == "total_shares")
        _require(row["shares"] is None or IsInteger(row["shares"]) and 0 <= row["shares"] < 10**15)
        kind = row["share_type"]
        _require(kind is None or isinstance(kind, str) and 0 < len(kind) <= 128 and kind.isprintable())
        _require(row["prior_day"] is None)
    else:
        _require(row["denominator"] is None and row["shares"] is None and row["share_type"] is None)
    prior = row["prior_pct"]
    if prior is not None:
        _require(date.fromisoformat(_day(row["prior_day"])) < day)
        _require(IsFiniteNumber(prior) and 0 <= prior <= 100 and IsFiniteNumber(row["change_pct_points"])
                 and round(ratio - prior, 8) == row["change_pct_points"])
    else:
        _require(row["prior_day"] is None and row["change_pct_points"] is None)


def ValidateCompanyProjectionRow(
    name: str, value: Mapping[str, object], *, cutoff: datetime | None = None, review_cutoff: datetime | None = None,
) -> tuple[str, ...]:
    """Validate the whitelisted JSON shape and return the deterministic per-file ordering key."""
    if cutoff is not None and cutoff.utcoffset() is None:
        raise ValueError("company_projection_cutoff_requires_timezone")
    code = value.get("code")
    if not isinstance(code, str) or len(code) != 6 or not code.isascii() or not code.isdigit():
        raise ValueError("invalid_company_projection_code")
    if name == "risks.jsonl":
        if value.get("kind") == "notice":
            row = _object(value, "code event_key kind day observed_at source_sha256 evidence_id title")
            _require(date.fromisoformat(_day(row["day"])) <= _time(row["observed_at"], review_cutoff or cutoff).date())
            _require(IsSha256Text(row["source_sha256"]) and _identifier(row["evidence_id"]).isdigit())
            _require(isinstance(row["title"], str) and 0 < len(row["title"]) <= 200 and row["title"].isprintable())
            key = ContentHash(("notice", code, row["evidence_id"], row["source_sha256"]))
            _require(row["event_key"] == key)
            return code, key
        return code, _event(value, cutoff)
    _review(value, name, review_cutoff or cutoff)
    if name == "financial.jsonl":
        _financial(value, cutoff)
    elif name == "coverage.jsonl":
        _coverage(value, cutoff)
    elif name in ("pledge.jsonl", "unlock.jsonl"):
        columns = "code day ratio_pct proof_sha256 review_only"
        row = _object(value, columns if name == "unlock.jsonl" else columns + " state reasons denominator")
        _require(all(IsSha256Text(digest) for digest in _items(row["proof_sha256"])))
        _ratio(row["ratio_pct"])
        if name == "unlock.jsonl":
            _require(row["ratio_pct"] is not None or row["review_only"] is not None and not row["proof_sha256"])
            return code, _day(row["day"])
        _require(row["denominator"] is None and (row["day"] is None) == (row["ratio_pct"] is None))
        _optional_day(row["day"])
        _status(row)
    else:
        raise ValueError("unknown_company_projection_file")
    return (code,)


__all__ = ["ValidateCompanyProjectionRow"]
