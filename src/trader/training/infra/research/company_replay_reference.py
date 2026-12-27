"""Reconcile both archived quote cuts with the reference available at discovery."""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from datetime import date, datetime
from pathlib import Path

from trader.download.domain.prepared_reference import PreparedReference
from trader.download.domain.security_master import ListedSecurity
from trader.download.infra.current_industry_publication import CurrentIndustryCache
from trader.download.infra.reference_index import SQLiteReferenceIndex
from trader.infra.market_data.observations import SourceObservation
from trader.infra.sqlite_policy import SQLiteIoPolicy
from trader.recommendation.application.ports.scoring import ScoredNativeInput
from trader.recommendation.domain.market.eligibility import HasStOrDelistingName, QuoteStReasons
from trader.recommendation.domain.market.industry import QuoteWithIndustry
from trader.recommendation.domain.market.models import ModelIndustryReference
from trader.recommendation.domain.publication.historical_freeze import HistoricalFreezeRecord
from trader.recommendation.infra.scoring.company_replay_runtime import ReplayClose
from trader.training.application.terminal_holdout_execution import ResearchCancelledError


def SelectReplaySecurities(reference: PreparedReference) -> tuple[ListedSecurity, ...]:
    """Use the same signal-day issuers for candidate preload and blind verification."""
    day = reference.checked_at.date()
    return tuple(
        item for item in reference.eligible_universe
        if item.listed_on <= day and (item.delisted_on is None or day < item.delisted_on)
        and not HasStOrDelistingName(item.name)
    )


def VerifyReplayReference(
    root: Path,
    native: ScoredNativeInput,
    discovery_at: datetime,
    reference_identity: str,
    *,
    sqlite_policy: SQLiteIoPolicy,
    cancel_requested: Callable[[], bool],
    fallback_record: HistoricalFreezeRecord | None = None,
) -> tuple[date, ...]:
    """Read the pinned same-day publication, never the current database head."""
    def check() -> None:
        if cancel_requested():
            raise ResearchCancelledError("research_cancelled")

    check()
    day = native.trade_date
    reference_cut = min(discovery_at, ReplayClose(native, discovery_at, fallback_record))
    reference_path = root / "reference.sqlite3"
    industry_path = root / "industry.sqlite3"
    if root.resolve() != root.absolute() or any(
        path.is_symlink() or not path.is_file() for path in (reference_path, industry_path)
    ):
        raise ValueError("company_replay_reference_copy_invalid")
    try:
        observation = SQLiteReferenceIndex(reference_path, sqlite_policy=sqlite_policy).read_as_of(reference_cut)
        if observation is None or observation.completed_at.date() != day or observation.completed_at > reference_cut:
            raise ValueError("company_replay_reference_unavailable")
        reference = observation.reference
        if (
            reference.identity != reference_identity or not reference.industry_version
            or not reference.checked_at <= observation.completed_at or day not in reference.open_dates
        ):
            raise ValueError("company_replay_reference_identity_mismatch")
        check()
        # PublishedReferences binds the model industry at reference collection,
        # even if a second industry publication precedes the discovery quote.
        rows = CurrentIndustryCache(industry_path, sqlite_policy=sqlite_policy).read_reference_rows(reference.checked_at)
    except InterruptedError:
        raise
    except (OSError, sqlite3.Error, RuntimeError) as exc:
        raise ValueError("company_replay_reference_read_failed") from exc
    check()
    industries = {row.subject_key: row for row in rows}
    if not industries or len(industries) != len(rows) or any(
        row.status != "success" or row.data_version != reference.industry_version
        or max(row.observed_at, row.received_at, row.source_time, row.effective_at) > reference.checked_at
        for row in rows
    ):
        raise ValueError("company_replay_industry_publication_mismatch")

    # Unknown ST history stays admitted. Quote coverage and the runtime blacklist
    # can shrink the market cut. Its exact members are bound by the frozen audit.
    admitted = {item.code: item for item in SelectReplaySecurities(reference)}
    market = frozenset(feature.quote.code for feature in native.market_features)
    if not market or not market <= admitted.keys() or not market.issuperset(native.requested_codes):
        raise ValueError("company_replay_reference_population_mismatch")
    for features, cutoff in (
        (native.market_features, discovery_at), (native.candidate_features, native.evaluated_at),
    ):
        for feature in features:
            check()
            quote = feature.quote
            issuer = admitted.get(quote.code)
            if (
                issuer is None or quote.code not in market or QuoteStReasons(quote)
                or quote.board.value != issuer.board or quote.listing_date != issuer.listed_on
                or quote.exchange != issuer.exchange
            ):
                raise ValueError("company_replay_reference_issuer_mismatch")
            if (
                not observation.completed_at <= feature.observed_at <= cutoff
                or max(quote.received_time, quote.source_time) > cutoff
            ):
                raise ValueError("company_replay_reference_not_visible")
            if (
                not _matches_industry(feature.model_industry, industries.get(quote.code))
                or QuoteWithIndustry(quote, feature.model_industry, day) != quote
            ):
                raise ValueError("company_replay_industry_evidence_mismatch")
    return reference.open_dates


def _matches_industry(model: ModelIndustryReference | None, row: SourceObservation | None) -> bool:
    if model is None or row is None:
        return False
    return (
        model.industry_id == row.fields.get("model_industry")
        and model.classification == row.fields.get("model_industry_classification")
        and model.effective_date.isoformat() == row.fields.get("model_industry_effective_date")
        and model.source == row.fields.get("model_industry_source")
        and model.data_version == row.fields.get("model_industry_data_version") == row.data_version
    )


__all__ = [
    "SelectReplaySecurities",
    "VerifyReplayReference",
]
