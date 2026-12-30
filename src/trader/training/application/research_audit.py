"""Immutable research audit projected from an already-built freeze batch."""

from __future__ import annotations

import hashlib
import json
import math
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import date, datetime
from typing import Literal

from trader.recommendation.application.pipeline.final_selection.freeze_projection import ScoredLocalProjection
from trader.recommendation.application.ports.loaded_profile import ModelDiagnostics, TomorrowProbability
from trader.recommendation.application.ports.scoring import ScoredNativeInput
from trader.recommendation.domain.market.eligibility import IssuerEligibilityReason, QuoteStReasons
from trader.recommendation.domain.market.epochs import CompanyAdoption
from trader.recommendation.domain.market.models import MarketQuote
from trader.recommendation.domain.market.return_probabilities import ValidReturnProbabilities
from trader.recommendation.domain.publication.freeze_identity import ScoredFreeze
from trader.recommendation.domain.publication.models import ScoredDisposition, Strategy

ShadowMode = Literal["control_copy", "reused_facts"]

_STRUCTURED_RISK_FIELDS = (
    "major_shareholder_reduction",
    "financial_fraud_history",
    "official_investigation_history",
    "major_illegal_history",
    "fund_occupation_history",
    "illegal_guarantee_history",
    "forced_delisting_risk",
    "unlock_risk",
    "pledge_risk",
    "financial_deterioration",
)


@dataclass(frozen=True)
class ResearchCandidateAudit:
    code: str
    board: str
    industry: str
    candidate_components: tuple[tuple[str, float], ...]
    missing_mask: tuple[str, ...]
    coverage_ratio: float
    board_reliability: float
    candidate_score: float | None
    candidate_rank: int
    production_top120: bool
    preselection_status: str
    optimistic_upper_bound: float | None = None
    upper_bound_status: Literal["not_computed"] = "not_computed"
    upper_bound_protected: bool = False
    full_population_scored: bool | None = None

    def __post_init__(self) -> None:
        if not all((self.code, self.board, self.industry, self.preselection_status)):
            raise ValueError("research candidate identity must not be empty")
        if self.candidate_rank < 0:
            raise ValueError("research candidate rank cannot be negative")
        if not 0.0 <= self.coverage_ratio <= 1.0 or not 0.0 <= self.board_reliability <= 1.0:
            raise ValueError("research candidate ratios must be in [0, 1]")
        if self.optimistic_upper_bound is not None or self.upper_bound_status != "not_computed":
            raise ValueError("Research audit must not manufacture an optimistic upper bound")
        if self.upper_bound_protected:
            raise ValueError("Research audit cannot mark upper-bound protection")
        if self.candidate_score is not None:
            _validate_scores(self.candidate_score)
        components = _score_pairs(self.candidate_components, "candidate") if self.candidate_components else ()
        object.__setattr__(self, "candidate_components", components)
        object.__setattr__(self, "missing_mask", tuple(sorted(set(self.missing_mask))))


@dataclass(frozen=True)
class ResearchFreezeCandidateAudit:
    code: str
    components: tuple[tuple[str, float | None], ...]
    component_coverage_ratio: float
    base_score: float
    local_risk_codes: tuple[str, ...]
    local_risk_penalty: float
    local_score: float
    reused_deepseek_facts: bool
    fusion_applied: bool
    deepseek_risk_codes: tuple[str, ...]
    deepseek_risk_penalty: float
    final_score: float
    action: str
    selected: bool
    rank: int
    board_rank: int
    skip_reason: str

    def __post_init__(self) -> None:
        if not all((self.code, self.action, self.skip_reason)):
            raise ValueError("research freeze candidate identity must not be empty")
        if self.rank < 0 or self.board_rank < 0:
            raise ValueError("research freeze candidate ranks cannot be negative")
        if self.selected != (self.rank > 0):
            raise ValueError("research selected identity must match rank")
        if self.fusion_applied and not self.reused_deepseek_facts:
            raise ValueError("research fusion requires reused DeepSeek facts")
        if not 0.0 <= self.component_coverage_ratio <= 1.0:
            raise ValueError("research component coverage must be in [0, 1]")
        _validate_scores(
            self.base_score,
            self.local_risk_penalty,
            self.local_score,
            self.deepseek_risk_penalty,
            self.final_score,
        )
        object.__setattr__(self, "components", _optional_score_pairs(self.components))
        object.__setattr__(self, "local_risk_codes", tuple(sorted(set(self.local_risk_codes))))
        object.__setattr__(self, "deepseek_risk_codes", tuple(sorted(set(self.deepseek_risk_codes))))


@dataclass(frozen=True)
class ResearchFreezeSetAudit:
    freeze_version: str
    candidates: tuple[ResearchFreezeCandidateAudit, ...]

    def __post_init__(self) -> None:
        if not self.freeze_version:
            raise ValueError("research freeze version must not be empty")
        candidates = tuple(sorted(self.candidates, key=lambda item: item.code))
        if len({item.code for item in candidates}) != len(candidates):
            raise ValueError("research freeze candidates must be unique")
        object.__setattr__(self, "candidates", candidates)


@dataclass(frozen=True)
class ResearchRiskFactAudit:
    risk_code: str
    source: str
    observed_at: datetime
    confidence: float
    veto: bool

    def __post_init__(self) -> None:
        if not self.risk_code or not self.source:
            raise ValueError("research risk fact identity must not be empty")
        if self.observed_at.tzinfo is None:
            raise ValueError("research risk fact observed_at must be timezone-aware")
        if not math.isfinite(self.confidence) or not 0.0 <= self.confidence <= 1.0:
            raise ValueError("research risk fact confidence must be in [0, 1]")


@dataclass(frozen=True, slots=True)
class ResearchDecisionAudit:
    """Values observed before fixing the seats, including stocks outside the top six."""

    received_at: datetime
    price: float | None
    amount: float | None
    local_score: float | None
    ranking_score: float | None
    target_probability: float | None
    execution_gate: str | None
    skip_reason: str | None
    downside_probability: float | None = None
    neutral_probability: float | None = None

    def __post_init__(self) -> None:
        if self.received_at.utcoffset() is None:
            raise ValueError("research quote receipt must be timezone-aware")
        for value in (self.price, self.amount, self.local_score, self.ranking_score, self.target_probability):
            if value is not None and (isinstance(value, bool) or not math.isfinite(value)):
                raise ValueError("research decision requires finite numbers")
        _validate_scores(*(score for score in (self.local_score, self.ranking_score) if score is not None))
        if self.target_probability is not None and not 0 <= self.target_probability <= 1:
            raise ValueError("research probability outside [0, 1]")
        if (self.downside_probability is not None or self.neutral_probability is not None) and not ValidReturnProbabilities(
            self.downside_probability, self.neutral_probability, self.target_probability
        ):
            raise ValueError("invalid research return probabilities")
        if self.execution_gate == "" or self.skip_reason == "":
            raise ValueError("empty research decision reason")


@dataclass(frozen=True)
class ResearchPopulationAudit:
    code: str
    board: str
    industry: str
    feature_observed_at: datetime
    quote_source_time: datetime
    quote_source: str
    data_version: str
    is_st: bool
    listing_date: date | None
    is_relisted_first_session: bool | None
    is_delisting_period_first_session: bool | None
    has_delisting_name: bool
    structured_risk_values: tuple[tuple[str, float | None], ...]
    external_risk_facts: tuple[ResearchRiskFactAudit, ...]
    filter_reasons: tuple[str, ...]
    disposition: str
    requested_for_refresh: bool
    decision: ResearchDecisionAudit | None = None

    def __post_init__(self) -> None:
        if not all((self.code, self.board, self.industry, self.quote_source, self.data_version)):
            raise ValueError("research population identity must not be empty")
        if self.feature_observed_at.tzinfo is None or self.quote_source_time.tzinfo is None:
            raise ValueError("research population timestamps must be timezone-aware")
        risks = tuple(self.structured_risk_values)
        if tuple(name for name, _value in risks) != _STRUCTURED_RISK_FIELDS:
            raise ValueError("research population structured risk fields are incomplete")
        if any(value is not None and not math.isfinite(value) for _name, value in risks):
            raise ValueError("research population structured risk values must be finite")
        facts = tuple(sorted(self.external_risk_facts, key=lambda fact: (fact.risk_code, fact.observed_at)))
        reasons = tuple(sorted(set(self.filter_reasons)))
        object.__setattr__(self, "structured_risk_values", risks)
        object.__setattr__(self, "external_risk_facts", facts)
        object.__setattr__(self, "filter_reasons", reasons)


@dataclass(frozen=True)
class ReplayCapture:
    native: ScoredNativeInput
    sequence: int
    discovery_at: datetime
    discovery_version: str
    company: CompanyAdoption | None
    reference_identity: str | None
    market_quotes: tuple[MarketQuote, ...] = ()
    directed_quotes: tuple[MarketQuote, ...] = ()


@dataclass(frozen=True)
class CommittedResearchAudit:
    freeze_version: str
    freeze_hash: str
    input_version: str
    hard_filter_aggregates: tuple[tuple[str, int], ...]
    passed_candidates: tuple[ResearchCandidateAudit, ...]
    production_local: ResearchFreezeSetAudit
    research_shadow: ResearchFreezeSetAudit
    shadow_mode: ShadowMode
    deepseek_request_delta: int = 0
    input_observed_at: datetime | None = None
    point_in_time_population: tuple[ResearchPopulationAudit, ...] = ()
    point_in_time_population_hash: str = ""
    replay_capture: ReplayCapture | None = field(default=None, compare=False, repr=False)
    content_hash: str = field(init=False)

    def __post_init__(self) -> None:
        _validate_audit_identity(self)
        aggregates = _normalized_aggregates(self.hard_filter_aggregates)
        candidates = _normalized_candidates(self.passed_candidates)
        population = _normalized_population(self.point_in_time_population)
        _validate_audit_pairing(self, candidates, population)
        payload = _audit_payload(self, aggregates, candidates, population)
        object.__setattr__(self, "hard_filter_aggregates", aggregates)
        object.__setattr__(self, "passed_candidates", candidates)
        object.__setattr__(self, "point_in_time_population", population)
        object.__setattr__(self, "content_hash", _sha256(payload))


@dataclass(frozen=True)
class HistoricalResearchAudit:
    """Original saved research evidence, with absent evidence explicitly unrecorded."""

    freeze_version: str
    freeze_hash: str
    input_version: str
    hard_filter_aggregates: tuple[tuple[str, int], ...]
    passed_candidates: tuple[ResearchCandidateAudit, ...]
    production_local: ResearchFreezeSetAudit
    research_shadow: ResearchFreezeSetAudit
    shadow_mode: ShadowMode
    deepseek_request_delta: int
    input_observed_at: datetime | None
    point_in_time_population: tuple[ResearchPopulationAudit, ...] | None
    point_in_time_population_hash: str | None
    content_hash: str


def HasCompleteResearchEvidence(audit: CommittedResearchAudit | HistoricalResearchAudit) -> bool:
    """Validate the complete point-in-time population carried by a local audit."""
    return audit.shadow_mode == "control_copy" and HasValidResearchAuditFields(audit)


def HasValidResearchAuditFields(audit: CommittedResearchAudit | HistoricalResearchAudit) -> bool:
    """Validate fields carried by the audit itself, including a hybrid's population reference."""
    if (audit.input_observed_at is None or audit.point_in_time_population is None
        or audit.point_in_time_population_hash is None):
        return False
    try:
        _validate_audit_identity(audit)
        aggregates = _normalized_aggregates(audit.hard_filter_aggregates)
        candidates = _normalized_candidates(audit.passed_candidates)
        population = _normalized_population(audit.point_in_time_population)
        _validate_audit_pairing(audit, candidates, population)
    except ValueError:
        return False
    return aggregates == audit.hard_filter_aggregates and candidates == audit.passed_candidates and population == audit.point_in_time_population


def MatchesResearchAuditParent(
    audit: CommittedResearchAudit | HistoricalResearchAudit,
    parent: HistoricalResearchAudit,
) -> bool:
    """Match a hybrid reference against a decoded and verified local audit."""
    return (
        audit.shadow_mode == "reused_facts"
        and audit.point_in_time_population == ()
        and parent.shadow_mode == "control_copy"
        and bool(parent.point_in_time_population)
        and audit.production_local.freeze_version == parent.freeze_version
        and audit.production_local == parent.production_local
        and audit.input_version == parent.input_version
        and audit.input_observed_at == parent.input_observed_at
        and audit.point_in_time_population_hash == parent.point_in_time_population_hash
        and audit.hard_filter_aggregates == parent.hard_filter_aggregates
        and audit.passed_candidates == parent.passed_candidates
    )


def _validate_audit_identity(audit: CommittedResearchAudit | HistoricalResearchAudit) -> None:
    if not all((audit.freeze_version, audit.freeze_hash, audit.input_version)):
        raise ValueError("committed research audit identity must not be empty")
    if audit.deepseek_request_delta != 0:
        raise ValueError("research audit cannot add DeepSeek requests")
    if audit.input_observed_at is None or audit.input_observed_at.tzinfo is None:
        raise ValueError("research audit input_observed_at must be timezone-aware")
    if audit.point_in_time_population_hash is None or len(audit.point_in_time_population_hash) != 64 or any(
        character not in "0123456789abcdef" for character in audit.point_in_time_population_hash
    ):
        raise ValueError("research population hash is invalid")


def _normalized_aggregates(values: tuple[tuple[str, int], ...]) -> tuple[tuple[str, int], ...]:
    aggregates = tuple(sorted(values))
    if any(not reason or count < 1 for reason, count in aggregates):
        raise ValueError("research hard-filter aggregates must be positive")
    if len({reason for reason, _count in aggregates}) != len(aggregates):
        raise ValueError("research hard-filter aggregates must be unique")
    return aggregates


def _normalized_candidates(
    values: tuple[ResearchCandidateAudit, ...],
) -> tuple[ResearchCandidateAudit, ...]:
    candidates = tuple(sorted(values, key=lambda item: item.code))
    if len({item.code for item in candidates}) != len(candidates):
        raise ValueError("research passed candidates must be unique")
    return candidates


def _normalized_population(
    values: tuple[ResearchPopulationAudit, ...],
) -> tuple[ResearchPopulationAudit, ...]:
    population = tuple(sorted(values, key=lambda item: item.code))
    if len({item.code for item in population}) != len(population):
        raise ValueError("research point-in-time population must be unique")
    return population


def _validate_audit_pairing(
    audit: CommittedResearchAudit | HistoricalResearchAudit,
    candidates: tuple[ResearchCandidateAudit, ...],
    population: tuple[ResearchPopulationAudit, ...],
) -> None:
    passed_codes = {item.code for item in candidates}
    freeze_codes = {
        item.code for freeze_set in (audit.production_local, audit.research_shadow) for item in freeze_set.candidates
    }
    if not freeze_codes.issubset(passed_codes):
        raise ValueError("research freezes must belong to the hard-filter passed population")
    _validate_population_evidence(audit, passed_codes, population)
    if audit.research_shadow.freeze_version != audit.freeze_version:
        raise ValueError("research shadow must match committed freeze identity")
    if audit.shadow_mode == "control_copy" and audit.production_local != audit.research_shadow:
        raise ValueError("research control copy must equal production local")
    if audit.shadow_mode == "reused_facts" and (
        audit.production_local == audit.research_shadow or audit.production_local.freeze_version == audit.freeze_version
    ):
        raise ValueError("reused-facts research shadow requires a distinct production local")


def _validate_population_evidence(
    audit: CommittedResearchAudit | HistoricalResearchAudit,
    passed_codes: set[str],
    population: tuple[ResearchPopulationAudit, ...],
) -> None:
    if audit.shadow_mode == "reused_facts":
        if population:
            raise ValueError("research hybrid audit must reference rather than duplicate population")
        return
    population_codes = {item.code for item in population}
    if not passed_codes.issubset(population_codes):
        raise ValueError("research passed candidates must belong to the point-in-time population")
    if any(item.decision is not None for item in population):
        if any(item.decision is None for item in population):
            raise ValueError("partial research decision population")
        if passed_codes != {item.code for item in population if item.disposition != ScoredDisposition.REJECT.value}:
            raise ValueError("research decisions disagree with the passed population")
    expected_hash = PointInTimePopulationHash(population)
    if audit.shadow_mode == "control_copy" and not population:
        raise ValueError("research local audit requires the complete point-in-time population")
    if population and audit.point_in_time_population_hash != expected_hash:
        raise ValueError("research point-in-time population hash does not match evidence")
    cutoff = audit.input_observed_at
    if cutoff is None or any(
        item.feature_observed_at > cutoff
        or item.quote_source_time > cutoff
        or any(fact.observed_at > cutoff for fact in item.external_risk_facts)
        for item in population
    ):
        raise ValueError("research population contains evidence after input_observed_at")


@dataclass(frozen=True, slots=True)
class _ResearchSeat:
    code: str
    coverage: float
    base_score: float
    risk_codes: tuple[str, ...]
    risk_penalty: float
    board_rank: int


@dataclass(frozen=True, slots=True)
class ResearchAuditInput:
    strategy: Strategy
    production_local: ResearchFreezeSetAudit
    input_version: str
    input_observed_at: datetime
    hard_filter_aggregates: tuple[tuple[str, int], ...]
    passed_candidates: tuple[ResearchCandidateAudit, ...]
    population: tuple[ResearchPopulationAudit, ...]
    seats: tuple[_ResearchSeat, ...]
    replay_capture: ReplayCapture | None = None


def PrepareResearchAuditInput(projection: ScoredLocalProjection) -> ResearchAuditInput:
    seats = tuple(
        _ResearchSeat(
            code=entry.code,
            coverage=round(entry.features.board_supported_weight, 6),
            base_score=entry.score.base_score,
            risk_codes=tuple(fact.risk_code for fact in entry.local_risk_facts),
            risk_penalty=entry.score.local_risk_penalty,
            board_rank=entry.board_rank,
        )
        for entry in projection.local_epoch.entries
    )
    return ResearchAuditInput(
        strategy=projection.local.strategy,
        production_local=_freeze_set(projection.local, {seat.code: seat for seat in seats}, reused_facts=False),
        input_version=projection.native_input.input_version,
        input_observed_at=projection.native_input.evaluated_at,
        hard_filter_aggregates=_hard_filter_aggregates(projection),
        passed_candidates=_candidate_audits(projection),
        population=_population_audits(projection),
        seats=seats,
    )


def BuildCommittedResearchAudit(source: ResearchAuditInput, committed: ScoredFreeze) -> CommittedResearchAudit:
    if committed.strategy is not source.strategy:
        raise ValueError("research audit strategy must match committed freeze")
    if committed.stage == "local" and committed.version != source.production_local.freeze_version:
        raise ValueError("research local audit must match the production local freeze")
    if committed.stage == "hybrid" and committed.parent_version != source.production_local.freeze_version:
        raise ValueError("research hybrid must reference the production local freeze")
    seats = {seat.code: seat for seat in source.seats}
    shadow = _freeze_set(committed, seats, reused_facts=committed.stage == "hybrid")
    return CommittedResearchAudit(
        freeze_version=committed.version,
        freeze_hash=committed.content_hash,
        input_version=source.input_version,
        hard_filter_aggregates=source.hard_filter_aggregates,
        passed_candidates=source.passed_candidates,
        production_local=source.production_local,
        research_shadow=shadow,
        shadow_mode="reused_facts" if committed.stage == "hybrid" else "control_copy",
        input_observed_at=source.input_observed_at,
        point_in_time_population=source.population if committed.stage == "local" else (),
        point_in_time_population_hash=PointInTimePopulationHash(source.population),
        replay_capture=source.replay_capture if committed.stage == "local" else None,
    )


def PrepareResearchAuditFactory(
    projection: ScoredLocalProjection,
    *,
    adoption: Callable[[], CompanyAdoption | None] | None = None,
    reference: Callable[[], str | None] | None = None,
) -> Callable[[ScoredFreeze], CommittedResearchAudit | None]:
    try:
        source = PrepareResearchAuditInput(projection)
        if (
            source.input_observed_at.hour >= 15 and projection.local.preview_context is None
            and projection.discovery_at is not None and projection.discovery_version is not None
        ):
            source = replace(source, replay_capture=ReplayCapture(
                projection.native_input, projection.local.sequence, projection.discovery_at,
                projection.discovery_version, adoption() if adoption else None, reference() if reference else None,
                projection.replay_market_quotes, projection.replay_directed_quotes,
            ))
    except (TypeError, ValueError):
        return _unavailable_audit

    def build(committed: ScoredFreeze) -> CommittedResearchAudit | None:
        try:
            return BuildCommittedResearchAudit(source, committed)
        except (TypeError, ValueError):
            return None

    return build


def _unavailable_audit(_committed: ScoredFreeze) -> None:
    return None


def _hard_filter_aggregates(projection: ScoredLocalProjection) -> tuple[tuple[str, int], ...]:
    counts: Counter[str] = Counter()
    for evaluation in projection.selection.evaluations:
        if evaluation.disposition is ScoredDisposition.REJECT:
            counts.update(
                f"{evaluation.features.quote.board.value}:{reason.code}" for reason in evaluation.filter_reasons
            )
    return tuple(sorted(counts.items()))


def _candidate_audits(projection: ScoredLocalProjection) -> tuple[ResearchCandidateAudit, ...]:
    result: list[ResearchCandidateAudit] = []
    for evaluation in projection.selection.evaluations:
        if evaluation.disposition is ScoredDisposition.REJECT:
            continue
        feature = evaluation.features
        full_population_scored = evaluation.local_score is not None
        result.append(
            ResearchCandidateAudit(
                code=evaluation.code,
                board=feature.quote.board.value,
                industry=feature.quote.industry.strip() or "unknown",
                candidate_components=tuple(evaluation.candidate_components.items()),
                missing_mask=feature.missing_fields,
                coverage_ratio=round(feature.board_supported_weight, 6),
                board_reliability=round(feature.board_data_reliability, 6),
                candidate_score=evaluation.candidate_score,
                candidate_rank=evaluation.candidate_audit_rank,
                production_top120=False,
                full_population_scored=full_population_scored,
                preselection_status=(
                    "full_population_scored"
                    if full_population_scored
                    else evaluation.selection_skip_reason
                    or evaluation.candidate_audit_pruning_reason
                    or "eligible_not_loaded"
                ),
            )
        )
    return tuple(result)


def _population_audits(projection: ScoredLocalProjection) -> tuple[ResearchPopulationAudit, ...]:
    requested_codes = set(projection.native_input.requested_codes)
    signals = dict(projection.model_diagnostics)
    result: list[ResearchPopulationAudit] = []
    for evaluation in projection.selection.evaluations:
        feature = evaluation.features
        quote = feature.quote
        st_reasons = QuoteStReasons(quote)
        signal = signals.get(evaluation.code)
        probability = signal.probability if isinstance(signal, TomorrowProbability) else (
            signal.target_probability if signal is not None else None
        )
        # D25 computes the reference population before local scoring and execution gates.
        ranking_score = evaluation.ranking_score
        if evaluation.local_score is None and isinstance(signal, ModelDiagnostics):
            ranking_score = signal.signal_score
        result.append(
            ResearchPopulationAudit(
                code=evaluation.code,
                board=quote.board.value,
                industry=quote.industry.strip() or "unknown",
                feature_observed_at=feature.observed_at,
                quote_source_time=quote.source_time,
                quote_source=_string_value(quote.source),
                data_version=quote.data_version,
                is_st=IssuerEligibilityReason.HISTORICAL_ST in st_reasons,
                listing_date=quote.listing_date,
                is_relisted_first_session=quote.is_relisted_first_session,
                is_delisting_period_first_session=quote.is_delisting_period_first_session,
                has_delisting_name=IssuerEligibilityReason.HISTORICAL_DELISTING_WARNING in st_reasons,
                structured_risk_values=tuple((name, feature.optional_value(name)) for name in _STRUCTURED_RISK_FIELDS),
                external_risk_facts=tuple(
                    ResearchRiskFactAudit(
                        risk_code=fact.risk_code,
                        source=_string_value(fact.source),
                        observed_at=fact.observed_at,
                        confidence=fact.confidence,
                        veto=fact.veto,
                    )
                    for fact in feature.external_risk_facts
                ),
                filter_reasons=tuple(reason.code for reason in evaluation.filter_reasons),
                disposition=evaluation.disposition.value,
                requested_for_refresh=evaluation.code in requested_codes,
                decision=ResearchDecisionAudit(
                    received_at=quote.received_time,
                    price=quote.price,
                    amount=quote.amount,
                    local_score=evaluation.local_score,
                    ranking_score=ranking_score,
                    target_probability=probability,
                    downside_probability=signal.downside_probability if signal is not None else None,
                    neutral_probability=signal.neutral_probability if signal is not None else None,
                    execution_gate=evaluation.execution_gate_reason or None,
                    skip_reason=evaluation.selection_skip_reason or None,
                ),
            )
        )
    population = tuple(sorted(result, key=lambda item: item.code))
    if {item.code for item in population} != {
        feature.quote.code for feature in projection.native_input.market_features
    }:
        raise ValueError("research population must equal the complete native market input")
    return population


def _freeze_set(
    freeze: ScoredFreeze,
    seats: dict[str, _ResearchSeat],
    *,
    reused_facts: bool,
) -> ResearchFreezeSetAudit:
    candidates: list[ResearchFreezeCandidateAudit] = []
    for item in freeze.items:
        seat = seats[item.code]
        local_codes = seat.risk_codes
        deepseek_codes = tuple(code for code in item.risk_codes if code not in set(local_codes))
        components = dict(item.score_components)
        fusion_applied = reused_facts and components.get("deepseek_score") is not None
        candidates.append(
            ResearchFreezeCandidateAudit(
                code=item.code,
                components=tuple(item.score_components),
                component_coverage_ratio=seat.coverage,
                base_score=seat.base_score,
                local_risk_codes=local_codes,
                local_risk_penalty=seat.risk_penalty,
                local_score=item.local_score,
                reused_deepseek_facts=fusion_applied,
                fusion_applied=fusion_applied,
                deepseek_risk_codes=deepseek_codes,
                deepseek_risk_penalty=components.get("deepseek_risk_penalty") or 0.0,
                final_score=item.final_score,
                action=item.action.value,
                selected=item.selected,
                rank=item.rank,
                board_rank=seat.board_rank,
                skip_reason=item.reason,
            )
        )
    return ResearchFreezeSetAudit(freeze.version, tuple(candidates))


def _audit_payload(
    audit: CommittedResearchAudit,
    aggregates: tuple[tuple[str, int], ...],
    candidates: tuple[ResearchCandidateAudit, ...],
    population: tuple[ResearchPopulationAudit, ...],
) -> bytes:
    payload = {
        "freeze_version": audit.freeze_version,
        "freeze_hash": audit.freeze_hash,
        "input_version": audit.input_version,
        "hard_filter_aggregates": aggregates,
        "passed_candidates": [_candidate_audit_payload(candidate) for candidate in candidates],
        "production_local": _freeze_set_audit_payload(audit.production_local),
        "research_shadow": _freeze_set_audit_payload(audit.research_shadow),
        "shadow_mode": audit.shadow_mode,
        "deepseek_request_delta": audit.deepseek_request_delta,
    }
    payload.update(
            {
                "input_observed_at": (
                    audit.input_observed_at.isoformat() if audit.input_observed_at is not None else None
                ),
                "point_in_time_population": [ProjectResearchPopulationRow(item) for item in population],
                "point_in_time_population_hash": audit.point_in_time_population_hash,
            }
    )
    return json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()


def ProjectResearchPopulationRow(item: ResearchPopulationAudit) -> dict[str, object]:
    """Use the same immutable field set for the population digest and trace codec."""
    payload: dict[str, object] = {
        "code": item.code,
        "board": item.board,
        "industry": item.industry,
        "feature_observed_at": item.feature_observed_at.isoformat(),
        "quote_source_time": item.quote_source_time.isoformat(),
        "quote_source": item.quote_source,
        "data_version": item.data_version,
        "is_st": item.is_st,
        "listing_date": item.listing_date.isoformat() if item.listing_date is not None else None,
        "is_relisted_first_session": item.is_relisted_first_session,
        "is_delisting_period_first_session": item.is_delisting_period_first_session,
        "has_delisting_name": item.has_delisting_name,
        "structured_risk_values": item.structured_risk_values,
        "external_risk_facts": [
            {
                "risk_code": fact.risk_code,
                "source": fact.source,
                "observed_at": fact.observed_at.isoformat(),
                "confidence": fact.confidence,
                "veto": fact.veto,
            }
            for fact in item.external_risk_facts
        ],
        "filter_reasons": item.filter_reasons,
        "disposition": item.disposition,
        "requested_for_refresh": item.requested_for_refresh,
    }
    decision = item.decision
    if decision is not None:
        payload["decision"] = {
            "received_at": decision.received_at.isoformat(),
            "price": _decision_number(decision.price),
            "amount": _decision_number(decision.amount),
            "local_score": _decision_number(decision.local_score),
            "ranking_score": _decision_number(decision.ranking_score),
            "target_probability": _decision_number(decision.target_probability),
            **({
                "downside_probability": _decision_number(decision.downside_probability),
                "neutral_probability": _decision_number(decision.neutral_probability),
            } if decision.downside_probability is not None else {}),
            "execution_gate": decision.execution_gate,
            "skip_reason": decision.skip_reason,
        }
    return payload


def _decision_number(value: float | None) -> float | None:
    # Match the trace reader before hashing, including integer prices, amounts and zeroes.
    return float(value) if value is not None else None


def PointInTimePopulationHash(population: tuple[ResearchPopulationAudit, ...]) -> str:
    payload = [ProjectResearchPopulationRow(item) for item in population]
    return _sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode())


def _string_value(value: object) -> str:
    enum_value = getattr(value, "value", value)
    result = str(enum_value).strip()
    if not result:
        raise ValueError("research population source must not be empty")
    return result


def _candidate_audit_payload(candidate: ResearchCandidateAudit) -> dict[str, object]:
    return {
        **(
            {"full_population_scored": candidate.full_population_scored}
            if candidate.full_population_scored is not None
            else {}
        ),
        "code": candidate.code,
        "board": candidate.board,
        "industry": candidate.industry,
        "candidate_components": candidate.candidate_components,
        "missing_mask": candidate.missing_mask,
        "coverage_ratio": candidate.coverage_ratio,
        "board_reliability": candidate.board_reliability,
        "candidate_score": candidate.candidate_score,
        "candidate_rank": candidate.candidate_rank,
        "production_top120": candidate.production_top120,
        "preselection_status": candidate.preselection_status,
        "optimistic_upper_bound": candidate.optimistic_upper_bound,
        "upper_bound_status": candidate.upper_bound_status,
        "upper_bound_protected": candidate.upper_bound_protected,
    }


def _freeze_set_audit_payload(freeze_set: ResearchFreezeSetAudit) -> dict[str, object]:
    return {
        "freeze_version": freeze_set.freeze_version,
        "candidates": [_freeze_candidate_audit_payload(candidate) for candidate in freeze_set.candidates],
    }


def _freeze_candidate_audit_payload(candidate: ResearchFreezeCandidateAudit) -> dict[str, object]:
    return {
        "code": candidate.code,
        "components": candidate.components,
        "component_coverage_ratio": candidate.component_coverage_ratio,
        "base_score": candidate.base_score,
        "local_risk_codes": candidate.local_risk_codes,
        "local_risk_penalty": candidate.local_risk_penalty,
        "local_score": candidate.local_score,
        "reused_deepseek_facts": candidate.reused_deepseek_facts,
        "fusion_applied": candidate.fusion_applied,
        "deepseek_risk_codes": candidate.deepseek_risk_codes,
        "deepseek_risk_penalty": candidate.deepseek_risk_penalty,
        "final_score": candidate.final_score,
        "action": candidate.action,
        "selected": candidate.selected,
        "rank": candidate.rank,
        "board_rank": candidate.board_rank,
        "skip_reason": candidate.skip_reason,
    }


def _score_pairs(values: tuple[tuple[str, float], ...], label: str) -> tuple[tuple[str, float], ...]:
    normalized = tuple(sorted(values))
    if not normalized or any(
        not name or not math.isfinite(value) or not 0.0 <= value <= 100.0 for name, value in normalized
    ):
        raise ValueError(f"research {label} components are invalid")
    if len({name for name, _value in normalized}) != len(normalized):
        raise ValueError(f"research {label} components must be unique")
    return normalized


def _optional_score_pairs(
    values: tuple[tuple[str, float | None], ...],
) -> tuple[tuple[str, float | None], ...]:
    normalized = tuple(sorted(values))
    if not normalized or any(
        not name or (value is not None and (not math.isfinite(value) or not 0.0 <= value <= 100.0))
        for name, value in normalized
    ):
        raise ValueError("research local components are invalid")
    if len({name for name, _value in normalized}) != len(normalized):
        raise ValueError("research local components must be unique")
    return normalized


def _validate_scores(*values: float) -> None:
    if any(not math.isfinite(value) or not 0.0 <= value <= 100.0 for value in values):
        raise ValueError("research scores must be in [0, 100]")


def _sha256(payload: bytes) -> str:
    return hashlib.sha256(payload).hexdigest()


__all__ = [
    "ProjectResearchPopulationRow",
    "ResearchDecisionAudit",
    "HistoricalResearchAudit",
    "HasCompleteResearchEvidence",
    "HasValidResearchAuditFields",
    "MatchesResearchAuditParent",
    "CommittedResearchAudit",
    "ReplayCapture",
    "ResearchCandidateAudit",
    "ResearchFreezeCandidateAudit",
    "ResearchFreezeSetAudit",
    "ResearchPopulationAudit",
    "ResearchRiskFactAudit",
    "BuildCommittedResearchAudit",
    "PointInTimePopulationHash",
    "PrepareResearchAuditFactory",
    "PrepareResearchAuditInput",
]
