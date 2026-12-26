"""Lossless JSON for the two input cuts of a non-preview local decision.

The native input identity is derived by its owner. The surrounding evidence
receipt must bind the exact bytes too, since that identity does not hash values.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from datetime import date, datetime
from io import BytesIO
from typing import Literal, TypeVar, cast

from trader.download.domain.company_events import (
    CompanyDataState,
    CompanyEventStatus,
    CompanyLevelMilestone,
    CompanyMeasurements,
    CompanyPositiveEvent,
    CompanyPositiveStatus,
    CompanyPositiveType,
    CompanyReviewReason,
    CompanyRiskEvent,
    CompanyRiskType,
    CompanySeverityBasis,
    CompanySubject,
    ContractMeasurements,
    IncreaseMeasurements,
    ReductionPlan,
    RepurchaseMeasurements,
    RepurchasePurpose,
)
from trader.download.domain.company_evidence import CompanyFinancial, CompanyRatio
from trader.download.domain.company_facts import CompanyFacts
from trader.download.domain.company_source_records import (
    CompanyFinancialField,
    CompanyFinancialMissingField,
    CompanyFinancialScoringObservation,
    CompanyFinancialSourceObservation,
    CompanyFinancialSourceValues,
)
from trader.infra.clock.shanghai import InShanghaiTime
from trader.infra.serialization.fields import AsSequence, IsBoolean, IsFiniteNumber, IsInteger
from trader.recommendation.application.ports.scoring import D25NativeInput, ScoredNativeInput, TomorrowNativeInput
from trader.recommendation.domain.evidence.review import RiskFact
from trader.recommendation.domain.market.history_alignment import ModelHistoryQuality
from trader.recommendation.domain.market.models import (
    Board,
    BoardPopulation,
    CrossSectionStats,
    Evidence,
    FeatureSnapshot,
    MarketQuote,
    ModelIndustryReference,
)
from trader.recommendation.domain.market.research import ResearchComponentCoverage, ResearchComponentStatus
from trader.recommendation.domain.market.v5.features import ModelPriceVolumeSequence
from trader.recommendation.domain.publication.models import Strategy
from trader.recommendation.domain.scoring.company import CompanyEventWindow, CompanyScoringContext, D25FinancialScores

_T = TypeVar("_T")
MAX_REPLAY_NATIVE_BYTES = 256 * 1024**2


def _project_quote(quote: MarketQuote) -> dict[str, object]:
    return {
        "code": quote.code, "name": quote.name, "price": quote.price,
        "previous_close": quote.previous_close, "open_price": quote.open_price, "high": quote.high, "low": quote.low,
        "pct_change": quote.pct_change, "change_5m": quote.change_5m, "speed": quote.speed,
        "volume_ratio": quote.volume_ratio, "turnover_rate": quote.turnover_rate, "amount": quote.amount,
        "amplitude": quote.amplitude, "market_cap": quote.market_cap, "industry": quote.industry,
        "source": quote.source, "source_time": quote.source_time, "received_time": quote.received_time,
        "data_version": quote.data_version, "is_st": quote.is_st, "is_suspended": quote.is_suspended,
        "is_one_price_limit": quote.is_one_price_limit, "is_blacklisted": quote.is_blacklisted,
        "has_major_regulatory_risk": quote.has_major_regulatory_risk,
        "cross_source_deviation_pct": quote.cross_source_deviation_pct,
        "cross_source_verified": quote.cross_source_verified, "board": quote.board,
        "board_source": quote.board_source, "board_reliability": quote.board_reliability,
        "exchange": quote.exchange, "listing_date": quote.listing_date, "listing_age_sessions": quote.listing_age_sessions,
        "is_relisted_first_session": quote.is_relisted_first_session,
        "is_delisting_period_first_session": quote.is_delisting_period_first_session,
        "has_price_limit": quote.has_price_limit, "exchange_limit_pct": quote.exchange_limit_pct,
        "strategy_hot_cap_pct": quote.strategy_hot_cap_pct, "rule_version": quote.rule_version,
        "rule_effective_date": quote.rule_effective_date, "execution_restrictions": quote.execution_restrictions,
        "volume": quote.volume,
    }


def _project_feature(feature: FeatureSnapshot) -> dict[str, object]:
    if feature.preview_context is not None:
        raise ValueError("replay_native_preview")
    return {
        "quote": _project_quote(feature.quote), "values": dict(feature.values), "observed_at": feature.observed_at,
        "history_days": feature.history_days, "market_regime": feature.market_regime,
        "missing_fields": feature.missing_fields, "evidence": feature.evidence,
        "external_risk_facts": feature.external_risk_facts, "normalization": dict(feature.normalization),
        "missing_reasons": dict(feature.missing_reasons), "board_data_reliability": feature.board_data_reliability,
        "board_supported_weight": feature.board_supported_weight, "board_policy_id": feature.board_policy_id,
        "board_policy_version": feature.board_policy_version, "board_population": feature.board_population,
        "merge_epoch": feature.merge_epoch, "competition_group_id": feature.competition_group_id,
        "competition_group_source": feature.competition_group_source,
        "competition_group_version": feature.competition_group_version, "liquidity_bucket": feature.liquidity_bucket,
        "parameter_status": feature.parameter_status, "selection_skip_reason": feature.selection_skip_reason,
        "model_industry": feature.model_industry, "research_components": feature.research_components,
        "model_sequence": feature.model_sequence, "model_history_quality": feature.model_history_quality,
        "company_context": feature.company_context, "d25_financial_scores": feature.d25_financial_scores,
    }


def _project(value: object) -> object:
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, Evidence):
        return {
            "evidence_id": value.evidence_id, "evidence_type": value.evidence_type, "title": value.title,
            "source": value.source, "published_at": value.published_at, "received_at": value.received_at,
            "data_version": value.data_version,
        }
    if isinstance(value, RiskFact):
        return {
            "risk_fact_id": value.risk_fact_id, "risk_code": value.risk_code, "severity": value.severity,
            "penalty": value.penalty, "source": value.source, "observed_at": value.observed_at,
            "confidence": value.confidence, "evidence_ids": value.evidence_ids, "group": value.group,
            "veto": value.veto, "threshold": value.threshold, "actual": value.actual, "assessment": value.assessment,
        }
    if isinstance(value, CrossSectionStats):
        return {
            "lower_bound": value.lower_bound, "upper_bound": value.upper_bound, "sample_size": value.sample_size,
            "missing_count": value.missing_count, "lower_quantile": value.lower_quantile,
            "upper_quantile": value.upper_quantile, "population_data_version": value.population_data_version,
        }
    if isinstance(value, BoardPopulation):
        return {
            "trade_date": value.trade_date, "phase": value.phase, "board": value.board,
            "data_version": value.data_version, "population_version": value.population_version,
            "sample_size": value.sample_size, "missing_count": value.missing_count, "liquidity_p50": value.liquidity_p50,
            "liquidity_p80": value.liquidity_p80, "fallback_trade_date": value.fallback_trade_date,
            "fallback_age_sessions": value.fallback_age_sessions, "status": value.status,
        }
    if isinstance(value, ModelIndustryReference):
        return {
            "industry_id": value.industry_id, "classification": value.classification,
            "effective_date": value.effective_date, "source": value.source, "data_version": value.data_version,
        }
    if isinstance(value, ResearchComponentCoverage):
        return {
            "financial": value.financial, "announcements": value.announcements,
            "pledge": value.pledge, "unlock": value.unlock,
        }
    if isinstance(value, ModelPriceVolumeSequence):
        return {
            "code": value.code, "dates": value.dates, "values": value.values,
            "source_identity": value.source_identity, "contract": value.contract,
        }
    if isinstance(value, ModelHistoryQuality):
        return {
            "failure": value.failure, "estimated_sessions": value.estimated_sessions,
            "suspended_sessions": value.suspended_sessions,
        }
    return _project_company(value)


def _project_company(value: object) -> dict[str, object]:
    if isinstance(value, CompanyScoringContext):
        return {"facts": value.facts, "windows": value.windows, "coverage_current": value.coverage_current}
    if isinstance(value, CompanyFacts):
        return {
            "code": value.code, "financial": value.financial, "latest_financial": value.latest_financial,
            "financial_state": value.financial_state, "pledge": value.pledge, "pledge_state": value.pledge_state,
            "unlock_schedule": value.unlock_schedule, "unlock_checked_at": value.unlock_checked_at,
            "unlock_coverage_end": value.unlock_coverage_end, "unlock_state": value.unlock_state,
            "risk_events": value.risk_events, "positive_events": value.positive_events,
            "review_reasons": value.review_reasons, "pending_document_count": value.pending_document_count,
            "announcement_coverage_start": value.announcement_coverage_start,
            "announcement_coverage_end": value.announcement_coverage_end,
            "announcement_state": value.announcement_state, "checked_at": value.checked_at, "published_at": value.published_at,
        }
    if isinstance(value, CompanyFinancial):
        return {
            "code": value.code, "report_date": value.report_date, "published_at": value.published_at,
            **dict(CompanyFinancialSourceValues(value)),
        }
    if isinstance(value, CompanyRatio):
        return {"code": value.code, "day": value.day, "ratio_pct": value.ratio_pct}
    if isinstance(value, CompanyReviewReason):
        return {
            "scope": value.scope, "reason_code": value.reason_code, "evidence_id": value.evidence_id,
            "detected_at": value.detected_at, "summary": value.summary,
        }
    if isinstance(value, CompanyEventWindow):
        return {
            "event_id": value.event_id, "level": value.level, "qualified_at": value.qualified_at,
            "tomorrow_until": value.tomorrow_until, "d25_until": value.d25_until,
        }
    if isinstance(value, CompanyRiskEvent):
        return {
            "event_id": value.event_id, "risk_type": value.risk_type, "risk_level": value.risk_level,
            "subject_type": value.subject_type, "severity_basis": value.severity_basis, "case_id": value.case_id,
            "first_disclosed_at": value.first_disclosed_at, "last_disclosed_at": value.last_disclosed_at,
            "effective_at": value.effective_at, "status": value.status, "resolved_at": value.resolved_at,
            "expires_at": value.expires_at, "summary": value.summary, "evidence_ids": value.evidence_ids,
            "reduction_plan": value.reduction_plan,
        }
    if isinstance(value, ReductionPlan):
        return {
            "planned_start_date": value.planned_start_date, "planned_end_date": value.planned_end_date,
            "planned_ratio_pct": value.planned_ratio_pct, "completion_disclosed_at": value.completion_disclosed_at,
        }
    if isinstance(value, CompanyPositiveEvent):
        return {
            "event_id": value.event_id, "event_type": value.event_type, "subject_type": value.subject_type,
            "status": value.status, "first_disclosed_at": value.first_disclosed_at,
            "last_disclosed_at": value.last_disclosed_at, "cancelled_at": value.cancelled_at,
            "positive_level": value.positive_level, "summary": value.summary, "evidence_ids": value.evidence_ids,
            "measurements": value.measurements, "level_milestones": value.level_milestones,
            "not_eligible_reason": value.not_eligible_reason,
        }
    if isinstance(value, CompanyLevelMilestone):
        return {
            "level": value.level, "qualified_at": value.qualified_at, "measurement_value_pct": value.measurement_value_pct,
            "evidence_id": value.evidence_id,
        }
    if isinstance(value, RepurchaseMeasurements):
        return {"actual_ratio_pct": value.actual_ratio_pct, "purpose": value.purpose}
    if isinstance(value, IncreaseMeasurements):
        return {"actual_ratio_pct": value.actual_ratio_pct}
    if isinstance(value, ContractMeasurements):
        return {
            "contract_amount_cny": value.contract_amount_cny,
            "reference_annual_revenue_cny": value.reference_annual_revenue_cny,
            "reference_report_date": value.reference_report_date, "reference_disclosed_at": value.reference_disclosed_at,
            "amount_to_revenue_pct": value.amount_to_revenue_pct, "binding_confirmed": value.binding_confirmed,
            "amount_basis": value.amount_basis,
        }
    if isinstance(value, D25FinancialScores):
        return {
            "source": value.source, "quality": value.quality, "value": value.value,
            "growth": value.growth, "adopted_at": value.adopted_at,
        }
    if isinstance(value, CompanyFinancialScoringObservation):
        return {"observation": value.observation, "available_at": value.available_at}
    if isinstance(value, CompanyFinancialSourceObservation):
        return {
            "financial": value.financial, "source_security_identity": value.source_security_identity,
            "source_notice_at": value.source_notice_at, "source_updated_at": value.source_updated_at,
            "observed_at": value.observed_at, "currency": value.currency,
            "record_hash": value.record_hash, "missing_fields": value.missing_fields,
        }
    if isinstance(value, CompanyFinancialMissingField):
        return {"field": value.field, "reason": value.reason}
    raise ValueError("replay_native_unsupported_value")


def _json(value: object) -> bytes:
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"), default=_project).encode()


def _check_company(context: CompanyScoringContext, code: str, cutoff: datetime) -> None:
    facts = context.facts
    if facts.code != code:
        raise ValueError("replay_native_company_mismatch")
    # Expiry, lock-up and plan dates may describe a future event. Only evidence
    # already disclosed and observed by the cut is usable.
    times: list[datetime | None] = [facts.checked_at, facts.published_at, facts.unlock_checked_at]
    times.extend(item.published_at for item in (facts.financial, facts.latest_financial) if item is not None)
    times.extend(item.detected_at for item in facts.review_reasons)
    times.extend(item.qualified_at for item in context.windows)
    for risk in facts.risk_events:
        times.extend((risk.last_disclosed_at, risk.resolved_at))
        if risk.reduction_plan is not None:
            times.append(risk.reduction_plan.completion_disclosed_at)
    for event in facts.positive_events:
        times.extend((event.last_disclosed_at, event.cancelled_at))
        if isinstance(event.measurements, ContractMeasurements):
            times.append(event.measurements.reference_disclosed_at)
    if any(at is not None and (at.utcoffset() is None or at > cutoff) for at in times):
        raise ValueError("replay_native_future_company_evidence")


def _check_native(native: ScoredNativeInput) -> None:
    if native.preview_context is not None or native.phase == "preview":
        raise ValueError("replay_native_preview")
    if type(native) not in (TomorrowNativeInput, D25NativeInput):
        raise ValueError("replay_native_strategy_invalid")
    market = {feature.quote.code for feature in native.market_features}
    if not set(native.requested_codes) <= market:
        raise ValueError("replay_native_request_mismatch")
    for rows in (native.market_features, native.candidate_features):
        for feature in rows:
            code = _code(feature.quote.code)
            sequence = feature.model_sequence
            if sequence is not None and (sequence.code != code or sequence.dates[-1] >= native.trade_date):
                raise ValueError("replay_native_sequence_mismatch")
            if feature.model_industry is not None and feature.model_industry.effective_date > native.trade_date:
                raise ValueError("replay_native_future_industry")
            context = feature.company_context
            if context is not None:
                _check_company(context, code, native.evaluated_at)
            scores = feature.d25_financial_scores
            if scores is not None and (
                scores.adopted_at is not None and scores.adopted_at.utcoffset() is None
                or scores.available_at > native.evaluated_at
            ):
                raise ValueError("replay_native_future_financial_evidence")


def EncodeReplayNative(native: ScoredNativeInput) -> bytes:
    """Retain original row order and separate the market and directed quotes, including rejected rows."""
    _check_native(native)
    header = {
        "strategy": native.strategy, "trade_date": native.trade_date, "phase": native.phase,
        "data_version": native.data_version, "config_version": native.config_version,
        "evaluated_at": native.evaluated_at, "requested_codes": native.requested_codes,
        "preselect_max_age_seconds": native.preselect_max_age_seconds, "score_max_age_seconds": native.score_max_age_seconds,
    }
    # Project one feature at a time so the serialized copy needs no second full Python object tree.
    output = BytesIO()
    output.write(_json(header)[:-1])
    for name, rows in (("market_features", native.market_features), ("candidate_features", native.candidate_features)):
        output.write(b',' + _json(name) + b':[')
        for index, row in enumerate(rows):
            if index:
                output.write(b",")
            output.write(_json(_project_feature(row)))
            if output.tell() > MAX_REPLAY_NATIVE_BYTES - 2:
                raise ValueError("replay_native_size_exceeded")
        output.write(b"]")
    output.write(b"}")
    if output.tell() > MAX_REPLAY_NATIVE_BYTES:
        raise ValueError("replay_native_size_exceeded")
    return output.getvalue()


def _text(value: object) -> str:
    if not isinstance(value, str):
        raise ValueError("replay_native_text_invalid")
    return value


def _identity(value: object) -> str:
    text = _text(value)
    if not text.strip():
        raise ValueError("replay_native_identity_missing")
    return text


def _code(value: object) -> str:
    code = _text(value)
    if len(code) != 6 or not code.isascii() or not code.isdigit():
        raise ValueError("replay_native_code_invalid")
    return code


def _number(value: object) -> float:
    if not IsFiniteNumber(value):
        raise ValueError("replay_native_number_invalid")
    return value


def _optional_number(value: object) -> float | None:
    return None if value is None else _number(value)


def _count(value: object) -> int:
    if not IsInteger(value) or value < 0:
        raise ValueError("replay_native_count_invalid")
    return value


def _flag(value: object) -> bool:
    if not IsBoolean(value):
        raise ValueError("replay_native_boolean_invalid")
    return value


def _day(value: object) -> date:
    text = _text(value)
    day = date.fromisoformat(text)
    if day.isoformat() != text:
        raise ValueError("replay_native_date_invalid")
    return day


def _at(value: object) -> datetime:
    text = _text(value)
    at = datetime.fromisoformat(text)
    if at.utcoffset() is None or at.isoformat() != text:
        raise ValueError("replay_native_timestamp_invalid")
    # Restore the business zone without changing the original offset of supplier receipts.
    local = InShanghaiTime(at)
    return local if local.utcoffset() == at.utcoffset() else at


def _mapping(raw: object) -> dict[str, object]:
    # Only called on trees owned by this decoder. JSON object keys are strings.
    if not isinstance(raw, dict):
        raise ValueError("replay_native_object_invalid")
    return cast(dict[str, object], raw)


class _Fields:
    """Consume every key exactly once. Nullable fields still require explicit keys."""

    def __init__(self, raw: object) -> None:
        self.remaining = _mapping(raw)

    def take(self, key: str) -> object:
        try:
            return self.remaining.pop(key)
        except KeyError as error:
            raise ValueError(f"replay_native_missing_field:{key}") from error

    def text(self, key: str) -> str:
        return _text(self.take(key))

    def timestamp(self, key: str) -> datetime:
        return _at(self.take(key))

    def count(self, key: str) -> int:
        return _count(self.take(key))

    def flag(self, key: str) -> bool:
        return _flag(self.take(key))

    def number(self, key: str) -> float:
        return _number(self.take(key))

    def nullable_number(self, key: str) -> float | None:
        return _optional_number(self.take(key))

    def optional(self, key: str, parse: Callable[[object], _T]) -> _T | None:
        raw = self.take(key)
        return None if raw is None else parse(raw)

    def many(self, key: str, parse: Callable[[object], _T]) -> tuple[_T, ...]:
        values = AsSequence(self.take(key))
        if values is None:
            raise ValueError("replay_native_sequence_invalid")
        return tuple(parse(value) for value in values)

    def mapping(self, key: str, parse: Callable[[object], _T]) -> dict[str, _T]:
        return {_identity(name): parse(value) for name, value in _mapping(self.take(key)).items()}


def _record(read: Callable[[_Fields], _T]) -> Callable[[object], _T]:
    def decode(raw: object) -> _T:
        fields = _Fields(raw)
        result = read(fields)
        if fields.remaining:
            raise ValueError("replay_native_unexpected_field")
        return result

    return decode


@_record
def _quote(row: _Fields) -> MarketQuote:
    return MarketQuote(
        code=_code(row.take("code")), name=row.text("name"), price=row.nullable_number("price"),
        previous_close=row.nullable_number("previous_close"), open_price=row.nullable_number("open_price"),
        high=row.nullable_number("high"), low=row.nullable_number("low"), pct_change=row.nullable_number("pct_change"),
        change_5m=row.nullable_number("change_5m"), speed=row.nullable_number("speed"),
        volume_ratio=row.nullable_number("volume_ratio"), turnover_rate=row.nullable_number("turnover_rate"),
        amount=row.nullable_number("amount"), amplitude=row.nullable_number("amplitude"),
        market_cap=row.nullable_number("market_cap"), industry=row.text("industry"), source=row.text("source"),
        source_time=row.timestamp("source_time"), received_time=row.timestamp("received_time"),
        data_version=row.text("data_version"), is_st=row.flag("is_st"), is_suspended=row.flag("is_suspended"),
        is_one_price_limit=row.flag("is_one_price_limit"), is_blacklisted=row.flag("is_blacklisted"),
        has_major_regulatory_risk=row.flag("has_major_regulatory_risk"),
        cross_source_deviation_pct=row.nullable_number("cross_source_deviation_pct"),
        cross_source_verified=row.flag("cross_source_verified"), board=Board(row.text("board")),
        board_source=row.text("board_source"), board_reliability=row.text("board_reliability"),
        exchange=row.text("exchange"), listing_date=row.optional("listing_date", _day),
        listing_age_sessions=row.optional("listing_age_sessions", _count),
        is_relisted_first_session=row.optional("is_relisted_first_session", _flag),
        is_delisting_period_first_session=row.optional("is_delisting_period_first_session", _flag),
        has_price_limit=row.optional("has_price_limit", _flag),
        exchange_limit_pct=row.nullable_number("exchange_limit_pct"),
        strategy_hot_cap_pct=row.nullable_number("strategy_hot_cap_pct"), rule_version=row.text("rule_version"),
        rule_effective_date=row.optional("rule_effective_date", _day),
        execution_restrictions=row.many("execution_restrictions", _text), volume=row.nullable_number("volume"),
    )


@_record
def _evidence(row: _Fields) -> Evidence:
    return Evidence(
        row.text("evidence_id"), row.text("evidence_type"), row.text("title"), row.text("source"),
        row.timestamp("published_at"), row.optional("received_at", _at), row.text("data_version"),
    )


@_record
def _risk_fact(row: _Fields) -> RiskFact:
    actual = row.take("actual")
    return RiskFact(
        row.text("risk_fact_id"), row.text("risk_code"), row.text("severity"), row.number("penalty"),
        row.text("source"), row.timestamp("observed_at"), row.number("confidence"), row.many("evidence_ids", _text),
        row.text("group"), row.flag("veto"), row.text("threshold"),
        actual if isinstance(actual, (str, bool)) else _optional_number(actual), row.text("assessment"),
    )


@_record
def _stats(row: _Fields) -> CrossSectionStats:
    return CrossSectionStats(
        row.nullable_number("lower_bound"), row.nullable_number("upper_bound"), row.count("sample_size"),
        row.count("missing_count"), row.number("lower_quantile"), row.number("upper_quantile"),
        row.text("population_data_version"),
    )


@_record
def _population(row: _Fields) -> BoardPopulation:
    status = row.text("status")
    if status not in ("current", "fallback", "stale", "insufficient"):
        raise ValueError("replay_native_board_population_invalid")
    return BoardPopulation(
        row.text("trade_date"), row.text("phase"), Board(row.text("board")), row.text("data_version"),
        row.text("population_version"), row.count("sample_size"), row.count("missing_count"),
        row.nullable_number("liquidity_p50"), row.nullable_number("liquidity_p80"),
        row.optional("fallback_trade_date", _text), row.optional("fallback_age_sessions", _count),
        cast(Literal["current", "fallback", "stale", "insufficient"], status),
    )


@_record
def _industry(row: _Fields) -> ModelIndustryReference:
    return ModelIndustryReference(
        row.text("industry_id"), row.text("classification"), _day(row.take("effective_date")), row.text("source"),
        row.text("data_version"),
    )


@_record
def _coverage(row: _Fields) -> ResearchComponentCoverage:
    return ResearchComponentCoverage(
        cast(ResearchComponentStatus, row.text("financial")), cast(ResearchComponentStatus, row.text("announcements")),
        cast(ResearchComponentStatus, row.text("pledge")), cast(ResearchComponentStatus, row.text("unlock")),
    )


@_record
def _sequence(row: _Fields) -> ModelPriceVolumeSequence:
    return ModelPriceVolumeSequence(
        _code(row.take("code")), row.many("dates", _day), row.many("values", _number),
        row.text("source_identity"), row.text("contract"),
    )


@_record
def _quality(row: _Fields) -> ModelHistoryQuality:
    return ModelHistoryQuality(
        row.optional("failure", _text), row.count("estimated_sessions"), row.count("suspended_sessions"),
    )


@_record
def _financial(row: _Fields) -> CompanyFinancial:
    return CompanyFinancial(
        _code(row.take("code")), _day(row.take("report_date")), row.timestamp("published_at"),
        row.nullable_number("basic_eps"), row.nullable_number("book_value_per_share"),
        row.nullable_number("revenue_growth_pct"), row.nullable_number("net_profit_growth_pct"),
        row.nullable_number("core_profit_growth_pct"), row.nullable_number("roe_pct"),
        row.nullable_number("parent_net_profit"), row.nullable_number("core_net_profit"),
    )


@_record
def _missing_field(row: _Fields) -> CompanyFinancialMissingField:
    return CompanyFinancialMissingField(
        cast(CompanyFinancialField, row.text("field")), cast(Literal["source_null"], row.text("reason")),
    )


@_record
def _observation(row: _Fields) -> CompanyFinancialSourceObservation:
    return CompanyFinancialSourceObservation(
        _financial(row.take("financial")), row.text("source_security_identity"), row.timestamp("source_notice_at"),
        row.optional("source_updated_at", _at), row.timestamp("observed_at"), row.text("currency"),
        row.text("record_hash"), row.many("missing_fields", _missing_field),
    )


@_record
def _scoring_observation(row: _Fields) -> CompanyFinancialScoringObservation:
    return CompanyFinancialScoringObservation(_observation(row.take("observation")), row.timestamp("available_at"))


@_record
def _financial_scores(row: _Fields) -> D25FinancialScores:
    return D25FinancialScores(
        _scoring_observation(row.take("source")), row.nullable_number("quality"),
        row.nullable_number("value"), row.nullable_number("growth"), row.optional("adopted_at", _at),
    )


@_record
def _ratio(row: _Fields) -> CompanyRatio:
    return CompanyRatio(_code(row.take("code")), _day(row.take("day")), row.number("ratio_pct"))


@_record
def _reason(row: _Fields) -> CompanyReviewReason:
    return CompanyReviewReason(
        row.text("scope"), row.text("reason_code"), row.optional("evidence_id", _text), row.timestamp("detected_at"),
        row.text("summary"),
    )


@_record
def _window(row: _Fields) -> CompanyEventWindow:
    return CompanyEventWindow(
        row.text("event_id"), row.count("level"), row.timestamp("qualified_at"),
        row.optional("tomorrow_until", _at), row.optional("d25_until", _at),
    )


@_record
def _reduction_plan(row: _Fields) -> ReductionPlan:
    return ReductionPlan(
        row.optional("planned_start_date", _day), row.optional("planned_end_date", _day),
        row.nullable_number("planned_ratio_pct"), row.optional("completion_disclosed_at", _at),
    )


@_record
def _risk_event(row: _Fields) -> CompanyRiskEvent:
    return CompanyRiskEvent(
        row.text("event_id"), CompanyRiskType(row.text("risk_type")), row.count("risk_level"),
        CompanySubject(row.text("subject_type")), CompanySeverityBasis(row.text("severity_basis")),
        row.optional("case_id", _text), row.timestamp("first_disclosed_at"), row.timestamp("last_disclosed_at"),
        row.timestamp("effective_at"), CompanyEventStatus(row.text("status")), row.optional("resolved_at", _at),
        row.optional("expires_at", _at), row.text("summary"), row.many("evidence_ids", _text),
        row.optional("reduction_plan", _reduction_plan),
    )


@_record
def _repurchase(row: _Fields) -> RepurchaseMeasurements:
    return RepurchaseMeasurements(row.nullable_number("actual_ratio_pct"), RepurchasePurpose(row.text("purpose")))


@_record
def _increase(row: _Fields) -> IncreaseMeasurements:
    return IncreaseMeasurements(row.nullable_number("actual_ratio_pct"))


@_record
def _contract(row: _Fields) -> ContractMeasurements:
    return ContractMeasurements(
        row.nullable_number("contract_amount_cny"), row.nullable_number("reference_annual_revenue_cny"),
        row.optional("reference_report_date", _day), row.optional("reference_disclosed_at", _at),
        row.nullable_number("amount_to_revenue_pct"), row.flag("binding_confirmed"), row.text("amount_basis"),
    )


@_record
def _milestone(row: _Fields) -> CompanyLevelMilestone:
    return CompanyLevelMilestone(
        row.count("level"), row.timestamp("qualified_at"), row.number("measurement_value_pct"), row.text("evidence_id"),
    )


@_record
def _positive_event(row: _Fields) -> CompanyPositiveEvent:
    kind = CompanyPositiveType(row.text("event_type"))
    raw = row.take("measurements")
    measurements: CompanyMeasurements
    if kind is CompanyPositiveType.SHARE_REPURCHASE:
        measurements = _repurchase(raw)
    elif kind is CompanyPositiveType.SHAREHOLDER_INCREASE:
        measurements = _increase(raw)
    else:
        measurements = _contract(raw)
    return CompanyPositiveEvent(
        row.text("event_id"), kind, CompanySubject(row.text("subject_type")), CompanyPositiveStatus(row.text("status")),
        row.timestamp("first_disclosed_at"), row.timestamp("last_disclosed_at"), row.optional("cancelled_at", _at),
        row.count("positive_level"), row.text("summary"), row.many("evidence_ids", _text), measurements,
        row.many("level_milestones", _milestone), row.optional("not_eligible_reason", _text),
    )


@_record
def _facts(row: _Fields) -> CompanyFacts:
    return CompanyFacts(
        code=_code(row.take("code")), financial=row.optional("financial", _financial),
        latest_financial=row.optional("latest_financial", _financial),
        financial_state=CompanyDataState(row.text("financial_state")), pledge=row.optional("pledge", _ratio),
        pledge_state=CompanyDataState(row.text("pledge_state")), unlock_schedule=row.many("unlock_schedule", _ratio),
        unlock_checked_at=row.optional("unlock_checked_at", _at), unlock_coverage_end=row.optional("unlock_coverage_end", _day),
        unlock_state=CompanyDataState(row.text("unlock_state")), risk_events=row.many("risk_events", _risk_event),
        positive_events=row.many("positive_events", _positive_event), review_reasons=row.many("review_reasons", _reason),
        pending_document_count=row.count("pending_document_count"),
        announcement_coverage_start=row.optional("announcement_coverage_start", _day),
        announcement_coverage_end=row.optional("announcement_coverage_end", _day),
        announcement_state=CompanyDataState(row.text("announcement_state")), checked_at=row.timestamp("checked_at"),
        published_at=row.timestamp("published_at"),
    )


@_record
def _company(row: _Fields) -> CompanyScoringContext:
    return CompanyScoringContext(_facts(row.take("facts")), row.many("windows", _window), row.flag("coverage_current"))


@_record
def _feature(row: _Fields) -> FeatureSnapshot:
    return FeatureSnapshot(
        quote=_quote(row.take("quote")), values=row.mapping("values", _optional_number),
        observed_at=row.timestamp("observed_at"), history_days=row.count("history_days"),
        market_regime=row.text("market_regime"), missing_fields=row.many("missing_fields", _text),
        evidence=row.many("evidence", _evidence), external_risk_facts=row.many("external_risk_facts", _risk_fact),
        normalization=row.mapping("normalization", _stats), missing_reasons=row.mapping("missing_reasons", _text),
        board_data_reliability=row.number("board_data_reliability"), board_supported_weight=row.number("board_supported_weight"),
        board_policy_id=row.text("board_policy_id"), board_policy_version=row.text("board_policy_version"),
        board_population=row.optional("board_population", _population), merge_epoch=row.text("merge_epoch"),
        competition_group_id=row.text("competition_group_id"), competition_group_source=row.text("competition_group_source"),
        competition_group_version=row.text("competition_group_version"), liquidity_bucket=row.text("liquidity_bucket"),
        parameter_status=row.text("parameter_status"), selection_skip_reason=row.text("selection_skip_reason"),
        model_industry=row.optional("model_industry", _industry), research_components=row.optional("research_components", _coverage),
        model_sequence=row.optional("model_sequence", _sequence),
        model_history_quality=row.optional("model_history_quality", _quality),
        company_context=row.optional("company_context", _company),
        d25_financial_scores=row.optional("d25_financial_scores", _financial_scores),
    )


@_record
def _native(row: _Fields) -> ScoredNativeInput:
    strategy = Strategy(row.text("strategy"))
    if strategy not in (Strategy.TOMORROW, Strategy.D25):
        raise ValueError("replay_native_strategy_invalid")
    create = TomorrowNativeInput if strategy is Strategy.TOMORROW else D25NativeInput
    return create(
        trade_date=_day(row.take("trade_date")), phase=_identity(row.take("phase")),
        data_version=_identity(row.take("data_version")), config_version=_identity(row.take("config_version")),
        evaluated_at=row.timestamp("evaluated_at"), market_features=row.many("market_features", _feature),
        requested_codes=row.many("requested_codes", _code), candidate_features=row.many("candidate_features", _feature),
        preselect_max_age_seconds=row.number("preselect_max_age_seconds"),
        score_max_age_seconds=row.number("score_max_age_seconds"),
    )


def _unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("replay_native_duplicate_field")
    return result


def DecodeReplayNative(payload: bytes) -> ScoredNativeInput:
    """Rebuild only real scoring inputs, with required exact schemas at each nesting level."""
    if not isinstance(payload, bytes) or not 0 < len(payload) <= MAX_REPLAY_NATIVE_BYTES:
        raise ValueError("replay_native_size_invalid")
    try:
        native = _native(json.loads(payload.decode("utf-8"), object_pairs_hook=_unique_object))
        _check_native(native)
    except (OverflowError, RecursionError, UnicodeError, json.JSONDecodeError) as error:
        raise ValueError("replay_native_json_invalid") from error
    return native


MAX_SOURCE_QUOTE_BYTES = 48 * 1024**2


def EncodeSourceQuotes(market: tuple[MarketQuote, ...], directed: tuple[MarketQuote, ...]) -> bytes:
    """Quotes received before feature assembly, including those outside the scored universe."""
    output = BytesIO()
    for category, rows in (("market", market), ("directed", directed)):
        if len(rows) > 12000:
            raise ValueError("source_quote_population_limit")
        output.write(b'{"market":[' if category == "market" else b'],"directed":[')
        for index, quote in enumerate(rows):
            if index:
                output.write(b",")
            output.write(_json(_project_quote(quote)))
            if output.tell() > MAX_SOURCE_QUOTE_BYTES - 32:
                raise ValueError("source_quote_bytes_limit")
    output.write(b"]}")
    return output.getvalue()


@_record
def _sources(fields: _Fields) -> tuple[tuple[MarketQuote, ...], tuple[MarketQuote, ...]]:
    return fields.many("market", _quote), fields.many("directed", _quote)


def DecodeSourceQuotes(payload: bytes) -> tuple[tuple[MarketQuote, ...], tuple[MarketQuote, ...]]:
    if not 0 < len(payload) <= MAX_SOURCE_QUOTE_BYTES:
        raise ValueError("source_quote_bytes_limit")
    try:
        result = _sources(json.loads(payload.decode("utf-8"), object_pairs_hook=_unique_object))
    except (OverflowError, RecursionError, UnicodeError, json.JSONDecodeError) as exc:
        raise ValueError("source_quote_json_invalid") from exc
    if any(len(rows) > 12000 for rows in result):
        raise ValueError("source_quote_population_limit")
    return result


__all__ = [
    "MAX_REPLAY_NATIVE_BYTES", "MAX_SOURCE_QUOTE_BYTES", "DecodeReplayNative", "EncodeReplayNative",
    "DecodeSourceQuotes", "EncodeSourceQuotes",
]
