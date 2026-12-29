"""Synthetic point-in-time source with no dated industry observations."""

from trader.training.domain.evaluation.historical_industry_facts import (
    BuildHistoricalIndustryDatasetReport,
    BuildHistoricalIndustrySourceAudit,
    HistoricalIndustryDatasetReport,
    HistoricalIndustrySourceContract,
    MergeHistoricalIndustryFacts,
)


def EmptyIndustryReport() -> HistoricalIndustryDatasetReport:
    source = BuildHistoricalIndustrySourceAudit(
        HistoricalIndustrySourceContract(
            "baostock_archived_industry", "00.9.30", True, True, True, True, True, False, True,
        ),
        (),
        (),
    )
    return BuildHistoricalIndustryDatasetReport("a" * 64, (source,), MergeHistoricalIndustryFacts(()))
