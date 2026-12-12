"""Validate isolated replay evidence and project bounded material excerpts."""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import replace

from scripts.core.contracts import DiagnosticResult
from scripts.core.projection_values import ProjectMapping, SafeNonnegativeInt, SafeStringList
from scripts.download.company.projections import ProjectCompanyRiskComparisonDetails
from scripts.download.company.report_values import BoundedText, FiniteNumber


def NormalizeFieldReplay(result: DiagnosticResult, source: Mapping[str, object]) -> DiagnosticResult:
    valid = (
        isinstance(source.get("status"), str) and source.get("status") in ("passed", "degraded", "failed")
        and source.get("read_only_source") is True and source.get("isolated_copy") is True
        and source.get("production_authorized") is False and source.get("field_correctness_verified") is False
        and source.get("full_market_verified") is False and source.get("performance_verified") is False
        and _replay_count(source.get("network_requests")) == 0
        and _replay_count(source.get("source_data_writes")) == 0
    )
    if source.get("status") == "passed":
        valid = valid and all(_replay_count(source.get(name)) == 0 for name in (
            "second_new_field_attempted", "missing_texts", "round_2_publication_text_reads",
            "round_1_publication_pending_codes", "round_2_publication_pending_codes",
        )) and all(source.get(name) is True for name in (
            "source_input_unchanged", "collection_backup_generation_stable", "original_valid_receipts_unchanged",
            "second_fields_and_publication_unchanged", "second_zero_publication_text_reads",
            "facts_backup_generation_stable",
            "original_risks_and_evidence_preserved", "unselected_facts_unchanged",
        ))
        for number in (1, 2):
            comparison = source.get(f"round_{number}_risk_comparison")
            valid = valid and isinstance(comparison, Mapping) and (
                comparison.get("all_old_risks_and_evidence_preserved") is True
                and comparison.get("missing") == [] and comparison.get("changed_requires_review") == []
            )
    return replace(result, payload=dict(source, status=source.get("status") if valid else "failed"))


def NormalizeFieldMaterial(result: DiagnosticResult, source: Mapping[str, object]) -> DiagnosticResult:
    status = source.get("status")
    if status in ("failed", "timed_out", "cancelled", "skipped", "empty"):
        return result
    observation = source.get("observation_status", status)
    valid = (
        status in ("observed", "degraded")
        and observation in ("observed", "degraded")
        and source.get("read_only") is True
        and source.get("field_correctness_verified") is False
        and isinstance(source.get("stable_read"), bool)
        and (observation != "observed" or source.get("stable_read") is True)
        and isinstance(source.get("items"), list)
        and isinstance(source.get("missing_source_keys"), list)
    )
    return replace(result, payload=dict(source, status="degraded" if valid else "failed", observation_status=observation))


def ProjectFieldMaterial(source: Mapping[str, object], payload: dict[str, object]) -> None:
    items = source.get("items")
    projected: list[dict[str, object]] = []
    for item in (items[:32] if isinstance(items, list) else []):
        if not isinstance(item, dict):
            continue
        url = item.get("source_url")
        row: dict[str, object] = {
            "source_key": BoundedText(item.get("source_key"), 240),
            "code": BoundedText(item.get("code"), 6),
            **{name: BoundedText(item.get(name)) for name in (
                "title", "published_at", "record_hash", "body_hash", "material_failure", "announcement_number",
            )},
            **{name: item.get(name) is True for name in (
                "body_checked", "material_available", "current_receipt", "excerpt_truncated",
            )},
            "source_url": url[:1024] if isinstance(url, str) and url.startswith("https://static.cninfo.com.cn/finalpage/") else None,
            "referenced_announcement_numbers": SafeStringList(item.get("referenced_announcement_numbers"), limit=16),
            "header_issuer_codes": SafeStringList(item.get("header_issuer_codes"), limit=16),
        }
        excerpts = item.get("excerpts")
        row["excerpts"] = [
            {"line": SafeNonnegativeInt(excerpt.get("line")), "text": BoundedText(excerpt.get("text"), 150)}
            for excerpt in (excerpts[:16] if isinstance(excerpts, list) else [])
            if isinstance(excerpt, dict)
        ]
        contracts = item.get("contracts")
        row["contracts"] = [
            _material_contract(contract)
            for contract in (contracts[:16] if isinstance(contracts, list) else [])
            if isinstance(contract, dict)
        ]
        row["contracts_truncated"] = isinstance(contracts, list) and len(contracts) > 16
        actions = item.get("share_actions")
        row["share_actions"] = [
            {**{name: BoundedText(action.get(name)) for name in (
                "event_id", "event_type", "subject", "status", "repurchase_purpose",
            )}, "actual_pct": FiniteNumber(action.get("actual_pct"))}
            for action in (actions[:16] if isinstance(actions, list) else []) if isinstance(action, dict)
        ]
        row["share_actions_truncated"] = isinstance(actions, list) and len(actions) > 16
        conclusions = item.get("field_conclusions")
        row["field_conclusions"] = _field_conclusions(conclusions)
        row["field_conclusions_truncated"] = isinstance(conclusions, list) and len(conclusions) > 32
        unverified = item.get("unverified_fields")
        row["unverified_fields"] = _field_conclusions(unverified)
        row["unverified_fields_truncated"] = item.get("unverified_fields_truncated") is True or (
            isinstance(unverified, list) and len(unverified) > 32
        )
        contract = item.get("reparsed_contract")
        if isinstance(contract, dict):
            row["reparsed_contract"] = {**_material_contract(contract), "published": False}
        reparsed = item.get("reparsed_share_action")
        if isinstance(reparsed, dict):
            row["reparsed_share_action"] = {
                **{name: BoundedText(reparsed.get(name)) for name in ("event_type", "subject", "status", "repurchase_purpose")},
                "actual_pct": FiniteNumber(reparsed.get("actual_pct")),
                "positive_level": SafeNonnegativeInt(reparsed.get("positive_level")),
                "published": False,
            }
        projected.append(row)
    observation = source.get("observation_status", source.get("status"))
    missing = source.get("missing_source_keys")
    payload["summary"] = {
        "read_only": source.get("read_only") is True,
        "stable_read": source.get("stable_read") is True,
        "field_correctness_verified": False,
        "observation_status": observation if observation in ("observed", "degraded") else None,
        "missing_source_keys": [value[:240] for value in (missing[:6] if isinstance(missing, list) else []) if isinstance(value, str)],
        "items": projected,
        "items_truncated": isinstance(items, list) and len(items) > 32,
    }


def _material_contract(contract: Mapping[str, object]) -> dict[str, object]:
    return {
        **{name: BoundedText(contract.get(name)) for name in (
            "event_id", "subject", "status", "revenue_report_date", "revenue_disclosed_at", "amount_basis",
        )},
        **{name: FiniteNumber(contract.get(name)) for name in (
            "contract_amount", "annual_revenue", "contract_revenue_pct",
        )},
        "binding_confirmed": contract.get("binding_confirmed") is True,
        "positive_level": SafeNonnegativeInt(contract.get("positive_level")),
    }


def _field_conclusions(value: object, limit: int = 32) -> list[dict[str, object]]:
    projected: list[dict[str, object]] = []
    for result in (value[:limit] if isinstance(value, list) else []):
        if not isinstance(result, dict):
            continue
        raw_value = result.get("value")
        proofs = result.get("evidence")
        projected.append({
            **{name: BoundedText(result.get(name)) for name in ("event_id", "field", "state", "reason")},
            "code": BoundedText(result.get("code"), 6),
            "value": BoundedText(raw_value) if isinstance(raw_value, str) else FiniteNumber(raw_value),
            "applicable": result.get("applicable") is True,
            "evidence": [{
                **{name: BoundedText(proof.get(name)) for name in (
                    "source", "source_key", "record_hash", "body_hash", "rule_id", "unit", "subject", "published_at",
                )},
                **{name: SafeNonnegativeInt(proof.get(name)) for name in ("start_line", "end_line")},
            } for proof in (proofs[:4] if isinstance(proofs, list) else []) if isinstance(proof, dict)],
        })
    return projected


def ProjectFieldReplay(source: Mapping[str, object], payload: dict[str, object]) -> None:
    codes = source.get("codes")
    keys = source.get("source_keys")
    payload["summary"] = {
        **{name: source.get(name) is True for name in (
            "read_only_source", "isolated_copy", "collection_backup_generation_stable",
            "original_valid_receipts_unchanged", "second_fields_and_publication_unchanged",
            "second_zero_publication_text_reads", "source_input_unchanged", "fields_truncated", "deadline_exceeded",
            "collection_source_files_unchanged", "facts_source_files_unchanged", "source_empty_wal_created",
            "facts_backup_generation_stable", "recovered_required_text",
            "original_risks_and_evidence_preserved", "unselected_facts_unchanged",
            "round_1_read_materials_truncated", "round_2_read_materials_truncated",
        )},
        **{name: _replay_count(source.get(name)) for name in (
            "network_requests", "source_data_writes", "required_texts", "copied_texts", "missing_texts", "initial_missing_texts",
            "compressed_text_bytes", "expanded_text_bytes", "round_1_initialize_text_reads",
            "round_1_publication_text_reads", "round_1_total_text_reads", "round_2_initialize_text_reads",
            "round_2_publication_text_reads", "round_2_total_text_reads", "initial_field_attempted",
            "first_field_attempted", "second_field_attempted", "second_new_field_attempted", "fields",
            "final_required_texts", "unselected_stocks", "round_1_publication_pending_codes", "round_2_publication_pending_codes",
        )},
        **{name: BoundedText(source.get(name), 110) for name in (
            "first_publication_hash", "second_publication_hash", "failure_category", "failure_code", "observed_at",
        )},
        "source_input_comparison": "database_wal_receipt_sha256_exact",
        "codes": [code for code in (codes[:6] if isinstance(codes, (tuple, list)) else [])
                  if isinstance(code, str) and len(code) == 6 and code.isascii() and code.isdigit()],
        "source_keys": [key[:240] for key in (keys[:6] if isinstance(keys, (tuple, list)) else []) if isinstance(key, str)],
        "field_items": _field_conclusions(source.get("field_items"), 100),
        **{f"round_{number}_risk_comparison": ProjectCompanyRiskComparisonDetails(
            source.get(f"round_{number}_risk_comparison"),
        ) for number in (1, 2)},
        **{f"round_{number}_publication_material_reads": _material_reads(
            source.get(f"round_{number}_publication_material_reads"),
        ) for number in (1, 2)},
        "field_states": _bounded_replay_counts(source.get("field_states"), (
            "verified", "present_unverified", "not_applicable", "pending_download", "pending_extraction",
            "pending_publication", "verification_required", "unsupported", "out_of_range", "not_disclosed",
        )),
        "production_authorized": False, "field_correctness_verified": False,
        "full_market_verified": False, "performance_verified": False,
        **{name: _digest_triplet(source.get(name)) for name in (
            "collection_source_files_sha256_before", "collection_source_files_sha256_after",
        )},
    }


def _bounded_replay_counts(value: object, names: tuple[str, ...]) -> dict[str, int]:
    fields = ProjectMapping(value)
    return {name: count for name in names
            if (count := _replay_count(fields.get(name))) is not None}


def _material_reads(value: object) -> list[dict[str, object]]:
    projected: list[dict[str, object]] = []
    for row in value[:10] if isinstance(value, list) else []:
        if not isinstance(row, Mapping):
            continue
        digest = row.get("body_hash")
        count = _replay_count(row.get("reads"))
        if isinstance(digest, str) and re.fullmatch(r"[0-9a-f]{64}", digest) and count is not None:
            projected.append({"body_hash": digest, "reads": count})
    return projected


def _replay_count(value: object) -> int | None:
    count = SafeNonnegativeInt(value)
    return count if count is not None and count <= 1_000_000_000 else None


def _digest_triplet(value: object) -> dict[str, str | None]:
    values = value if isinstance(value, (tuple, list)) and len(value) == 3 else (None, None, None)
    return {name: digest if isinstance(digest, str) and re.fullmatch(r"[0-9a-f]{64}", digest) else None
            for name, digest in zip(("database", "wal", "receipt"), values, strict=True)}
