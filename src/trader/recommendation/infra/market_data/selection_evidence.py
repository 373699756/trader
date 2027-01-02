"""Explicit, bounded field projection shared by the three GPT request adapters."""

from trader.recommendation.domain.selection.company_risk import IssuerContext, SelectionRisk

COMPANY_FIELDS = (
    "published", "gaps", "announcements_through", "pledge_on", "pledge_pct",
    "unlock_through", "unlock_pct", "next_unlock", "events",
)
EVENT_FIELDS = ("type", "level", "disclosed", "planned_reduction_pct")


def CompanyRiskValues(row: SelectionRisk) -> tuple[object, ...]:
    return (
        row.published_at.isoformat(), row.gaps, row.announcement_end.isoformat() if row.announcement_end else None,
        row.pledge_day.isoformat() if row.pledge_day else None, row.pledge_pct,
        row.unlock_end.isoformat() if row.unlock_end else None, row.unlock_pct,
        row.next_unlock.isoformat() if row.next_unlock else None,
        tuple((item.kind, item.level, item.disclosed.isoformat(), item.reduction_pct) for item in row.events),
    )


def CompanyInput(context: IssuerContext) -> dict[str, object]:
    body: dict[str, object] = {}
    if context.risk:
        body = dict(zip(COMPANY_FIELDS, CompanyRiskValues(context.risk), strict=True))
        body["source"] = context.risk.source
        if context.risk.events:
            body["event_fields"] = EVENT_FIELDS
    report = context.financials
    if report:
        body["report"] = {
            "period": report.report_date.isoformat(), "available_at": report.available_at.isoformat(),
            "source": report.source, "supplemented": report.supplemented, "eps": report.basic_eps,
            "book_value_per_share": report.book_value_per_share, "roe_pct": report.roe_pct,
            "revenue_growth_pct": report.revenue_growth_pct, "net_profit_growth_pct": report.net_profit_growth_pct,
            "core_profit_growth_pct": report.core_profit_growth_pct,
            "parent_net_profit": report.parent_net_profit, "core_net_profit": report.core_net_profit,
        }
    return body


__all__ = ["COMPANY_FIELDS", "EVENT_FIELDS", "CompanyInput", "CompanyRiskValues"]
