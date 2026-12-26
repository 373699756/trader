"""Explain frozen selection using only recorded contemporaneous inputs."""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from datetime import datetime

from trader.recommendation.domain.market.factors import RoundScore
from trader.recommendation.domain.publication.freeze_identity import FreezeItem
from trader.recommendation.domain.publication.models import ScoredDisposition, Strategy
from trader.recommendation.domain.scoring.profile_identity import ScoringProfileId
from trader.training.application.research_audit import (
    HistoricalResearchAudit,
    ResearchCandidateAudit,
    ResearchPopulationAudit,
)
from trader.training.domain.evaluation.research_registration import ValidateDailyModelRanks, ValidateResearchBoard
from trader.training.domain.evaluation.selection_experiment import FixedBoardSeats


@dataclass(frozen=True, slots=True)
class FrozenCandidateReview:
    observation: ResearchPopulationAudit
    candidate: ResearchCandidateAudit | None
    seat: FreezeItem | None
    stage: str
    tied_for_seat: bool | None


@dataclass(frozen=True)
class FrozenSelectionReview:
    stage_counts: tuple[tuple[str, int], ...]
    rejection_reasons: tuple[tuple[str, int], ...]
    unscored_reasons: tuple[tuple[str, int], ...]
    action_counts: tuple[tuple[str, int], ...]
    missing_pledge: int
    missing_unlock: int
    received_after_close: int | None
    rankable: int | None
    distinct_ranking_values: int | None
    tied_outside: int | None
    issues: tuple[str, ...]
    rows: tuple[FrozenCandidateReview, ...]


@dataclass(frozen=True, slots=True)
class _Ranked:
    code: str
    board: str
    value: float

    @property
    def order(self) -> tuple[float, str]:
        return -self.value, self.code


def _ranking(
    item: ResearchPopulationAudit,
    profile: ScoringProfileId,
    strategy: Strategy,
) -> _Ranked | None:
    decision = item.decision
    if (
        decision is None or decision.local_score is None or decision.execution_gate
        or item.disposition == ScoredDisposition.REJECT.value
    ):
        return None
    ValidateResearchBoard(item.code, item.board)
    probability = decision.target_probability
    if probability is None or decision.local_score != RoundScore(decision.local_score):
        raise ValueError("missing probability or invalid local score")
    if profile == "v1":
        value = decision.local_score
    elif strategy is Strategy.TOMORROW:
        if decision.ranking_score != probability * 100.0:
            raise ValueError("inconsistent probability ranking")
        value = probability
    else:
        score = decision.ranking_score
        if score is None or score != RoundScore(score):
            raise ValueError("invalid D25 percentile")
        value = score
    return _Ranked(item.code, item.board, value)


def _lost_seat(row: _Ranked, selected: tuple[_Ranked, ...]) -> tuple[str, bool]:
    # At the start of a tie, any of its members could go first, subject to the board cap.
    higher = sum(item.board == row.board and item.value > row.value for item in selected)
    tied = higher < 4 and any(item.value == row.value for item in selected)
    if len(selected) == 6 and selected[-1].order < row.order:
        return "below_top_six", tied
    return "board_cap", tied


def _seat_matches(item: ResearchPopulationAudit, seat: FreezeItem) -> bool:
    decision, quote = item.decision, seat.quote
    return (
        decision is not None and quote is not None and decision.price == quote.price
        and decision.amount == quote.amount and decision.local_score == seat.local_score
        and decision.target_probability == seat.target_probability
        and (decision.ranking_score if decision.ranking_score is not None else decision.local_score) == seat.final_score
    )


def ReviewFrozenSelection(
    audit: HistoricalResearchAudit,
    seats: tuple[FreezeItem, ...],
    *,
    profile: ScoringProfileId,
    strategy: Strategy,
    cutoff: datetime,
    include_rows: bool,
) -> FrozenSelectionReview:
    """Count mutually exclusive stages. Never infer a lost rank from a missing score."""
    population = audit.point_in_time_population
    if not population:
        raise ValueError("selection review requires a populated research trace")
    passed = {item.code: item for item in audit.passed_candidates}
    fixed = {seat.code: seat for seat in seats}
    stages: Counter[str] = Counter()
    filtered: Counter[str] = Counter()
    unscored: Counter[str] = Counter()
    issues: set[str] = set()
    recorded = all(item.decision is not None for item in population)
    rows: list[FrozenCandidateReview] = []
    ranked: dict[str, _Ranked] = {}
    late = pledge = unlock = tied_outside = 0
    for item in population:
        candidate = passed.get(item.code)
        if (candidate is None) != (item.disposition == ScoredDisposition.REJECT.value) or (
            candidate is not None and (candidate.board, candidate.industry) != (item.board, item.industry)
        ):
            issues.add("research_candidate_identity_mismatch")
        if candidate is not None:
            risks = dict(item.structured_risk_values)
            pledge += risks["pledge_risk"] is None
            unlock += risks["unlock_risk"] is None
        decision = item.decision
        if decision is None:
            continue
        late += decision.received_at > cutoff
        if decision.received_at < item.quote_source_time:
            issues.add("research_quote_time_mismatch")
        if candidate is not None and candidate.full_population_scored != (decision.local_score is not None):
            issues.add("research_scoring_status_mismatch")
        if item.code in fixed and not _seat_matches(item, fixed[item.code]):
            issues.add("research_seat_decision_mismatch")
        try:
            row = _ranking(item, profile, strategy)
        except ValueError:
            issues.add("research_ranking_input_invalid")
        else:
            if row is not None:
                ranked[row.code] = row

    if late:
        issues.add("quotes_received_after_close")
    if recorded and strategy is Strategy.D25 and profile in ("v2", "v5"):
        try:
            ValidateDailyModelRanks(
                (
                    (cutoff.date(), item.decision.target_probability, item.decision.ranking_score)
                    for item in population if item.decision is not None
                ),
                full_population=True,
            )
        except ValueError:
            issues.add("research_d25_percentile_mismatch")
    if recorded and strategy is Strategy.D25 and profile == "v3" and ranked:
        # V3 ranks raw LambdaRank outputs. Saved probabilities cannot reconstruct them.
        issues.add("research_d25_raw_rank_unavailable")
    selected = FixedBoardSeats(tuple(sorted(ranked.values(), key=lambda row: row.order)), 6, 4)
    if recorded and tuple(row.code for row in selected) != tuple(fixed):
        issues.add("research_seat_order_mismatch")
    verified = recorded and not issues.difference({"quotes_received_after_close", "research_quote_time_mismatch"})
    for item in population:
        candidate = passed.get(item.code)
        seat = fixed.get(item.code)
        decision = item.decision
        tied: bool | None = None
        if candidate is None:
            stage = "rejected"
            filtered.update(item.filter_reasons)
        elif seat is not None:
            stage = "fixed"
        elif candidate.full_population_scored is False:
            stage = "unscored"
            unscored[candidate.preselection_status] += 1
        elif decision is not None and decision.execution_gate:
            stage = "execution_gate"
        elif verified and item.code in ranked:
            stage, tied = _lost_seat(ranked[item.code], selected)
            tied_outside += tied
        elif candidate.full_population_scored:
            stage = "scored_reason_unknown"
        else:
            stage = "scoring_unknown"
        stages[stage] += 1
        if include_rows:
            rows.append(FrozenCandidateReview(item, candidate, seat, stage, tied))

    return FrozenSelectionReview(
        stage_counts=tuple(sorted(stages.items())),
        rejection_reasons=tuple(sorted(filtered.items())),
        unscored_reasons=tuple(sorted(unscored.items())),
        action_counts=tuple(sorted(Counter(seat.action.value for seat in seats).items())),
        missing_pledge=pledge,
        missing_unlock=unlock,
        received_after_close=late if recorded else None,
        rankable=len(ranked) if verified else None,
        distinct_ranking_values=len({row.value for row in ranked.values()}) if verified else None,
        tied_outside=tied_outside if verified else None,
        issues=tuple(sorted(issues)),
        rows=tuple(rows),
    )


__all__ = [
    "FrozenCandidateReview",
    "FrozenSelectionReview",
    "ReviewFrozenSelection",
]
