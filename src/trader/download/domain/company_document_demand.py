"""Ordinary refresh may postpone only standalone research disclosures."""

import re

from trader.download.domain.company_event_extraction import CompanyDocumentRiskRelevant


_RESEARCH_NOTICE = re.compile(
    r"(?:关于)?(?:以集中竞价交易方式)?(?:"
    r"(?:首次)?回购(?:公司)?股份(?:方案|进展|的进展)?的公告"
    r"|回购(?:公司)?股份的回购报告书"
    r"|(?:控股股东|实际控制人|股东)增持(?:公司)?股份(?:计划|进展)?的公告"
    r"|(?:签订|签署)(?:日常经营)?重大合同的公告"
    r")"
)


def IsCompanyResearchNotice(title: str) -> bool:
    """Leave mixed events, revisions, cancellations and unfamiliar titles in the normal queue."""
    compact = "".join(title.split())
    return _RESEARCH_NOTICE.fullmatch(compact) is not None and not CompanyDocumentRiskRelevant(compact)


__all__ = ["IsCompanyResearchNotice"]
