"""Validate and project annual income, revision and alternative financial sources."""

from __future__ import annotations

import math
import re
from collections.abc import Mapping
from dataclasses import replace

from scripts.core.contracts import DiagnosticResult
from scripts.core.projection_values import SafeNonnegativeInt, SafeStringList, SafeText
from scripts.download.company.report_values import BoundedText, ConfigurationHash, FiniteNumber
from scripts.download.company.source_queries import ALTERNATIVE_FINANCIAL_FIELDS


def NormalizeFinancialRevision(result: DiagnosticResult, source: Mapping[str, object]) -> DiagnosticResult:
    revision = source["financial_revision_probe"]
    if not isinstance(revision, Mapping):
        return replace(result, payload=dict(source, status="failed"))
    queries = revision.get("queries")
    count = revision.get("request_count")
    valid = (
        source.get("status") in ("passed", "degraded", "failed")
        and revision.get("read_only") is True
        and all(revision.get(name) is False for name in (
            "production_adopted", "field_correctness_verified", "full_window_coverage_verified", "sort_verified",
            "issuer_revision_verified", "original_disclosure_verified",
        ))
        and type(count) is int and 0 <= count <= 3
        and isinstance(queries, list) and len(queries) == count
        and type(revision.get("request_limit")) is int and revision.get("request_limit") == 3
        and type(revision.get("max_response_bytes")) is int and revision.get("max_response_bytes") == 1024 * 1024
        and type(revision.get("update_filter_verified")) is bool
        and revision.get("support_status") in ("sample_verified", "unverified", "not_verified")
    )
    if revision.get("update_filter_verified") is True:
        valid = valid and revision.get("support_status") == "sample_verified" and count == 3
        if isinstance(queries, list):
            valid = valid and len(queries) == 3 and all(
                isinstance(query, Mapping) and query.get("query") == label
                and query.get("status") == status and type(query.get("row_count")) is int
                and query.get("row_count") == rows
                for query, label, status, rows in zip(queries, (
                    "baseline", "include_update_boundary", "exclude_update_boundary",
                ), ("decoded", "decoded", "empty"), (1, 1, 0), strict=False)
            )
    elif revision.get("support_status") == "sample_verified":
        valid = False
    if "production_fields_control" in revision:
        valid = valid and source.get("status") == "failed" and revision.get("update_filter_verified") is False
    revision_status = "degraded" if valid and source.get("status") != "failed" else "failed"
    return replace(result, payload=dict(source, status=revision_status))


def ProjectAnnualIncome(source: Mapping[str, object], payload: dict[str, object]) -> None:
    records = source.get("records")
    periods = source.get("requested_periods")
    observation = source.get("observation_status", source.get("status"))
    projected: list[dict[str, object]] = []
    for record in (records[:8] if isinstance(records, list) else []):
        if not isinstance(record, dict):
            continue
        row: dict[str, object] = {name: BoundedText(record.get(name), 64) for name in (
            "report_date", "disclosed_at", "updated_at", "currency", "record_hash",
        )}
        row["operating_revenue"] = FiniteNumber(record.get("operating_revenue"))
        projected.append(row)
    payload["summary"] = {
        "runtime_configuration_sha256": ConfigurationHash(source),
        "read_only": source.get("read_only") is True,
        "field_correctness_verified": False,
        "full_window_coverage_verified": False,
        "observation_status": observation if observation in ("decoded", "degraded") else None,
        "source": BoundedText(source.get("source")),
        "code": BoundedText(source.get("code"), 6),
        "requested_periods": [value[:10] for value in (periods[:8] if isinstance(periods, list) else []) if isinstance(value, str)],
        "records": projected,
        "records_truncated": isinstance(records, list) and len(records) > 8,
        "failure": BoundedText(source.get("failure")),
        "elapsed_seconds": FiniteNumber(source.get("elapsed_seconds")),
    }


def ProjectFinancialRevision(
    source: Mapping[str, object],
    revision: Mapping[str, object],
    payload: dict[str, object],
) -> None:
    fields = (
        "eps", "bps", "revenue_growth_pct", "profit_growth_pct", "core_profit_growth_pct",
        "roe_pct", "parent_profit", "core_profit",
    )
    report_fields = (
        "SECUCODE", "REPORT_DATE", "NOTICE_DATE", "UPDATE_DATE", "EPSJB", "BPS", "TOTALOPERATEREVETZ",
        "PARENTNETPROFITTZ", "KCFJCXSYJLRTZ", "ROEJQ", "PARENTNETPROFIT", "KCFJCXSYJLR",
    )
    record = revision.get("record")
    record = record if isinstance(record, Mapping) else {}
    values = record.get("values")
    values = values if isinstance(values, Mapping) else {}
    queries = revision.get("queries")
    queries = queries if isinstance(queries, list) else []
    projected_queries: list[dict[str, object]] = []
    for query in queries[:3]:
        if not isinstance(query, Mapping):
            continue
        digest = query.get("response_sha256")
        projected_queries.append({
            "query": query.get("query") if query.get("query") in (
                "baseline", "include_update_boundary", "exclude_update_boundary", "production_fields_control",
            ) else None,
            "status": query.get("status") if query.get("status") in ("decoded", "empty", "failed") else None,
            "provider_code": query.get("provider_code") if type(query.get("provider_code")) is int else None,
            "provider_success": query.get("provider_success") if type(query.get("provider_success")) is bool else None,
            "received_at": BoundedText(query.get("received_at"), 64),
            "response_sha256": digest if isinstance(digest, str) and re.fullmatch(r"[0-9a-f]{64}", digest) else None,
            **{name: SafeNonnegativeInt(query.get(name)) for name in (
                "http_status", "response_bytes", "reported_count", "reported_pages", "row_count",
            )},
            "missing_fields": [name for name in SafeStringList(query.get("missing_fields"), limit=12) if name in report_fields],
        })
    allowed_failures = (
            "company_financial_revision_deadline_exhausted", "company_financial_revision_clock_invalid",
            "company_financial_revision_response_size_invalid", "company_financial_revision_provider_rejected",
            "company_financial_revision_result_invalid", "company_financial_revision_identity_count_invalid",
            "company_financial_revision_row_invalid", "company_financial_revision_required_fields_missing",
            "company_financial_revision_record_absent", "company_financial_revision_inclusion_not_reproduced",
            "company_financial_revision_filter_ignored", "company_financial_revision_identity_mismatch",
            "company_financial_revision_time_invalid", "company_financial_revision_number_invalid",
            "OSError", "RuntimeError", "TypeError", "ValueError", "CompanySourceFailure", "HttpError",
            "HttpTimeout", "HttpConnectionError", "HttpCancelled", "CompanySourceCancelled", "HttpResponseTooLarge", "JSONDecodeError",
    )
    failure = revision.get("failure")
    failure = failure if isinstance(failure, str) and failure in allowed_failures else None
    payload["summary"] = {"runtime_configuration_sha256": ConfigurationHash(source)}
    projected: dict[str, object] = {
        **{name: BoundedText(revision.get(name), 64) for name in (
            "source", "report", "code", "report_date", "observed_at",
        )},
        "read_only": True, "production_adopted": False, "field_correctness_verified": False,
        "full_window_coverage_verified": False, "sort_verified": False,
        "issuer_revision_verified": False, "original_disclosure_verified": False,
        "update_filter_verified": revision.get("update_filter_verified") is True,
        "support_status": revision.get("support_status") if revision.get("support_status") in (
            "sample_verified", "unverified", "not_verified",
        ) else None,
        "request_limit": 3, "max_response_bytes": 1024 * 1024,
        "request_count": SafeNonnegativeInt(revision.get("request_count")),
        "elapsed_seconds": FiniteNumber(revision.get("elapsed_seconds")), "failure": failure,
        "queries": projected_queries,
    }
    payload["financial_revision_probe"] = projected
    if isinstance(revision.get("record"), Mapping):
        projected["record"] = {
            **{name: BoundedText(record.get(name), 64) for name in ("identity", "report_date", "notice_at", "updated_at")},
            "values": {name: FiniteNumber(values.get(name)) for name in fields},
            "missing_value_fields": [name for name in SafeStringList(record.get("missing_value_fields"), limit=8) if name in fields],
        }
    control = revision.get("production_fields_control")
    if isinstance(control, Mapping):
        control_values = control.get("values")
        control_values = control_values if isinstance(control_values, Mapping) else {}
        control_failure = control.get("failure")
        projected["production_fields_control"] = {
            "status": control.get("status") if control.get("status") in ("decoded", "empty", "failed") else None,
            "update_date_requested": False, "revision_verified": False,
            "failure": control_failure if isinstance(control_failure, str) and control_failure in allowed_failures else None,
            **{name: BoundedText(control.get(name), 64) for name in ("identity", "report_date", "notice_at")},
            "values": {name: FiniteNumber(control_values.get(name)) for name in fields},
            "missing_value_fields": [name for name in SafeStringList(control.get("missing_value_fields"), limit=8) if name in fields],
        }


def NormalizeFinancialAlternatives(result: DiagnosticResult, source: Mapping[str, object]) -> DiagnosticResult:
    valid = source.get("status") in ("passed", "degraded", "timed_out") and source.get("read_only") is True and (
        all(source.get(key) is False for key in (
            "production_adopted", "issuer_revision_verified", "population_coverage_verified", "field_correctness_verified",
        ))
    )
    return replace(result, error_code="invalid_company_financial_alternatives" if not valid else None)


def ProjectCompanyFinancialAlternatives(source: Mapping[str, object]) -> dict[str, object]:
    projected: dict[str, object] = {
        "probe": "financial_alternatives", "read_only": source.get("read_only") is True,
        **{key: False for key in ("production_adopted", "issuer_revision_verified", "population_coverage_verified", "field_correctness_verified")},
        **{key: SafeText(source.get(key)) for key in (
            "status", "observed_at", "runtime_configuration_sha256", "security_identity", "report_basis", "sina_core_growth_precision",
        )},
        **{key: SafeNonnegativeInt(source.get(key)) for key in (
            "request_limit", "report_limit_per_request", "physical_http_attempts", "response_bytes",
        )},
    }
    elapsed = source.get("elapsed_seconds")
    projected["elapsed_seconds"] = elapsed if isinstance(elapsed, (int, float)) and math.isfinite(elapsed) and elapsed >= 0 else None
    samples = source.get("samples")
    safe_samples = []
    for sample in samples[:16] if isinstance(samples, list) else []:
        if not isinstance(sample, Mapping) or sample.get("source") not in ("sina", "ths"):
            continue
        reports = sample.get("reports")
        safe_reports = []
        for report in reports[:2] if isinstance(reports, list) else []:
            if not isinstance(report, Mapping):
                continue
            metrics = report.get("metrics")
            safe_metrics: dict[str, float | None] = {}
            if isinstance(metrics, Mapping):
                for field in ALTERNATIVE_FINANCIAL_FIELDS:
                    value = metrics.get(field)
                    safe_metrics[field] = float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) else None
            safe_reports.append({**{key: SafeText(report.get(key)) for key in ("report_date", "disclosed_on", "currency")}, "metrics": safe_metrics})
        safe_samples.append({**{key: SafeText(sample.get(key)) for key in ("source", "code", "status", "failure", "response_sha256")}, "reports": safe_reports})
    projected["samples"] = safe_samples
    comparisons = source.get("comparisons")
    safe_comparisons = []
    for comparison in comparisons[:16] if isinstance(comparisons, list) else []:
        if not isinstance(comparison, Mapping):
            continue
        differences = comparison.get("differences")
        safe_comparisons.append({
            **{key: SafeText(comparison.get(key)) for key in ("code", "report_date")},
            **{key: SafeNonnegativeInt(comparison.get(key)) for key in ("comparable_fields", "mismatched_fields")},
            "differences": [field for field in differences[:8] if field in ALTERNATIVE_FINANCIAL_FIELDS] if isinstance(differences, list) else [],
        })
    projected["comparisons"] = safe_comparisons
    return projected
