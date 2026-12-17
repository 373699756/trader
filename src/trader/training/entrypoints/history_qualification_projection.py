"""Expose only aggregated coverage counts, evidence identities and known limitations."""

from trader.training.domain.evaluation.history_qualification import HistoryCoverage, HistoryQualification


def ProjectHistoryQualification(report: HistoryQualification, *, labels_observed: bool = True) -> dict[str, object]:
    observed_days = sum(day.reference_hash is not None for day in report.days)
    return {
        "status": "historical_data_insufficient",
        "scope": "published_daily_close_proxy",
        "anchor": "15:00 Asia/Shanghai",
        "requested_days": len(report.days),
        "same_day_reference_days": observed_days,
        "missing_reference_days": len(report.days) - observed_days,
        "failure_reasons": [reason for reason in report.failure_reasons if labels_observed or reason not in {
            "tomorrow_labels_incomplete", "d25_labels_incomplete",
        }],
        "point_in_time_parity": False,
        "terminal_holdout_opened": False,
        "production_authority": False,
        "totals": _coverage(report.totals, observed_days > 0, labels_observed),
        "daily": [
            {
                "trade_date": day.trade_date.isoformat(),
                "reference_hash": day.reference_hash,
                "industry_publication_hash": day.industry_hash,
                "industry_issue": day.industry_issue,
                "company_publication_hash": day.company_hash,
                "company_issue": day.company_issue,
                **_coverage(day.coverage, day.reference_hash is not None, labels_observed),
            }
            for day in report.days
        ],
    }


def _rate(numerator: int, denominator: int) -> float | None:
    return numerator / denominator if denominator else None


def _coverage(row: HistoryCoverage, reference_observed: bool, labels_observed: bool) -> dict[str, object]:
    return {
        "archive_listed": row.listed,
        "not_yet_listed": row.not_yet_listed,
        "delisted": row.delisted,
        "cells_outside_listing": row.outside_listing,
        "same_day_reference": {
            "official_listed": row.official,
            "matched_codes": row.matched,
            "official_only": row.official - row.matched,
            "archive_only": row.history_only,
            "identity_conflicts": row.identity_conflicts,
            "identity_coverage": _rate(row.matched - row.identity_conflicts, row.official),
        } if reference_observed else None,
        "st_unverified": row.st_unknown,
        "st_excluded": row.st_excluded,
        "price_pairs": row.complete,
        "supplier_suspended": row.suspended,
        "inferred_suspended": row.inferred_suspended,
        "raw_missing": row.raw_missing,
        "qfq_missing": row.qfq_missing,
        "unknown_missing": row.unknown_missing,
        "missing_rows": row.no_row,
        "reconstructed_qfq_excluded": row.reconstructed,
        "observed_pair_coverage": _rate(row.complete - row.reconstructed, row.listed),
        "raw_preclose_missing": row.preclose_missing,
        "tencent_previous_close_used": row.tencent_previous_close,
        "preclose_unavailable": row.preclose_missing - row.tencent_previous_close,
        "one_price_limit": row.one_price_limit,
        "verified_price_limit": row.limit_available,
        "pre_heat_eligible": row.eligible,
        "industry_visible": row.industry_visible,
        "industry_coverage": _rate(row.industry_visible, row.listed),
        "financial_visible": row.financial_visible,
        "financial_coverage": _rate(row.financial_visible, row.listed),
        "announcement_window_visible": row.announcements_visible,
        "announcement_coverage": _rate(row.announcements_visible, row.listed),
        "company_after_cutoff": row.company_after_cutoff,
        "eligible_label_evidence": {
            "tomorrow_priced": row.tomorrow_priced,
            "tomorrow_raw_comparable": row.tomorrow_raw_comparable,
            "tomorrow_confirmed_suspended": row.tomorrow_suspended,
            "tomorrow_immature": row.tomorrow_immature,
            "tomorrow_mature_missing": (
                row.eligible - row.tomorrow_priced - row.tomorrow_suspended - row.tomorrow_immature
            ),
            "d25_priced": row.d25_priced,
            "d25_immature": row.d25_immature,
            "d25_mature_missing": row.eligible - row.d25_priced - row.d25_immature,
        } if labels_observed else None,
    }
