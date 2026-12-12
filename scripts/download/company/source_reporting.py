"""Validate structured source queries and project field-level evidence."""

from __future__ import annotations

import math
import re
from collections.abc import Mapping
from dataclasses import replace

from scripts.core.contracts import DiagnosticResult
from scripts.core.projection_values import ProjectMapping, SafeNonnegativeInt, SafeStringList, SafeText
from scripts.download.company.company_official_financial_audit import ProjectCompanyOfficialFinancialAudit
from scripts.download.company.financial_reporting import ProjectFinancialRevision
from scripts.download.company.report_values import BoundedCount, BoundedText, ConfigurationHash, FiniteNumber
from scripts.download.company.source_queries import STRUCTURED_WINDOW_PAGE_LIMIT, STRUCTURED_WINDOW_PAGE_SIZE
from trader.download.domain.company_evidence import EvidenceMarket

_FINANCIAL_PAGE_COLUMNS = (
    "SECUCODE", "REPORT_DATE", "NOTICE_DATE", "EPSJB", "BPS", "TOTALOPERATEREVETZ",
    "PARENTNETPROFITTZ", "KCFJCXSYJLRTZ", "ROEJQ", "PARENTNETPROFIT", "KCFJCXSYJLR",
)
_FINANCIAL_SOURCE_COLUMNS = (
    "SECUCODE", "SECURITY_CODE", "REPORT_DATE", "REPORT_TYPE", "NOTICE_DATE", "UPDATE_DATE", "CURRENCY",
    *_FINANCIAL_PAGE_COLUMNS[3:],
)


def _structured_code(value: object) -> str | None:
    if not isinstance(value, str) or re.fullmatch(r"[0-9]{6}", value) is None:
        return None
    try:
        EvidenceMarket(value)
    except ValueError:
        return None
    return value


def NormalizeStructuredPage(result: DiagnosticResult, source: Mapping[str, object]) -> DiagnosticResult:
    observation = source.get("observation_status", source.get("status"))
    calls, attempts = source.get("fetch_invocations"), source.get("physical_http_attempts")
    key_filter = source.get("key_filter_requested") is True
    source_records = source.get("financial_source_records_requested", False)
    codes = source.get("requested_codes")
    key_count = len(codes) if isinstance(codes, list) else 0
    request_limit = 2 if key_filter else 1
    valid = (
        observation in ("decoded", "empty", "failed", "timed_out", "skipped")
        and source.get("component") in ("financial", "pledge", "unlock")
        and source.get("read_only") is True
        and all(source.get(name) is False for name in (
            "production_adopted", "field_correctness_verified", "full_window_coverage_verified",
            "latest_snapshot_verified", "key_lookup_verified", "revision_index_verified",
        ))
        and type(source.get("key_filter_requested")) is bool
        and type(source_records) is bool
        and type(calls) is int and 0 <= calls <= request_limit
        and (attempts is None or type(attempts) is int and 0 <= attempts <= request_limit)
        and all(type(source.get(name)) is int and source.get(name) == expected for name, expected in (
            ("page_limit", request_limit), ("request_limit", request_limit),
            ("page_size", key_count if key_filter else 500),
            ("max_response_bytes", 1024 * 1024 if key_filter or source_records else 16 * 1024 * 1024), ("pages_followed", 0),
        ))
    )
    if source_records:
        valid = valid and not key_filter and source.get("component") == "financial" and (
            source.get("requested_fields") == list(_FINANCIAL_SOURCE_COLUMNS)
            and source.get("remote_column_projection_requested") is True
        )
        if observation in ("decoded", "empty"):
            valid = valid and _valid_financial_source_records(source)
    if key_filter:
        valid = valid and source.get("component") == "financial" and isinstance(codes, list) and (
            2 <= len(codes) <= 8 and all(isinstance(code, str) and _structured_code(code) is not None for code in codes)
            and len(set(codes)) == len(codes)
        )
        valid = valid and source.get("request_style") == "APP_F10_MAINFINADATA" and (
            source.get("remote_column_projection_requested") is False and source.get("requested_fields") == []
            and source.get("required_fields") == list(_FINANCIAL_PAGE_COLUMNS)
        )
        key_probe = source.get("key_filter_probe")
        if isinstance(key_probe, Mapping):
            queries = key_probe.get("queries")
            verified = key_probe.get("filter_verified")
            valid = valid and isinstance(queries, list) and len(queries) == calls and type(verified) is bool and (
                key_probe.get("support_status") == ("sample_verified" if verified else "not_verified")
                and key_probe.get("date_filter_independently_verified") is False
                and key_probe.get("codes") == codes and key_probe.get("report_date") == source.get("requested_report_date")
                and key_probe.get("request_style") == source.get("request_style")
            )
            if verified:
                valid = valid and calls == 2 and (attempts is None or attempts == 2) and isinstance(queries, list) and isinstance(codes, list) and all(
                    isinstance(query, Mapping) and query.get("query") == label and query.get("status") == "decoded"
                    and query.get("selected_codes") == selected
                    and query.get("request_style") == source.get("request_style")
                    and type(query.get("http_status")) is int and query.get("http_status") == 200
                    and type(query.get("provider_code")) is int and query.get("provider_code") == 0
                    and query.get("provider_success") is True
                    and all(type(query.get(name)) is int and query.get(name) == expected for name, expected in (
                        ("raw_rows", len(selected)), ("reported_total", len(selected)), ("reported_pages", 1),
                    ))
                    for query, label, selected in zip(queries, ("batch", "exclude_last_key"), (codes, codes[:-1]), strict=False)
                )
        else:
            valid = valid and calls == 0 and observation == "skipped"
    page_status = "degraded" if valid and observation not in ("failed", "timed_out") and source.get("status") not in (
        "failed", "timed_out", "cancelled",
    ) else "failed"
    return replace(result, payload=dict(source, status=page_status, observation_status=observation))


def NormalizeSourceProbe(result: DiagnosticResult, source: Mapping[str, object]) -> DiagnosticResult:
    status = source.get("status")
    if status in ("failed", "timed_out", "cancelled", "skipped", "empty"):
        return result
    annual = result.name == "company_annual_income_source"
    native_statuses = ("decoded", "degraded") if annual else ("passed", "degraded")
    observation = source.get("observation_status", status)
    valid = (
        status in native_statuses
        and observation in native_statuses
        and source.get("read_only") is True
        and source.get("field_correctness_verified") is False
        and source.get("full_window_coverage_verified") is False
    )
    if annual:
        valid = valid and isinstance(source.get("requested_periods"), list) and (
            observation != "decoded" or isinstance(source.get("records"), list)
        )
    else:
        valid = valid and source.get("production_adopted") is False and isinstance(source.get("sources"), list)
    return replace(result, payload=dict(source, status="degraded" if valid else "failed", observation_status=observation))


def _valid_financial_source_records(source: Mapping[str, object]) -> bool:
    records = source.get("source_records")
    if not isinstance(records, Mapping):
        return False
    raw, accepted, excluded = (records.get(name) for name in ("raw_rows", "accepted_rows", "excluded_rows"))
    unknown, nulls = (records.get(name) for name in ("source_updated_at_unknown_rows", "source_null_fields"))
    digest = records.get("response_sha256")
    return (
        type(raw) is int and type(accepted) is int and type(excluded) is int
        and 0 <= accepted <= raw <= 500 and excluded == raw - accepted
        and raw == source.get("raw_rows") and accepted == source.get("decoded_rows")
        and type(unknown) is int and 0 <= unknown <= accepted
        and type(nulls) is int and 0 <= nulls <= accepted * 8
        and records.get("currency") == "CNY" and records.get("issuer_revision_verified") is False
        and records.get("original_disclosure_verified") is False
        and records.get("business_key") == "code_report_date"
        and records.get("hash_basis") == "normalized_same_source_row"
        and isinstance(digest, str) and re.fullmatch(r"[0-9a-f]{64}", digest) is not None
    )


def ProjectStructuredPage(source: Mapping[str, object], payload: dict[str, object]) -> None:
    component = source.get("component")
    columns = {
        "financial": _FINANCIAL_PAGE_COLUMNS,
        "pledge": ("SECURITY_CODE", "TRADE_DATE", "PLEDGE_RATIO"),
        "unlock": ("SECURITY_CODE", "FREE_DATE", "TOTAL_RATIO"),
    }.get(component if isinstance(component, str) else "", ())
    if source.get("financial_source_records_requested") is True and component == "financial":
        columns = _FINANCIAL_SOURCE_COLUMNS
    fields = source.get("fields")
    projected = []
    for field in (fields[:8] if isinstance(fields, list) else []):
        if not isinstance(field, Mapping) or field.get("field") not in columns:
            continue
        projected.append({
            "field": field["field"],
            **{name: BoundedCount(field.get(name), 500) for name in ("non_null_rows", "decoded_null_rows")},
        })
    observation = source.get("observation_status", source.get("status"))
    discovery = source.get("normal_path_discovery")
    summary: dict[str, object] = {
        "runtime_configuration_sha256": ConfigurationHash(source), "probe": "structured_page",
        "source": "eastmoney", "read_only": source.get("read_only") is True,
        "key_filter_requested": source.get("key_filter_requested") is True,
        "requested_codes": [code for code in SafeStringList(source.get("requested_codes"), limit=8) if _structured_code(code) is not None],
        "requested_report_date": BoundedText(source.get("requested_report_date"), 10),
        "request_style": "APP_F10_MAINFINADATA" if source.get("request_style") == "APP_F10_MAINFINADATA" else None,
        "remote_column_projection_requested": source.get("remote_column_projection_requested") is True,
        "component": component if component in ("financial", "pledge", "unlock") else None,
        "observation_status": observation if observation in ("decoded", "empty", "failed", "timed_out", "skipped") else None,
        **{name: False for name in (
            "production_adopted", "field_correctness_verified", "full_window_coverage_verified",
            "latest_snapshot_verified", "key_lookup_verified", "revision_index_verified",
        )},
        **{name: BoundedText(source.get(name), 64) for name in ("observed_at", "window_start", "window_end", "failure")},
        **{name: BoundedCount(source.get(name), limit) for name, limit in (
            ("fetch_invocations", 1_000_000), ("physical_http_attempts", 1_000_000), ("request_limit", 2), ("page_limit", 2),
            ("page_size", 500), ("pages_followed", 0), ("raw_rows", 500), ("decoded_rows", 500),
            ("reported_pages", 256), ("reported_total", 128000),
            ("max_response_bytes", 16 * 1024 * 1024), ("response_bytes", 16 * 1024 * 1024),
        )},
        "normal_path_discovery": discovery if discovery in ("pledge_day_required", "none_in_current_fetch") else None,
        "more_pages_available": source.get("more_pages_available") if type(source.get("more_pages_available")) is bool else None,
        "requested_fields": [field for field in SafeStringList(source.get("requested_fields"), limit=15) if field in columns],
        "required_fields": [field for field in SafeStringList(source.get("required_fields"), limit=11) if field in columns],
        "fields": projected, "elapsed_seconds": FiniteNumber(source.get("elapsed_seconds")),
    }
    payload["summary"] = summary
    summary["financial_source_records_requested"] = source.get("financial_source_records_requested") is True
    records = source.get("source_records")
    if source.get("financial_source_records_requested") is True and isinstance(records, Mapping):
        digest = records.get("response_sha256")
        summary["source_records"] = {
            **{name: BoundedCount(records.get(name), maximum) for name, maximum in (
                ("raw_rows", 500), ("accepted_rows", 500), ("excluded_rows", 500),
                ("source_updated_at_unknown_rows", 500), ("source_null_fields", 4000),
            )},
            "response_sha256": digest if isinstance(digest, str) and re.fullmatch(r"[0-9a-f]{64}", digest) else None,
            "currency": "CNY" if records.get("currency") == "CNY" else None,
            "issuer_revision_verified": False, "original_disclosure_verified": False,
            "business_key": "code_report_date", "hash_basis": "normalized_same_source_row",
        }
    probe = source.get("key_filter_probe")
    if isinstance(probe, Mapping):
        queries = probe.get("queries")
        verified = source.get("status") != "failed" and probe.get("filter_verified") is True
        evidence = []
        for query in queries[:2] if isinstance(queries, list) else []:
            if not isinstance(query, Mapping):
                continue
            digest = query.get("response_sha256")
            evidence.append({
                "query": query.get("query") if query.get("query") in ("batch", "exclude_last_key") else None,
                "status": query.get("status") if query.get("status") in ("decoded", "failed") else None,
                "selected_codes": [code for code in SafeStringList(query.get("selected_codes"), limit=8) if _structured_code(code) is not None],
                "request_style": "APP_F10_MAINFINADATA" if query.get("request_style") == "APP_F10_MAINFINADATA" else None,
                **{name: BoundedCount(query.get(name), maximum) for name, maximum in (
                    ("http_status", 599), ("response_bytes", 1024 * 1024),
                    ("raw_rows", 500), ("reported_total", 128000), ("reported_pages", 256),
                )},
                "response_sha256": digest if isinstance(digest, str) and re.fullmatch(r"[0-9a-f]{64}", digest) is not None else None,
                "provider_code": query.get("provider_code") if type(query.get("provider_code")) is int else None,
                "provider_success": query.get("provider_success") if type(query.get("provider_success")) is bool else None,
            })
        summary["key_filter_probe"] = {
            "support_status": "sample_verified" if verified else "not_verified", "filter_verified": verified,
            "codes": [code for code in SafeStringList(probe.get("codes"), limit=8) if _structured_code(code) is not None],
            "report_date": BoundedText(probe.get("report_date"), 10),
            "request_style": "APP_F10_MAINFINADATA" if probe.get("request_style") == "APP_F10_MAINFINADATA" else None,
            "date_filter_independently_verified": False, "queries": evidence,
        }


_IDENTITY_FIELDS: Mapping[str, tuple[str, ...]] = {
    "repurchase": (
        "DIM_SCODE", "UPDATEDATE", "REPURNUM", "REPURAMOUNT", "REPURNUMLOWER", "REPURNUMCAP", "ZSZXX", "ZSZSX",
        "REPUROBJECTIVE", "REPURPROGRESS", "REPURCODE", "DIM_TRADEDATE",
    ),
    "holder_trade": (
        "SECURITY_CODE", "NOTICE_DATE", "CHANGE_NUM", "CHANGE_NUM_SYMBOL", "AFTER_CHANGE_RATE", "CHANGE_FREE_RATIO",
        "HOLD_RATIO", "HOLDER_NAME", "DIRECTION", "START_DATE", "END_DATE",
    ),
    "annual_income": (
        "SECURITY_CODE", "NOTICE_DATE", "OPERATE_INCOME", "TOTAL_OPERATE_INCOME", "REPORT_DATE", "REPORT_TYPE_CODE", "DATA_STATE",
    ),
    "contract": (
        "SECURITYCODE", "DIM_RDATE", "AMOUNTS", "SNDYYSR", "ZSNDYYSRBL", "OPERATEREVE", "SIGNATORY",
        "SIGNATORYRELNAME", "SIGNDATE", "SIGNEFFECT", "ISABOLISHED", "YEAR", "CONTRACTNAME", "COUNTERPARTY", "UPDATEDATE",
    ),
}


def _identity_samples(value: object, dataset: object) -> list[dict[str, object]]:
    fields = _IDENTITY_FIELDS.get(dataset, ()) if isinstance(dataset, str) else ()
    samples: list[dict[str, object]] = []
    for row in (value[:5] if isinstance(value, list) else []):
        if not isinstance(row, dict):
            continue
        projected: dict[str, object] = {}
        for field in fields:
            if field not in row:
                continue
            observed = row[field]
            if isinstance(observed, str):
                projected[field] = observed[:160]
            elif observed is None or FiniteNumber(observed) is not None:
                projected[field] = observed
        samples.append(projected)
    return samples


def _field_statistics(value: object) -> list[dict[str, object]]:
    fields: list[dict[str, object]] = []
    for field in (value[:32] if isinstance(value, list) else []):
        if not isinstance(field, dict):
            continue
        projected: dict[str, object] = {"field": BoundedText(field.get("field"), 80)}
        for name in ("present_rows", "non_null_rows", "finite_numeric_rows"):
            projected[name] = SafeNonnegativeInt(field.get(name))
        fields.append(projected)
    return fields


def ProjectStructuredFields(source: Mapping[str, object], payload: dict[str, object]) -> None:
    sources = source.get("sources")
    samples: list[dict[str, object]] = []
    for sample in (sources[:4] if isinstance(sources, list) else []):
        if not isinstance(sample, dict):
            continue
        projected: dict[str, object] = {
            name: BoundedText(sample.get(name))
            for name in ("source", "dataset", "report", "status", "failure", "reason", "response_sha256")
        }
        for name in ("requests", "sample_limit", "rows", "reported_count", "reported_pages", "outside_requested_window", "response_bytes"):
            projected[name] = SafeNonnegativeInt(sample.get(name))
        projected["seconds"] = FiniteNumber(sample.get("seconds"))
        projected["unresolved_semantics"] = SafeStringList(sample.get("unresolved_semantics"), limit=16)
        projected["missing_required_fields"] = SafeStringList(sample.get("missing_required_fields"), limit=32)
        returned = sample.get("returned_fields")
        projected["returned_fields"] = [
            field for field in (returned[:256] if isinstance(returned, list) else [])
            if isinstance(field, str) and re.fullmatch(r"[A-Z][A-Z0-9_]{0,79}", field) is not None
        ]
        projected["fields"] = _field_statistics(sample.get("fields"))
        projected["identity_samples"] = _identity_samples(sample.get("identity_samples"), sample.get("dataset"))
        typed = sample.get("typed_fields")
        if isinstance(typed, dict):
            typed_status = typed.get("status")
            failure = typed.get("failure")
            observations = SafeNonnegativeInt(typed.get("observations"))
            reasons = ProjectMapping(typed.get("reasons"))
            projected["typed_fields"] = {
                "status": typed_status if typed_status in ("decoded", "rejected") else None,
                "failure": failure if failure in ("TypeError", "ValueError") else None,
                "observations": observations if observations is not None and observations <= 500 else None,
                "reasons": {
                    reason: count for reason in (
                        "event_identity_unverified", "point_in_time_unverified", "source_after_cutoff",
                    ) if (count := SafeNonnegativeInt(reasons.get(reason))) is not None and count <= 500
                },
                "production_adopted": False,
                "field_correctness_verified": False,
            }
        samples.append(projected)
    observation = source.get("observation_status", source.get("status"))
    payload["summary"] = {
        "runtime_configuration_sha256": ConfigurationHash(source),
        "read_only": source.get("read_only") is True,
        "production_adopted": False,
        "field_correctness_verified": False,
        "full_window_coverage_verified": False,
        "observation_status": observation if observation in ("passed", "degraded") else None,
        "observed_at": BoundedText(source.get("observed_at"), 64),
        "window_start": BoundedText(source.get("window_start"), 10),
        "window_end": BoundedText(source.get("window_end"), 10),
        "request_count_basis": BoundedText(source.get("request_count_basis")),
        "schema_discovery_only": source.get("schema_discovery_only") is True,
        "elapsed_seconds": FiniteNumber(source.get("elapsed_seconds")),
        "sources": samples,
    }


def ProjectSourceComparison(
    _result: DiagnosticResult,
    source: Mapping[str, object],
    payload: dict[str, object],
) -> None:
    official = source.get("official_financial_probe")
    if isinstance(official, Mapping):
        payload["official_financial_probe"] = ProjectCompanyOfficialFinancialAudit(official)
        return
    revision = source.get("financial_revision_probe")
    if isinstance(revision, Mapping):
        ProjectFinancialRevision(source, revision, payload)
        return
    payload["market_pagination"] = ProjectMapping(source.get("market_pagination"))
    payload["structured_samples"] = source.get("structured_samples", [])
    sources = source.get("sources")
    source_values = sources if isinstance(sources, list) else []
    projected_sources: list[dict[str, object]] = []
    for item in source_values[:4]:
        if not isinstance(item, dict):
            continue
        samples = item.get("samples")
        sample_values = samples if isinstance(samples, list) else []
        missing_field_counts: dict[str, int] = {}
        component_error_counts: dict[str, int] = {}
        for sample in sample_values[:50]:
            if not isinstance(sample, dict):
                continue
            for field in SafeStringList(sample.get("missing_fields"), limit=12):
                missing_field_counts[field] = missing_field_counts.get(field, 0) + 1
            for error in SafeStringList(sample.get("component_errors"), limit=12):
                component_error_counts[error] = component_error_counts.get(error, 0) + 1
        projected_sources.append(
            {
                "source": SafeText(item.get("source")),
                "tested": item.get("tested") is True,
                "excluded_by_budget": item.get("excluded_by_budget") is True,
                "physical_http_requests": SafeNonnegativeInt(item.get("physical_http_requests")),
                "sample_count": SafeNonnegativeInt(item.get("sample_count")),
                "field_coverage": ProjectMapping(item.get("field_coverage")),
                "interface_status": SafeText(item.get("interface_status")),
                "production_role": SafeText(item.get("production_role")),
                "regulatory_history_complete": item.get("regulatory_history_complete") is True,
                "exchange_cross_check_status": SafeText(item.get("exchange_cross_check_status")),
                "missing_field_counts": missing_field_counts,
                "component_error_counts": component_error_counts,
            }
        )
    payload["summary"] = {
        "runtime_configuration_sha256": ConfigurationHash(source),
        "required_fields": SafeStringList(source.get("required_fields"), limit=12),
        "sources": projected_sources,
        "selected_route": ProjectMapping(source.get("selected_route")),
        "budget": ProjectMapping(source.get("budget")),
    }


def NormalizeStructuredWindow(result: DiagnosticResult, source: Mapping[str, object]) -> DiagnosticResult:
    valid = source.get("status") in ("passed", "failed", "timed_out", "skipped") and (
        source.get("read_only") is True and source.get("source") == "eastmoney"
        and source.get("component") in ("financial", "pledge", "unlock")
        and all(source.get(key) is False for key in (
            "production_adopted", "issuer_revision_verified", "population_coverage_verified",
        ))
        and source.get("pagination_verified") is (source.get("status") == "passed")
    )
    window_counts = tuple(source.get(key) for key in ("fetch_invocations", "received_pages", "raw_rows", "decoded_rows", "duplicate_keys"))
    maximum_rows = STRUCTURED_WINDOW_PAGE_LIMIT * STRUCTURED_WINDOW_PAGE_SIZE
    valid = valid and all(type(value) is int and 0 <= value <= maximum_rows for value in window_counts)
    if valid:
        calls, pages, raw, decoded, duplicates = (value for value in window_counts if isinstance(value, int))
        valid = (
            0 <= pages <= calls <= STRUCTURED_WINDOW_PAGE_LIMIT and decoded <= raw
            and source.get("page_limit") == STRUCTURED_WINDOW_PAGE_LIMIT
            and source.get("page_size") == STRUCTURED_WINDOW_PAGE_SIZE
        )
        if source.get("status") == "passed":
            valid = (
                valid and pages >= 1 and source.get("reported_pages") == pages
                and source.get("reported_total") == raw and duplicates == 0
            )
    return replace(result, error_code="invalid_company_structured_window" if not valid else None)


def ProjectCompanyStructuredWindow(source: Mapping[str, object]) -> dict[str, object]:
    """Allow only bounded diagnostic metadata to leave the common tool adapter."""
    projected: dict[str, object] = {key: source.get(key) is True for key in (
        "read_only", "pagination_verified",
    )}
    projected.update({key: False for key in (
        "production_adopted", "issuer_revision_verified", "population_coverage_verified",
    )})
    projected.update({key: SafeText(source.get(key)) for key in (
        "probe", "status", "source", "component", "observed_at", "window_start", "window_end", "failure", "runtime_configuration_sha256",
    )})
    projected.update({key: SafeNonnegativeInt(source.get(key)) for key in (
        "page_limit", "page_size", "fetch_invocations", "received_pages", "raw_rows", "decoded_rows", "duplicate_keys",
        "source_null_fields", "source_updated_at_unknown_rows", "reported_pages", "reported_total", "distinct_codes",
        "physical_http_attempts", "response_bytes",
    )})
    elapsed = source.get("elapsed_seconds")
    projected["elapsed_seconds"] = elapsed if isinstance(elapsed, (float, int)) and math.isfinite(elapsed) and elapsed >= 0 else None
    fields = source.get("fields")
    projected["fields"] = [{"field": SafeText(item.get("field")), "source_null_rows": SafeNonnegativeInt(item.get("source_null_rows"))}
                           for item in (fields[:8] if isinstance(fields, list) else []) if isinstance(item, Mapping)]
    hashes = source.get("response_hashes")
    projected["response_hashes"] = [digest for digest in (hashes[:STRUCTURED_WINDOW_PAGE_LIMIT] if isinstance(hashes, list) else [])
                                    if isinstance(digest, str) and re.fullmatch(r"[0-9a-f]{64}", digest) is not None]
    return projected
