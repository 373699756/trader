"""Company source and publication diagnostic projections."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence

from scripts.core.contracts import DiagnosticResult
from scripts.core.projection_values import ProjectSummary
from scripts.download.company.financial_reporting import (
    NormalizeFinancialAlternatives,
    NormalizeFinancialRevision,
    ProjectAnnualIncome,
    ProjectCompanyFinancialAlternatives,
)
from scripts.download.company.material_reporting import (
    NormalizeFieldMaterial,
    NormalizeFieldReplay,
    ProjectFieldMaterial,
    ProjectFieldReplay,
)
from scripts.download.company.projections import NormalizePublicationEvidence, ProjectCompanyResume
from scripts.download.company.source_reporting import (
    NormalizeSourceProbe,
    NormalizeStructuredPage,
    NormalizeStructuredWindow,
    ProjectCompanyStructuredWindow,
    ProjectSourceComparison,
    ProjectStructuredFields,
    ProjectStructuredPage,
)
from scripts.download.company.st_reporting import NormalizeStProbe, ProjectStProbe


def NormalizeResult(result: DiagnosticResult, *, local: bool = False) -> DiagnosticResult:
    source = result.payload
    if source is None or result.error_code is not None:
        return result
    if source.get("probe") == "financial_alternatives":
        return NormalizeFinancialAlternatives(result, source)
    if source.get("probe") == "structured_window":
        return NormalizeStructuredWindow(result, source)
    if source.get("probe") == "structured_page":
        return NormalizeStructuredPage(result, source)
    if source.get("probe") == "st_name_history":
        return NormalizeStProbe(result, source)
    if "financial_revision_probe" in source:
        return NormalizeFinancialRevision(result, source)
    report_name = result.name
    summary = source.get("summary")
    if report_name == "company_resume" and isinstance(summary, Mapping):
        return NormalizePublicationEvidence(result, source, summary)
    if report_name == "company_field_replay":
        return NormalizeFieldReplay(result, source)
    if report_name in ("company_annual_income_source", "company_structured_field_sampling"):
        return NormalizeSourceProbe(result, source)
    if report_name == "company_field_material":
        return NormalizeFieldMaterial(result, source)
    return result


def CompleteReport(report: dict[str, object], results: Sequence[DiagnosticResult]) -> None:
    return None


_DETAILS: Mapping[str, Callable[[DiagnosticResult, Mapping[str, object], dict[str, object]], None]] = {
    "company_resume": ProjectCompanyResume,
    "research_source_compare": ProjectSourceComparison,
}


def ProjectDetails(result: DiagnosticResult, source: Mapping[str, object], payload: dict[str, object]) -> None:
    if source.get("probe") == "financial_alternatives":
        payload["summary"] = ProjectCompanyFinancialAlternatives(source)
        return
    if source.get("probe") == "structured_window":
        payload["summary"] = ProjectCompanyStructuredWindow(source)
        return
    if source.get("probe") == "structured_page":
        ProjectStructuredPage(source, payload)
        return
    if source.get("probe") == "st_name_history":
        ProjectStProbe(source, payload)
        return
    if result.name == "company_field_replay":
        ProjectFieldReplay(source, payload)
        return
    if result.name == "company_field_material":
        ProjectFieldMaterial(source, payload)
        return
    if result.name == "company_annual_income_source":
        ProjectAnnualIncome(source, payload)
        return
    if result.name == "company_structured_field_sampling":
        ProjectStructuredFields(source, payload)
        return
    _DETAILS.get(result.name, ProjectSummary)(result, source, payload)
