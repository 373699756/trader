"""Immutable inputs owned by the download/company diagnostic adapter."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from typing import Literal

from scripts.core.paths import PROJECT_ROOT


@dataclass(frozen=True)
class CompanyOptions:
    action_identity: str
    command_timeout_seconds: float = 180.0
    runtime_config: Path = PROJECT_ROOT / 'config/runtime.json'
    company_evidence_database: Path | None = None
    company_collection_database: Path | None = None
    company_replay_directory: Path | None = None
    company_query_audit: bool = False
    company_database_audit: bool = False
    company_failure_audit: bool = False
    company_consumer_audit: bool = False
    company_consumer_http: bool = False
    company_source_qualification_audit: bool = False
    company_stock_fields: Path | None = None
    company_field_proof_audit: bool = False
    company_field_proof_recovery: bool = False
    company_field_proof_recovery_manifest: Path | None = None
    company_risk_baseline: Path | None = None
    company_pagination_audit: bool = False
    company_pipeline_audit: bool = False
    company_pacing_audit: bool = False
    company_material_keys: tuple[str, ...] = ()
    company_field_replay_keys: tuple[str, ...] = ()
    company_replay_observed_at: datetime | None = None
    company_recovered_text: Path | None = None
    company_audit_budget_seconds: float = 150.0
    company_ocr_audit: bool = False
    company_document_audit: bool = False
    company_directory_audit: bool = False
    codes: tuple[str, ...] = ()
    source_timeout_seconds: float = 4.5
    market_source_loop_seconds: float = 120.0
    market_task_seconds: float = 600.0
    field_sources_only: bool = False
    field_source_rows: int = 5
    field_source_schema: bool = False
    field_source_identities: bool = False
    structured_page: Literal["financial", "pledge", "unlock"] | None = None
    structured_window: Literal["financial", "pledge", "unlock"] | None = None
    financial_alternatives: bool = False
    structured_start: date | None = None
    structured_end: date | None = None
    structured_report_date: date | None = None
    financial_source_records: bool = False
    annual_income_period: date | None = None
    financial_revision_period: date | None = None
    official_financial_baseline: Path | None = None
    official_financial_directory: Path | None = None
    st_name_history: bool = False
    st_rounds: int = 3
    st_workers: int = 2
