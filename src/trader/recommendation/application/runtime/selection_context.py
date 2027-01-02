"""Bound independent GPT inputs by security and decision time without changing local eligibility."""

from __future__ import annotations

import logging
from collections import Counter, defaultdict
from collections.abc import Mapping
from dataclasses import replace
from datetime import datetime
from types import MappingProxyType

from trader.recommendation.application.ports.selection_financials import SelectionFinancialsPort
from trader.recommendation.application.ports.selection_risk import ReviewRiskPort, SelectionRiskPort
from trader.recommendation.application.runtime.schedule import ShanghaiNow
from trader.recommendation.domain.selection.company_risk import IsCompanySource, IssuerContext, ReviewHint

_LOG = logging.getLogger(__name__)


def ReadSelectionContext(
    financials: SelectionFinancialsPort | None, risk: SelectionRiskPort | None,
    codes: tuple[str, ...], as_of: datetime,
) -> Mapping[str, IssuerContext]:
    unique = tuple(dict.fromkeys(codes))
    try:
        reports = financials.financials(unique, as_of) if financials and unique else ()
    except (OSError, ValueError) as exc:
        _LOG.warning("Selection financials unavailable: %s", type(exc).__name__)
        reports = ()
    try:
        risks = risk.summaries(unique, as_of) if risk and unique else ()
    except (OSError, ValueError) as exc:
        _LOG.warning("Selection company risk unavailable: %s", type(exc).__name__)
        risks = ()
    report_counts = Counter(row.code for row in reports)
    risk_counts = Counter(item.code for item in risks)
    sources = Counter(item.source for item in risks)
    financial_by_code = {
        row.code: replace(row, available_at=ShanghaiNow(row.available_at)) for row in reports
        if report_counts[row.code] == 1 and row.available_at.utcoffset() is not None
        and row.report_date <= row.available_at.astimezone(as_of.tzinfo).date() and row.available_at <= as_of
    }
    risk_by_code = {
        item.code: (
            item if item.code in financial_by_code or "financial" in item.gaps
            else replace(item, gaps=("financial", *item.gaps))
        ) for item in risks
        if risk_counts[item.code] == 1 and sources[item.source] == 1 and IsCompanySource(item.source)
        and item.published_at.utcoffset() is not None and item.published_at <= as_of
    }
    return MappingProxyType({
        code: IssuerContext(financial_by_code.get(code), risk_by_code.get(code)) for code in unique
    })


def ReadReviewHints(
    risk: ReviewRiskPort | None, codes: tuple[str, ...], as_of: datetime,
) -> Mapping[str, tuple[ReviewHint, ...]]:
    try:
        rows = risk.hints(codes, as_of) if risk and codes else ()
    except (OSError, ValueError) as exc:
        _LOG.warning("Review hints unavailable: %s", type(exc).__name__)
        rows = ()
    counts = Counter(item.source for item in rows)
    by_code: dict[str, list[ReviewHint]] = defaultdict(list)
    for item in sorted(rows, key=lambda row: (
        row.day.toordinal() if row.category == "unlock" else -row.day.toordinal(), row.source,
    )):
        if (
            item.code not in codes or not IsCompanySource(item.source) or counts[item.source] != 1
            or item.observed_at.utcoffset() is None or item.observed_at > as_of
            or item.category not in {"financial", "pledge", "unlock", "forecast", "notice"}
            or item.category != "unlock" and item.day > as_of.date()
            or not 1 <= len(item.summary) <= 160 or not item.summary.isprintable()
            or any(row.category == item.category for row in by_code[item.code])
        ):
            continue
        by_code[item.code].append(item)
    return MappingProxyType({code: tuple(items) for code, items in by_code.items()})


__all__ = ["ReadReviewHints", "ReadSelectionContext"]
