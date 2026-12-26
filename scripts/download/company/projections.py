"""Verify publication evidence and project bounded company recovery reports."""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import replace

from scripts.core.contracts import DiagnosticResult
from scripts.core.projection_values import ProjectMapping, SafeNonnegativeInt
from scripts.download.company.company_source_qualification import (
    COMPANY_SOURCE_AUDIT_RETRY_REASONS,
    ProjectCompanySourceQualification,
)

_CONSUMER_READ_FIELDS = (
    "checked", "http_checked", "stocks", "fields", "facts_equal", "fields_equal",
    "publication_equal", "document_links", "document_links_equal", "consistent", "failure",
)
_COMPANY_HTTP_FIELDS = (
    "scope", "passed", "complete", "expected_publication_hash", "loaded_identity", "codes", "verified_links",
    "http_requests", "invalid_queries_rejected", "links_digest", "handler_file_attempts", "handler_sql_attempts",
    "handler_network_attempts", "external_network_attempts", "business_write_attempts", "source_unchanged",
    "source_payload_sha256_before", "source_payload_sha256_after", "server_stopped", "resources_stopped",
    "budget_exhausted", "failure", "source_admission_verified", "production_enabled", "full_sync_verified", "performance_accepted",
)

def NormalizePublicationEvidence(
    result: DiagnosticResult,
    source: Mapping[str, object],
    summary: Mapping[str, object],
) -> DiagnosticResult:
    if "source_qualification_audit" in summary:
        audit = summary["source_qualification_audit"]
        if isinstance(audit, Mapping) and source.get("status") == "failed" and audit.get("stable_source_read") is False:
            reason = audit.get("failure_reason")
            if isinstance(reason, str) and reason in COMPANY_SOURCE_AUDIT_RETRY_REASONS:
                return replace(result, error_code=reason)
        valid = isinstance(audit, Mapping) and (
            source.get("status") == "degraded" and audit.get("scope") == "frozen_company_inputs"
            and all(audit.get(name) is True for name in ("read_only", "stable_source_read"))
            and all(audit.get(name) is False for name in ("source_admission_verified", "production_adopted"))
            and all(type(audit.get(name)) is int and audit.get(name) == 0 for name in ("network_requests", "source_data_writes"))
        )
        return replace(result, error_code="invalid_company_source_qualification" if not valid else None)
    if "field_proof_recovery" in summary:
        recovery = summary["field_proof_recovery"]
        valid = isinstance(recovery, Mapping) and (
            source.get("status") in ("passed", "degraded", "failed")
            and recovery.get("scope") == "exact_published_field_proof_materials"
            and recovery.get("read_only_source") is True and recovery.get("isolated_copy") is True
            and type(recovery.get("network_request_count_complete")) is bool
            and type(recovery.get("source_data_writes")) is int and recovery.get("source_data_writes") == 0
            and all(recovery.get(name) is False for name in (
                "production_adopted", "field_correctness_verified", "full_market_verified", "service_http_checked",
            ))
            and all(type(recovery.get(name)) is int and 0 <= recovery[name] <= limit for name, limit in (
                ("planned_objects", 52), ("attempted_objects", 52), ("network_requests", 52),
                ("exact_text_objects", 52), ("recovered_objects", 52), ("target_fields", 68),
                ("reproved_fields", 68), ("unreproved_fields", 68),
            ))
            and all(isinstance(recovery.get(name), str) and re.fullmatch(r"[0-9a-f]{64}", recovery[name]) is not None
                    for name in ("source_publication_hash", "field_rule_hash"))
        )
        if valid and isinstance(recovery, Mapping):
            counts = {name: SafeNonnegativeInt(recovery.get(name)) or 0 for name in (
                "planned_objects", "target_fields", "attempted_objects", "network_requests",
                "recovered_objects", "exact_text_objects", "reproved_fields", "unreproved_fields",
            )}
            valid = (0 < counts["planned_objects"] and 0 < counts["target_fields"]
                     and counts["attempted_objects"] <= counts["planned_objects"]
                     and counts["network_requests"] <= counts["attempted_objects"]
                     and counts["recovered_objects"] <= counts["exact_text_objects"] <= counts["attempted_objects"]
                     and counts["reproved_fields"] + counts["unreproved_fields"] == counts["target_fields"])
            if source.get("status") == "passed":
                valid = valid and (recovery.get("source_unchanged") is True and recovery.get("budget_exhausted") is False
                                   and recovery.get("network_request_count_complete") is True
                                   and recovery.get("complete") is True and source.get("findings") == []
                                   and counts["recovered_objects"] == counts["planned_objects"]
                                   and counts["unreproved_fields"] == 0)
        return replace(result, payload=dict(source, status=source.get("status") if valid else "failed"))
    if "field_proof_audit" in summary:
        audit = summary["field_proof_audit"]
        valid = isinstance(audit, Mapping) and (
            source.get("status") in ("passed", "degraded", "failed")
            and audit.get("read_only") is True and audit.get("scope") == "current_rules_published_verified_fields"
            and all(audit.get(name) is False for name in (
                "production_adopted", "field_correctness_verified", "full_market_verified", "http_checked",
            ))
            and all(type(audit.get(name)) is int and audit.get(name) == 0 for name in ("network_requests", "source_data_writes"))
        )
        if valid and source.get("status") == "passed" and isinstance(audit, Mapping):
            count = audit.get("target_fields")
            valid = (audit.get("complete") is True and audit.get("stable_read") is True
                     and audit.get("budget_exhausted") is False and source.get("findings") == []
                     and type(count) is int and count > 0
                     and all(type(audit.get(key)) is int and audit.get(key) == count for key in ("checked_fields", "reproved_fields"))
                     and audit.get("current_extraction_hash") == audit.get("extraction_hash")
                     and type(audit.get("unreproved_fields")) is int and audit.get("unreproved_fields") == 0
                     and all(isinstance(audit.get(key), str) and re.fullmatch(r"[0-9a-f]{64}", audit[key]) is not None
                             for key in ("publication_hash", "extraction_hash", "current_extraction_hash", "field_rule_hash")))
        return replace(result, payload=dict(source, status=source.get("status") if valid else "failed"))
    if "consumer_audit" in summary:
        audit = summary["consumer_audit"]
        http_requested = isinstance(audit, Mapping) and audit.get("scope") == "formal_reader_and_document_http"
        valid = isinstance(audit, Mapping) and (
            source.get("status") in ("passed", "degraded", "failed")
            and audit.get("read_only") is True and audit.get("scope") in ("formal_reader_consistency_only", "formal_reader_and_document_http")
            and all(audit.get(name) is False for name in (
                "collection_checked", "recovery_planned", "field_correctness_verified", "full_market_verified",
            ))
            and (http_requested or audit.get("http_checked") is False)
        )
        if valid and source.get("status") == "passed" and isinstance(audit, Mapping):
            read = audit.get("consumer_read")
            valid = (
                audit.get("complete") is True and audit.get("stable_read") is True
                and audit.get("budget_exhausted") is False and source.get("findings") == []
                and all(isinstance(audit.get(key), str) and re.fullmatch(r"[0-9a-f]{64}", audit[key]) is not None
                        for key in ("publication_hash", "extraction_hash"))
                and isinstance(audit.get("published_at"), str)
                and isinstance(read, Mapping) and read.get("http_checked") is False
                and all(read.get(name) is True for name in (
                    "checked", "facts_equal", "fields_equal", "publication_equal", "document_links_equal", "consistent",
                ))
                and type(read.get("stocks")) is int and 0 < read["stocks"] <= 12000
                and type(read.get("fields")) is int and read["fields"] >= 0
                and type(read.get("document_links")) is int and 0 <= read["document_links"] <= 120_000
            )
            if valid and http_requested and isinstance(read, Mapping):
                http = audit.get("http_audit")
                valid = (
                    audit.get("http_checked") is True and isinstance(http, Mapping)
                    and http.get("scope") == "published_company_document_http"
                    and http.get("expected_publication_hash") == http.get("loaded_identity") == audit.get("publication_hash")
                    and http.get("codes") == read.get("stocks") and type(http.get("codes")) is int
                    and http.get("verified_links") == read.get("document_links") and type(http.get("verified_links")) is int
                    and http["verified_links"] > 0 and type(http.get("http_requests")) is int and http["http_requests"] > 0
                    and type(http.get("invalid_queries_rejected")) is int and http["invalid_queries_rejected"] == 5
                    and all(http.get(key) is True for key in ("passed", "complete", "source_unchanged", "server_stopped", "resources_stopped"))
                    and all(type(http.get(key)) is int and http[key] == 0 for key in (
                        "handler_file_attempts", "handler_sql_attempts", "handler_network_attempts", "external_network_attempts", "business_write_attempts",
                    ))
                    and all(http.get(key) is False for key in (
                        "budget_exhausted", "source_admission_verified", "production_enabled", "full_sync_verified", "performance_accepted",
                    ))
                    and http.get("failure") is None and isinstance(http.get("links_digest"), str)
                    and re.fullmatch(r"[0-9a-f]{64}", http["links_digest"]) is not None
                    and isinstance(http.get("source_payload_sha256_before"), list)
                    and len(http["source_payload_sha256_before"]) == 3
                    and all(item is None or isinstance(item, str) and re.fullmatch(r"[0-9a-f]{64}", item) is not None
                            for item in http["source_payload_sha256_before"])
                    and http.get("source_payload_sha256_before") == http.get("source_payload_sha256_after")
                )
        return replace(result, payload=dict(source, status=source.get("status") if valid else "failed"))
    return result


def ProjectCompanyRiskComparisonDetails(value: object) -> dict[str, object]:
    comparison = ProjectMapping(value)
    projected = {key: comparison.get(key) for key in (
        "read_only", "complete", "stable_read", "baseline_sha256", "baseline_risks", "new_risks",
        "exactly_preserved", "publication_hash", "baseline_publication_hash", "all_old_risks_and_evidence_preserved",
        "missing_means_resolved", "field_correctness_verified",
    )}
    for name, keys in (
        ("missing", ("code", "event_key")),
        ("changed_requires_review", ("code", "event_key", "changed_fields", "original_evidence_retained", "evidence_identity_confirmed")),
    ):
        rows = comparison.get(name)
        projected[name] = [
            {key: row.get(key) for key in keys}
            for row in (rows[:10_000] if isinstance(rows, list) else []) if isinstance(row, dict)
        ]
    return projected


def ProjectCompanyResume(
    _result: DiagnosticResult, source: Mapping[str, object], payload: dict[str, object]
) -> None:
    from scripts.download.company.company_field_audit import ProjectCompanyFieldAudit

    summary = ProjectMapping(source.get("summary"))
    selected = {
        key: summary.get(key)
        for key in (
            "isolated_backup",
            "implementation_digest",
            "selected_slices",
            "completed_slices",
            "covered_slices",
            "saved_pages_replayed",
            "document_sample_limit",
            "directory_only",
        )
    }
    consumer_audit = ProjectMapping(summary.get("consumer_audit"))
    qualification_audit = ProjectMapping(summary.get("source_qualification_audit"))
    if qualification_audit:
        selected["source_qualification_audit"] = ProjectCompanySourceQualification(qualification_audit)
    field_proof = ProjectMapping(summary.get("field_proof_audit"))
    recovery = ProjectMapping(summary.get("field_proof_recovery"))
    if recovery:
        selected["field_proof_recovery"] = {
            **{key: recovery.get(key) for key in (
                "scope", "read_only_source", "isolated_copy", "complete", "observed_at",
                "source_data_writes", "network_requests", "network_request_count_complete", "source_publication_hash", "field_rule_hash",
                "planned_objects", "attempted_objects", "exact_text_objects", "recovered_objects",
                "target_fields", "reproved_fields", "unreproved_fields", "source_unchanged", "budget_exhausted",
                "production_adopted", "field_correctness_verified", "full_market_verified", "service_http_checked",
            )},
            **{name: [
                {key: row.get(key) for key in fields}
                for row in rows[:limit] if isinstance(row, Mapping)
            ] if isinstance(rows := recovery.get(name), list) else [] for name, fields, limit in (
                ("material_observations", ("source_key", "code", "status", "requests", "failure", "same_pdf", "same_body", "recovered"), 52),
                ("field_results", ("code", "event_id", "field", "state", "reason", "reproved"), 68),
            )},
        }
    if field_proof:
        rows = field_proof.get("items")
        failures = ProjectMapping(field_proof.get("material_failures"))
        basis = ProjectMapping(field_proof.get("unreproved_basis"))
        selected["field_proof_audit"] = {
            **{key: field_proof.get(key) for key in (
                "read_only", "scope", "observed_at", "complete", "stable_read", "budget_exhausted",
                "publication_hash", "extraction_hash", "current_extraction_hash", "field_rule_hash", "target_fields", "checked_fields",
                "reproved_fields", "unreproved_fields", "checked_stocks", "material_reads", "items_truncated",
                "network_requests", "source_data_writes", "production_adopted", "field_correctness_verified",
                "full_market_verified", "http_checked",
            )},
            "material_failures": {key: value for key, value in failures.items() if key in {
                "OSError", "FileNotFoundError", "PermissionError", "ValueError", "EOFError", "BadGzipFile", "UnicodeDecodeError",
            } and type(value) is int and value >= 0},
            "unreproved_basis": {key: value for key, value in basis.items() if key in {
                "source_missing_or_ambiguous", "material_identity_changed", "current_valid_receipt_missing",
                "original_body_released", "released_text_present", "original_body_missing", "current_rule_not_reproduced",
            } and type(value) is int and value >= 0},
            "items": [{key: row.get(key) for key in ("code", "event_id", "field", "state", "reason", "basis")}
                      for row in rows[:100] if isinstance(row, Mapping)] if isinstance(rows, list) else [],
        }
    if consumer_audit:
        read = ProjectMapping(consumer_audit.get("consumer_read"))
        selected["consumer_audit"] = {
            **{key: consumer_audit.get(key) for key in (
                "read_only", "scope", "observed_at", "complete", "budget_exhausted", "stable_read",
                "publication_hash", "extraction_hash", "published_at", "collection_checked", "recovery_planned",
                "field_correctness_verified", "full_market_verified", "http_checked",
            )},
            "consumer_read": {key: read.get(key) for key in _CONSUMER_READ_FIELDS},
            **({"http_audit": {key: http.get(key) for key in _COMPANY_HTTP_FIELDS}}
               if (http := ProjectMapping(consumer_audit.get("http_audit"))) else {}),
        }
    runs = summary.get("runs")
    document_download = ProjectMapping(summary.get("document_download_audit"))
    if document_download:
        observations = document_download.get("observations")
        encrypted = document_download.get("encrypted_observations")
        selected["document_download_audit"] = {
            "read_only": document_download.get("read_only"),
            "active_writes": document_download.get("active_writes"),
            "pending_records": document_download.get("pending_records"),
            "sample_size": document_download.get("sample_size"),
            "complete": document_download.get("complete"),
            "production_passed": document_download.get("production_passed"),
            "encrypted_observations": [
                {key: row.get(key) for key in (
                    "disclosure_id", "read_only", "status_code", "same_pdf", "metadata_exit_code", "encrypted",
                    "pages", "password_required", "text_exit_code", "text_bytes", "failure",
                )}
                for row in (encrypted[:3] if isinstance(encrypted, list) else []) if isinstance(row, dict)
            ],
            "observations": [
                {key: row.get(key) for key in (
                    "disclosure_id", "record", "variant", "timeout_seconds", "io_timeout_seconds", "passed", "is_pdf", "payload_hash", "failure", "cause",
                    "text_extracted", "characters",
                )} | {"attempts": [
                    {key: attempt.get(key) for key in (
                        "seconds", "response_bytes", "status_code", "failure", "phase",
                    )}
                    for attempt in (row.get("attempts", [])[:1] if isinstance(row.get("attempts"), list) else [])
                    if isinstance(attempt, dict)
                ]}
                for row in (observations[:10] if isinstance(observations, list) else [])
                if isinstance(row, dict)
            ],
        }
    ocr = ProjectMapping(summary.get("ocr_audit"))
    if ocr:
        selected["ocr_audit"] = {key: ocr.get(key) for key in (
            "sample_size", "active_writes", "policy", "passed", "characters", "confidence", "same_pdf",
            "failure", "diagnostic", "seconds", "reason", "samples", "recovered_documents",
        )}
    pipeline = ProjectMapping(summary.get("pipeline_audit"))
    if pipeline:
        pipeline_runs = pipeline.get("runs")
        selected["pipeline_audit"] = {
            **{key: pipeline.get(key) for key in (
                "isolated_sample", "source_admission_verified", "production_enabled", "performance_accepted",
                "full_sync_verified", "equivalent_facts", "equivalent_documents",
            )},
            "runs": [
                {
                    key: row.get(key)
                    for key in (
                        "workers", "pacing", "sample_documents", "seconds", "failures", "facts_digest",
                        "extracted_documents", "documents_digest", "restart_unchanged",
                    )
                } | {
                    "directory": {key: ProjectMapping(row.get("directory")).get(key)
                                  for key in ("complete", "pages", "rows", "failure", "digest")}
                                  if row.get("directory") is not None else None,
                    "operations": [{
                        **{key: entry.get(key) for key in (
                            "operation", "calls", "wall_seconds", "thread_cpu_seconds", "inflight_calls",
                            "oldest_inflight_seconds", "inflight_duration_complete", "untracked_inflight_calls",
                        )},
                        "failures": [{key: failure.get(key) for key in ("category", "calls")}
                                     for failure in operation_failures[:32] if isinstance(failure, Mapping)]
                                    if isinstance(operation_failures := entry.get("failures"), list) else [],
                    } for entry in operations[:64] if isinstance(entry, Mapping)]
                    if isinstance(operations := row.get("operations"), list) else [],
                }
                for row in (pipeline_runs[:2] if isinstance(pipeline_runs, list) else [])
                if isinstance(row, dict)
            ],
        }
    database = ProjectMapping(summary.get("database"))
    compaction = ProjectMapping(summary.get("compaction"))
    if compaction:
        selected["compaction"] = {
            key: compaction.get(key)
            for key in (
                "isolated_copy",
                "before_bytes",
                "after_bytes",
                "removed_completed_members",
                "retained_data_equal",
            )
        }
    if database:
        projected_database = {
            key: database.get(key)
            for key in (
                "scope",
                "read_only",
                "complete",
                "budget_exhausted",
                "failure_category",
                "failure_code",
                "incompatible_stores",
                "field_correctness_verified",
                "full_market_verified",
                "pdf_archived",
                "database_bytes",
                "free_bytes",
                "announcement_records",
                "extracted_bodies",
                "retained_bodies",
                "pending_ranges",
                "pending_documents",
                "recorded_retry_cooling",
                "recorded_retry_ready",
                "deterministic_failures",
                "retry_payload_hashes",
                "ocr_diagnostics",
                "retained_failed_pdfs",
                "failure_history",
                "failure_receipts",
                "retry_inventory",
                "file_inventory_is_atomic",
            )
        }
        requests = ProjectMapping(database.get("request_history"))
        if requests:
            projected_database["request_history"] = {key: requests.get(key) for key in (
                "available", "attempts", "failed_attempts", "later_success", "same_step_success",
                "unobserved_replaced", "unconfirmed", "failures", "step_failures",
            )}
        failures = ProjectMapping(database.get("failure_objects"))
        if failures:
            projected_failures = {key: failures.get(key) for key in (
                "available", "stable_read", "events", "unidentified_events", "population_stocks", "population_hash",
                "publication_hash", "extraction_hash", "configuration_hash", "object_count", "states",
                "file_inventory_available", "file_events", "file_failures", "file_objects", "invalid_files", "files_truncated",
                "recovered_bodies", "pending_bodies", "unconfirmed_bodies",
            )}
            objects = failures.get("objects")
            projected_failures["objects"] = [
                {key: row.get(key) for key in (
                    "source_key", "record_hash", "events", "state", "file_events", "last_failure_at", "recovery_seconds",
                )}
                for row in (objects[:50] if isinstance(objects, list) else []) if isinstance(row, dict)
            ]
            projected_failures["truncated"] = isinstance(objects, list) and len(objects) > 50
            projected_database["failure_objects"] = projected_failures
        tables = database.get("table_bytes")
        projected_database["table_bytes"] = [
            {"name": row.get("name"), "bytes": row.get("bytes")}
            for row in (tables[:64] if isinstance(tables, list) else [])
            if isinstance(row, dict)
        ]
        formal = ProjectMapping(database.get("formal"))
        projected_formal = {key: formal.get(key) for key in ("available", "database_bytes", "stocks")}
        formal_tables = formal.get("table_bytes")
        projected_formal["table_bytes"] = [
            {"name": row.get("name"), "bytes": row.get("bytes")}
            for row in (formal_tables[:64] if isinstance(formal_tables, list) else [])
            if isinstance(row, dict)
        ]
        projected_database["formal"] = projected_formal
        publication = ProjectMapping(database.get("publication"))
        projected_publication = {
            key: publication.get(key)
            for key in (
                "available", "observed_at", "scope", "publication_hash", "extraction_hash", "published_at",
                "population_stocks", "published_stocks", "unpublished_stocks", "dirty_stocks", "stable_read",
                "outside_population_dirty_stocks",
            )
        }
        for name, keys in (
            ("coverage", ("announcement_start_min", "announcement_start_max", "announcement_end_min",
                          "announcement_end_max", "unlock_end_min", "unlock_end_max", "unlock_required_end",
                          "unlock_incomplete_stocks", "pending_document_references")),
            ("ongoing_risks", ("events", "stocks", "older_than_year", "missing_evidence_events")),
            ("receipts", ("checked", "awaiting_publication_documents", "released_without_receipts")),
            ("consumer_read", _CONSUMER_READ_FIELDS),
        ):
            fields = ProjectMapping(publication.get(name))
            projected_publication[name] = {key: fields.get(key) for key in keys}
        for name, keys, limit in (
            ("component_states", ("component", "state", "stocks"), 12),
            ("reviews", ("scope", "reason", "records", "stocks"), 125),
        ):
            rows = publication.get(name)
            projected_publication[name] = [
                {key: row.get(key) for key in keys}
                for row in (rows[:limit] if isinstance(rows, list) else [])
                if isinstance(row, dict)
            ]
        findings = publication.get("findings")
        projected_publication["findings"] = [
            item for item in (findings[:16] if isinstance(findings, list) else [])
            if isinstance(item, str) and item in {
                "company_formal_unavailable", "company_publication_missing", "company_population_empty",
                "company_population_unpublished", "company_publication_dirty", "company_components_incomplete",
                "company_unlock_180_days_incomplete", "company_reviews_pending", "company_risk_evidence_missing",
                "company_released_body_receipt_missing", "company_audit_concurrent_change",
                "company_field_integrity_failed", "company_applicable_fields_missing",
                "company_financial_source_identity_unconfirmed", "company_latest_financial_fields_missing",
                "company_consumer_read_not_verified", "company_failure_inventory_incomplete",
                "company_failure_audit_concurrent_change",
            }
        ]
        field_audit = ProjectMapping(publication.get("field_audit"))
        if field_audit:
            projected_publication["field_audit"] = ProjectCompanyFieldAudit(field_audit)
        projected_database["publication"] = projected_publication
        risk_comparison = ProjectMapping(database.get("risk_comparison"))
        if risk_comparison:
            projected_database["risk_comparison"] = ProjectCompanyRiskComparisonDetails(risk_comparison)
        for name, count_key in (("partition_failures", "ranges"), ("document_failures", "documents")):
            rows = database.get(name)
            projected_database[name] = [
                {"failure": row.get("failure"), count_key: row.get(count_key)}
                for row in (rows[:64] if isinstance(rows, list) else [])
                if isinstance(row, dict)
            ]
        classes = database.get("document_failure_classes")
        recent_failures = database.get("recent_document_failures")
        projected_database["recent_document_failures"] = [
            {key: row.get(key) for key in ("disclosure_id", "failure", "attempted_at", "retry_at", "payload_hash")}
            for row in (recent_failures[:10] if isinstance(recent_failures, list) else [])
            if isinstance(row, dict)
        ]
        projected_database["document_failure_classes"] = [
            {"class": row.get("class"), "documents": row.get("documents")}
            for row in (classes[:16] if isinstance(classes, list) else [])
            if isinstance(row, dict)
        ]
        extractions = database.get("document_extractions")
        projected_database["document_extractions"] = [
            {"method": row.get("method"), "documents": row.get("documents")}
            for row in (extractions[:4] if isinstance(extractions, list) else [])
            if isinstance(row, dict)
        ]
        if database.get("scope") == "failure_history":
            projected_database = {key: projected_database[key] for key in (
                "scope", "read_only", "field_correctness_verified", "full_market_verified", "file_inventory_is_atomic",
                "pdf_archived", "request_history", "failure_history", "retained_failed_pdfs", "failure_receipts",
                "failure_objects",
            ) if key in projected_database}
            findings = source.get("findings")
            if isinstance(findings, list):
                warnings = [
                    {"code": code, "severity": "warning"}
                    for code in findings[:16] if isinstance(code, str) and code in {
                        "company_failure_inventory_incomplete", "company_failure_audit_concurrent_change",
                        "company_request_history_unavailable", "company_failed_requests_without_later_success",
                        "company_failure_files_unavailable", "company_publication_missing", "company_failure_recovery_pending",
                    }
                ]
                if warnings:
                    payload["findings"] = warnings
        selected["database"] = projected_database
    selected["runs"] = (
        [
            {
                key: run.get(key)
                for key in (
                    "interrupted",
                    "pages",
                    "document_attempts",
                    "pending_slices",
                    "sampled_pending_documents",
                    "failures",
                    "elapsed_seconds",
                )
            }
            for run in runs[:3]
            if isinstance(run, dict)
        ]
        if isinstance(runs, list)
        else []
    )
    audit = ProjectMapping(summary.get("query_audit"))
    if audit:
        audit_pages = audit.get("pages")
        audit_totals = audit.get("totals")
        pagination = audit.get("pagination")
        selected["query_audit"] = {
            "pagination": [
                {
                    key: row.get(key)
                    for key in ("market", "date", "page_size", "total", "page_rows", "equivalent", "failure", "seconds")
                }
                for row in (pagination[:9] if isinstance(pagination, list) else [])
                if isinstance(row, dict)
            ],
            "category_filter": audit.get("category_filter"),
            "read_only": audit.get("read_only"),
            "pages": [
                {
                    key: row.get(key)
                    for key in (
                        "market",
                        "start",
                        "end",
                        "plate",
                        "page",
                        "members",
                        "total",
                        "rows",
                        "outside_codes",
                        "same_issuer",
                        "b_share_rows",
                        "code_prefixes",
                        "failure",
                        "order",
                    )
                }
                for row in (audit_pages[:192] if isinstance(audit_pages, list) else [])
                if isinstance(row, dict)
            ],
            "totals": [
                {
                    key: row.get(key)
                    for key in (
                        "market",
                        "start",
                        "parent_total",
                        "board_total",
                        "group_total",
                        "sample_complete",
                    )
                }
                for row in (audit_totals[:3] if isinstance(audit_totals, list) else [])
                if isinstance(row, dict)
            ],
        }
    payload["summary"] = selected
