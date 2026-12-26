"""Verify the same event-bound supplier inputs during inspection and blind reconstruction."""

from collections.abc import Callable
from dataclasses import replace
from datetime import datetime
from pathlib import Path

from trader.recommendation.domain.market.quote_freshness import IsProvisionalClose
from trader.recommendation.infra.persistence.replay_capture import ReadReplayCapture
from trader.training.application.company_replay import ReplayQuoteAudit
from trader.training.application.freeze_selection_audit import SummarizeQuoteTiming
from trader.training.application.research_audit import HistoricalResearchAudit, ReplayCapture
from trader.training.infra.research.baseline_freezes import CheckedBaselineFreeze


class ReplayQuoteError(ValueError):
    """Safe diagnostic code for a missing, invalid or inconsistent attachment."""


def ReadBoundReplayCapture(
    research: Path,
    digest: str,
    checked: CheckedBaselineFreeze,
    local: HistoricalResearchAudit,
    check: Callable[[], None],
) -> ReplayCapture:
    """Validate the file and its two original batches against the frozen input cut."""
    freeze = checked.record.freeze
    check()
    try:
        source = ReadReplayCapture(research, freeze.trade_date, digest)
    except InterruptedError:
        raise
    except FileNotFoundError as exc:
        raise ReplayQuoteError("replay_capture_missing") from exc
    except OSError as exc:
        raise ReplayQuoteError("replay_capture_unavailable") from exc
    except (ValueError, TypeError, OverflowError) as exc:
        raise ReplayQuoteError("replay_capture_invalid") from exc
    check()
    native = source.native
    # The hybrid event has its own sequence. The attachment always belongs to its local parent.
    local_sequence = local.freeze_version.partition(":local:")[2].partition(":")[0]
    if (
        native.input_version != local.input_version or native.config_version != freeze.config_version
        or native.evaluated_at != local.input_observed_at or native.strategy is not freeze.strategy
        or local_sequence != str(source.sequence)
    ):
        raise ReplayQuoteError("replay_capture_identity_mismatch")
    _verify_quotes(source, check)
    _verify_population(source, local, check)
    return source


def InspectReplayQuotes(source: ReplayCapture, cutoff: datetime) -> ReplayQuoteAudit:
    """Count supplier receipts separately from the mixed population used for final ranking."""
    native = source.native
    return ReplayQuoteAudit(
        discovery_at=source.discovery_at,
        market=SummarizeQuoteTiming(
            ((item.source_time, item.received_time) for item in source.market_quotes),
            cutoff=cutoff,
            input_at=source.discovery_at,
        ),
        directed=SummarizeQuoteTiming(
            ((item.source_time, item.received_time) for item in source.directed_quotes),
            cutoff=cutoff,
            input_at=native.evaluated_at,
        ),
        provisional_market_features=sum(
            IsProvisionalClose(item.quote, source.discovery_at) for item in native.market_features
        ),
    )


def _verify_population(source: ReplayCapture, local: HistoricalResearchAudit, check: Callable[[], None]) -> None:
    """Bind the capture to the saved evaluation, including every non-selected stock."""
    native = source.native
    population = local.point_in_time_population
    features = {item.quote.code: item for item in native.market_features}
    if (
        not population or features.keys() != {item.code for item in population}
        or set(native.requested_codes) != {item.code for item in population if item.requested_for_refresh}
    ):
        raise ReplayQuoteError("replay_capture_population_mismatch")
    # Final evaluations use the directed feature when present, including rejected candidates.
    features.update((item.quote.code, item) for item in native.candidate_features)
    for item in population:
        check()
        feature = features[item.code]
        quote, decision = feature.quote, item.decision
        if (
            item.quote_source_time != quote.source_time or item.quote_source != quote.source.strip()
            or item.feature_observed_at != feature.observed_at or item.data_version != quote.data_version
            or item.board != quote.board.value
            or decision is not None and (
                decision.received_at != quote.received_time or decision.price != quote.price or decision.amount != quote.amount
            )
        ):
            raise ReplayQuoteError("replay_capture_evaluation_mismatch")


def _verify_quotes(source: ReplayCapture, check: Callable[[], None]) -> None:
    native = source.native
    if set(native.requested_codes) != {row.quote.code for row in native.candidate_features}:
        raise ReplayQuoteError("replay_directed_input_missing")
    for original, features, cutoff, market in (
        (source.market_quotes, native.market_features, source.discovery_at, True),
        (source.directed_quotes, native.candidate_features, native.evaluated_at, False),
    ):
        batch = "market" if market else "directed"
        quotes = {quote.code: quote for quote in original}
        if len(quotes) != len(original):
            raise ReplayQuoteError(f"replay_{batch}_duplicate_quote")
        for quote in original:
            check()
            if quote.received_time < quote.source_time:
                raise ReplayQuoteError(f"replay_{batch}_received_before_source")
            if quote.received_time > cutoff:
                raise ReplayQuoteError(f"replay_{batch}_received_after_input")
        refreshed = {"intraday_data_degraded"}
        before_assembly = market or native.phase == "close_fallback"
        if before_assembly:
            refreshed.update(("history_data_degraded", "research_data_degraded"))
        for row in features:
            check()
            scored = row.quote
            received = quotes.get(scored.code)
            if received is None:
                raise ReplayQuoteError(f"replay_{batch}_input_missing")
            # Assembly adds industry labels and refreshes the applicable data quality flags.
            if (
                not (set(received.execution_restrictions) - refreshed).issubset(scored.execution_restrictions)
                or replace(
                    received, industry=scored.industry if before_assembly else received.industry,
                    execution_restrictions=scored.execution_restrictions,
                ) != scored
            ):
                raise ReplayQuoteError(f"replay_{batch}_quote_mismatch")


__all__ = [
    "InspectReplayQuotes",
    "ReadBoundReplayCapture",
    "ReplayQuoteError",
]
