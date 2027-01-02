"""Project the pinned Company publication into a distinct, read-only research input."""

from dataclasses import dataclass
from datetime import datetime
from typing import Protocol

from trader.download.domain.company_source_records import CompanyResearchFinancial
from trader.recommendation.domain.market.research import FinancialReportIsFresh, ProjectCompanyFinancialReport
from trader.recommendation.domain.selection.financials import SelectionFinancials


class _ResearchReader(Protocol):
    def read_research_financials(
        self, codes: tuple[str, ...], *, as_of: datetime,
    ) -> tuple[CompanyResearchFinancial, ...]: ...


@dataclass(frozen=True, slots=True)
class PublishedSelectionFinancials:
    reader: _ResearchReader
    maximum_age_days: int

    def financials(self, codes: tuple[str, ...], as_of: datetime) -> tuple[SelectionFinancials, ...]:
        result: list[SelectionFinancials] = []
        for item in self.reader.read_research_financials(codes, as_of=as_of):
            report = ProjectCompanyFinancialReport(item.financial, as_of)
            if report is None or item.available_at > as_of or not FinancialReportIsFresh(
                report, as_of, maximum_age_days=self.maximum_age_days,
            ):
                continue
            result.append(SelectionFinancials(
                code=item.financial.code, report_date=report.report_date, available_at=item.available_at,
                source="supplemented" if item.supplemented else "supplier", supplemented=item.supplemented,
                basic_eps=report.basic_eps, book_value_per_share=report.book_value_per_share,
                revenue_growth_pct=report.revenue_growth_pct, net_profit_growth_pct=report.net_profit_growth_pct,
                core_profit_growth_pct=report.core_profit_growth_pct, roe_pct=report.roe_pct,
                parent_net_profit=report.parent_net_profit, core_net_profit=report.core_net_profit,
            ))
        return tuple(result)


__all__ = ["PublishedSelectionFinancials"]
