"""Select a single comparable supplier revision per issuer for a manual Company review."""

from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from trader.download.application.sync_data import DownloadExport
from trader.download.domain.company_facts import CompanyFacts
from trader.download.domain.company_source_records import CompanyFinancialField, CompanyFinancialSourceObservation
from trader.download.domain.company_supplement import SUPPLEMENT_FIELDS, MissingCompanyFinancialFields

_ZONE = ZoneInfo("Asia/Shanghai")


@dataclass(frozen=True, slots=True)
class CompanySupplementResult:
    scanned_stocks: int
    gaps: tuple[tuple[str, int], ...]
    python_resolved: int
    requests: int
    cost_nusd: int
    published: int
    pending: int
    reasons: tuple[tuple[str, int], ...]
    export: DownloadExport | None = None
    export_failed: bool = False


@dataclass(frozen=True, slots=True)
class CompanySupplementTask:
    issuer: CompanyFacts
    observation: CompanyFinancialSourceObservation
    fields: tuple[CompanyFinancialField, ...]


@dataclass(frozen=True, slots=True)
class CompanySupplementPlan:
    tasks: tuple[CompanySupplementTask, ...]
    gaps: tuple[tuple[str, int], ...]
    reasons: tuple[tuple[str, int], ...]


def PlanCompanySupplement(
    population: tuple[CompanyFacts, ...], observations: tuple[CompanyFinancialSourceObservation, ...],
    synced_through: datetime, observed_at: datetime,
) -> CompanySupplementPlan:
    if synced_through.utcoffset() is None or observed_at.utcoffset() is None or synced_through > observed_at:
        raise ValueError("company_supplement_cutoff_invalid")
    today = observed_at.astimezone(_ZONE).date()
    by_code: dict[str, list[CompanyFinancialSourceObservation]] = defaultdict(list)
    for item in observations:
        if item.observed_at <= observed_at:
            by_code[item.financial.code].append(item)
    tasks: list[CompanySupplementTask] = []
    counts: Counter[str] = Counter()
    skipped: Counter[str] = Counter()
    for issuer in population:
        latest = issuer.latest_financial
        rows = by_code[issuer.code]
        period = max((item.financial.report_date for item in rows), default=None)
        versions = [item for item in rows if item.financial.report_date == period]
        missing = MissingCompanyFinancialFields(
            None if latest and period and latest.report_date < period else latest,
        )
        if not missing:
            continue
        counts.update(missing)
        if synced_through.astimezone(_ZONE).date() < today:
            skipped["daily_sync_required"] += len(missing)
        elif not versions:
            skipped["source_missing"] += len(missing)
        elif len(versions) != 1:
            skipped["source_revision_conflict"] += len(missing)
        elif versions[0].observed_at > synced_through:
            skipped["source_after_cutoff"] += len(missing)
        elif latest and latest.report_date > versions[0].financial.report_date:
            skipped["source_period_older"] += len(missing)
        elif any(item.scope == "financial" and item.reason_code == "revision_pending" for item in issuer.review_reasons):
            skipped["revision_pending"] += len(missing)
        else:
            row = versions[0]
            notice = row.source_notice_at.astimezone(_ZONE).date()
            if notice < today - timedelta(days=365):
                skipped["source_outside_window"] += len(missing)
            elif row.source_updated_at is None or row.source_updated_at.astimezone(_ZONE).date() != notice:
                skipped["source_update_unverified"] += len(missing)
            else:
                tasks.append(CompanySupplementTask(issuer, row, missing))
    tasks.sort(key=lambda task: (min(SUPPLEMENT_FIELDS.index(field) for field in task.fields), task.issuer.code))
    return CompanySupplementPlan(
        tuple(tasks), tuple((field, counts[field]) for field in SUPPLEMENT_FIELDS), tuple(sorted(skipped.items())),
    )


__all__ = ["CompanySupplementPlan", "CompanySupplementResult", "CompanySupplementTask", "PlanCompanySupplement"]
