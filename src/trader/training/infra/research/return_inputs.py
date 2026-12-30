"""Assemble a single isolated return study fold from explicitly supplied daily observations."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import date, datetime
from math import isfinite

from trader.download.domain.history_revision import HistoryTrainingPoint
from trader.recommendation.domain.market.eligibility import QuoteStReasons
from trader.recommendation.domain.market.models import MarketQuote
from trader.recommendation.domain.market.price_basis import (
    HistoryPriceAnchor,
    HistoryPriceBasis,
    ResolveHistoryPriceScale,
)
from trader.recommendation.domain.market.quote_freshness import QuoteFreshnessAgeSeconds
from trader.recommendation.domain.market.tomorrow_probability import TOMORROW_FEATURE_NAMES, BuildTomorrowFeatures
from trader.recommendation.domain.publication.models import RecommendationAction, Strategy
from trader.training.domain.evaluation.return_study import (
    ReturnCandidate,
    ReturnQuotePolicy,
    ReturnReference,
    ReturnSnapshot,
    SignalCutoff,
)
from trader.training.domain.evaluation.study_factors import ComputeStudyFactors
from trader.training.domain.evaluation.study_inputs import StudySecurity
from trader.training.domain.evaluation.study_local import LocalStudyScores
from trader.training.domain.evaluation.study_schedule import StudySplit
from trader.training.infra.research.study_algorithms import Check, StudyAlgorithmUnavailableError
from trader.training.infra.research.study_features import StudyAdmission
from trader.training.infra.research.study_fit import AllocateStudyMatrix, StudyFoldInputs, StudyPredictionDay


@dataclass(frozen=True, slots=True)
class ReturnCoverage:
    trade_date: date
    cutoff: datetime
    uses_quotes: bool
    roster: tuple[str, ...]
    st_unknown: tuple[str, ...]
    missing_price: tuple[str, ...]
    missing_preclose: tuple[str, ...]
    ineligible: tuple[str, ...]
    unavailable_quote: tuple[str, ...]
    stale_quote: tuple[str, ...]
    reference_conflict: tuple[str, ...]
    missing_features: tuple[str, ...]
    actions: tuple[tuple[str, RecommendationAction], ...]
    references: tuple[ReturnReference, ...]


@dataclass(frozen=True, slots=True)
class ReturnFold:
    inputs: StudyFoldInputs
    coverage: tuple[ReturnCoverage, ...]


@dataclass(frozen=True, slots=True)
class _QuoteAudit:
    row: StudySecurity
    missing_price: bool
    missing_preclose: bool
    ineligible: bool
    unavailable_quote: bool = False
    stale_quote: bool = False
    reference_conflict: bool = False


def _as_of_quote(
    row: StudySecurity, quote: MarketQuote | None, cutoff: datetime, signal: date,
    eligible: bool, policy: ReturnQuotePolicy,
) -> _QuoteAudit:
    # Drop every field of the signal-day bar, including its adjusted close and amount.
    history = row.history[:-1]
    prior = history[-1] if history else None
    excluded = replace(
        row, history=history + (None,), eligible=False, resumed=False, resumed_after_inferred=False,
    )
    if (
        quote is None or not quote.source.strip() or not quote.data_version.strip()
        or quote.received_time.utcoffset() is None or quote.source_time.utcoffset() is None
        or not quote.source_time <= quote.received_time <= cutoff
    ):
        return _QuoteAudit(excluded, True, True, not eligible, unavailable_quote=True)
    price = quote.price
    missing_price = price is None or not isfinite(price) or price <= 0
    previous = quote.previous_close
    missing_preclose = previous is None or not isfinite(previous) or previous <= 0
    ineligible = bool(
        not eligible or row.company_exclusions or QuoteStReasons(quote) or quote.is_suspended
        or quote.is_one_price_limit or quote.is_blacklisted or quote.has_major_regulatory_risk
    )
    stale = QuoteFreshnessAgeSeconds(quote.source_time, cutoff, sessions=policy.sessions) > policy.max_age_seconds
    if stale or ineligible or missing_price or missing_preclose or price is None:
        return _QuoteAudit(excluded, missing_price, missing_preclose, ineligible, stale_quote=stale)
    if not prior or not prior.raw_close_price or not prior.qfq_close_price or (
        prior.qfq_reconstruction_anchor is not None and prior.qfq_reconstruction_anchor >= signal
    ):
        return _QuoteAudit(excluded, False, False, False, reference_conflict=True)
    anchor = HistoryPriceAnchor(prior.trade_date, prior.raw_close_price, prior.qfq_close_price)
    scale = ResolveHistoryPriceScale(
        quote, HistoryPriceBasis(signal, prior.trade_date, (anchor,), quote.data_version),
        observed_at=cutoff, historical_closes={prior.trade_date: prior.qfq_close_price},
    )
    if scale is None:
        return _QuoteAudit(excluded, False, False, False, reference_conflict=True)
    if any(
        value is not None and (not isfinite(value) or value < 0)
        for value in (quote.open_price, quote.high, quote.low, quote.amount, quote.volume)
    ):
        return _QuoteAudit(excluded, False, False, False, unavailable_quote=True)
    current = HistoryTrainingPoint(
        signal, price / scale, quote.amount, raw_volume=quote.volume, raw_open=quote.open_price,
        raw_high=quote.high, raw_low=quote.low, raw_close_price=price,
        raw_preclose=previous, raw_amount=quote.amount,
    )
    return _QuoteAudit(replace(excluded, history=history + (current,), eligible=True), False, False, False)


def _aligned(row: StudySecurity, dates: tuple[date, ...], latest_anchor: date) -> bool:
    history = row.history[-len(dates):]
    return len(history) == len(dates) and all(
        point is not None and point.trade_date == day
        and (point.qfq_reconstruction_anchor is None or point.qfq_reconstruction_anchor <= latest_anchor)
        for day, point in zip(dates, history, strict=True)
    )


def ReturnFeatures(
    rows: tuple[StudySecurity, ...], factors: tuple[str, ...], check: Check,
) -> tuple[tuple[float, ...] | None, ...]:
    """Use Tomorrow's exact raw quote contract and the shared unranked factor formulas."""
    values: list[list[float | None]] = [[] for _ in rows]
    if factors[:len(TOMORROW_FEATURE_NAMES)] == TOMORROW_FEATURE_NAMES:
        factors = factors[len(TOMORROW_FEATURE_NAMES):]
        for dest, row in zip(values, rows, strict=True):
            bar = row.history[-1]
            base = BuildTomorrowFeatures(
                bar.raw_open, bar.raw_high, bar.raw_low, bar.raw_close_price, bar.raw_volume, row.board,
            ) if bar else None
            dest.extend(base if base is not None else (None,))
    for offset in range(0, len(factors), 4):
        check()
        columns = ComputeStudyFactors(rows, factors[offset:offset + 4])
        for dest, part in zip(values, columns, strict=True):
            dest.extend(part)
    return tuple(
        tuple(value for value in items if value is not None)
        if all(value is not None and isfinite(value) for value in items) else None
        for items in values
    )


def ValidateReturnMaturity(observed: ReturnSnapshot, mature_day: date, next_partition: date) -> None:
    """Reject labels observed before maturity or after the next partition has started."""
    # Published daily bars only establish the final session, never an intraday receipt.
    if observed.daily_label_maturity is not None:
        if observed.daily_label_maturity != mature_day or mature_day >= next_partition:
            raise StudyAlgorithmUnavailableError("return_labels_not_mature")
        return
    zone = SignalCutoff(next_partition).tzinfo
    next_cutoff = datetime.combine(next_partition, observed.observed_at.astimezone(zone).time(), zone)
    received = observed.labels_received_at
    if (received is None or received.utcoffset() is None
            or not SignalCutoff(mature_day) <= received < next_cutoff):
        raise StudyAlgorithmUnavailableError("return_labels_not_mature")


def PrepareReturnFold(
    candidate: ReturnCandidate, calendar: tuple[date, ...], split: StudySplit,
    snapshot: Callable[[date], ReturnSnapshot], universe_size: int, check: Check,
    *, quote_policy: ReturnQuotePolicy | None = None,
) -> ReturnFold:
    """Consume each date once. Evaluation positions refer only to rows after calibration."""
    indices = {day: index for index, day in enumerate(calendar)}
    if (
        not all((split.fitting, split.early, split.calibration, split.evaluation))
        or split.dates != tuple(sorted(set(split.dates)))
        or not set(split.dates) <= indices.keys() or indices[split.fitting[0]] < candidate.lookback
    ):
        raise ValueError("return_split_invalid")
    data = AllocateStudyMatrix(universe_size * len(split.dates), candidate)
    industries: dict[str, int] = {}
    evaluation: list[StudyPredictionDay] = []
    coverage: list[ReturnCoverage] = []
    cursor = fit_end = early_end = calibration_end = 0
    strategy = candidate.target.strategy
    horizon = 1 if strategy is Strategy.TOMORROW else 5
    clock = None
    for expected in split.dates:
        check()
        observed = snapshot(expected)
        day = observed.day
        if day.trade_date != expected or len(day.rows) > universe_size:
            raise ValueError("return_roster_changed")
        identity = (observed.observed_at.astimezone(SignalCutoff(expected).tzinfo).time(), observed.quotes is not None)
        if clock is not None and clock != identity:
            raise ValueError("return_cutoff_changed")
        clock = identity
        if any(ref.profile != candidate.profile or ref.strategy is not strategy for ref in observed.references):
            raise ValueError("return_reference_mismatch")
        if observed.quotes is not None:
            if quote_policy is None:
                raise ValueError("return_quote_policy_required")
            quotes = {quote.code: quote for quote in observed.quotes}
            eligibility = dict(observed.intraday_eligibility)
            audits = tuple(
                _as_of_quote(
                    row, quotes.get(row.code), observed.observed_at, expected, eligibility[row.code], quote_policy,
                )
                for row in day.rows
            )
            day = replace(day, rows=tuple(audit.row for audit in audits))
        else:
            audits = tuple(
                _QuoteAudit(
                    row, row.history[-1] is None or not row.history[-1].raw_close_price,
                    row.history[-1] is not None and not row.history[-1].raw_preclose, not row.eligible,
                ) for row in day.rows
            )
        index = indices[expected]
        blind = expected >= split.evaluation[0]
        calibrating = split.calibration[0] <= expected < split.evaluation[0]
        if not blind:
            if expected <= split.fitting[-1]:
                cutoff = split.early[0]
            elif expected <= split.early[-1]:
                cutoff = split.calibration[0]
            else:
                cutoff = split.evaluation[0]
            ValidateReturnMaturity(observed, calendar[index + horizon], cutoff)
        # Use the signal-day industry only as a grouping key. Never read job-scoped membership.
        admitted, vetoes = StudyAdmission(day.rows, candidate)
        dates = calendar[index - candidate.lookback:index + 1]
        latest_anchor = dates[-2] if observed.quotes is not None else expected
        aligned = tuple(i for i in admitted if _aligned(day.rows[i], dates, latest_anchor))
        rows = tuple(day.rows[i] for i in aligned)
        features = ReturnFeatures(rows, candidate.factors, check)
        local = dict(LocalStudyScores(rows, candidate, None, None)) if blind and candidate.profile == "v1" else {}
        positions: list[tuple[int, float | None] | None] = []
        missing = [day.rows[i].code for i in sorted(set(admitted).difference(aligned))]
        start = cursor
        for row, values in zip(rows, features, strict=True):
            if values is None:
                missing.append(row.code)
                if blind:
                    positions.append(None)
                continue
            if blind:
                positions.append((cursor - calibration_end, local.get(row.code)))
            else:
                hit = row.hit(candidate.target)
                if hit is None and not calibrating:
                    continue
                if hit is not None:
                    data.labels[cursor] = int(hit)
                    realized = row.realized(strategy)
                    if realized is not None and not calibrating:
                        data.returns_pct[cursor] = realized
            data.features[cursor] = values
            data.dates[cursor] = index
            if row.industry and row.industry.strip():
                data.industries[cursor] = industries.setdefault(row.industry, len(industries))
            cursor += 1
        if blind:
            evaluation.append(StudyPredictionDay(
                expected, day.regime, (), tuple((row.code, row.board, row.industry) for row in rows),
                tuple(positions), vetoes, (), None, (),
            ))
            coverage.append(ReturnCoverage(
                expected, observed.observed_at, observed.quotes is not None, tuple(row.code for row in day.rows),
                tuple(item.code for item in observed.st if item.status == "unknown")
                if observed.st else tuple(row.code for row in day.rows),
                tuple(item.row.code for item in audits if item.missing_price),
                tuple(item.row.code for item in audits if item.missing_preclose),
                tuple(item.row.code for item in audits if item.ineligible or item.row.code in vetoes),
                tuple(item.row.code for item in audits if item.unavailable_quote),
                tuple(item.row.code for item in audits if item.stale_quote),
                tuple(item.row.code for item in audits if item.reference_conflict),
                tuple(missing), observed.actions, observed.references,
            ))
        elif start == cursor:
            raise StudyAlgorithmUnavailableError("study_required_date_without_model_rows")
        if expected == split.fitting[-1]:
            fit_end = cursor
        if expected == split.early[-1]:
            early_end = cursor
        if expected == split.calibration[-1]:
            calibration_end = cursor
    if cursor == calibration_end:
        raise StudyAlgorithmUnavailableError("study_no_evaluation_coverage")
    inputs = StudyFoldInputs.from_matrix(
        data, fit_end, early_end, calibration_end, cursor, tuple(evaluation), tuple(industries),
        weights=None, history_seconds=0.0, feature_seconds=0.0, cpu_start=0.0,
    )
    inputs.freeze()
    return ReturnFold(inputs, tuple(coverage))
