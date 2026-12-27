"""Explain frozen selection using only recorded contemporaneous inputs."""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable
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
class QuoteTiming:
    """Source and receipt clocks for one set of quotes, measured against its own input cut."""

    source_before_close: int
    source_at_close: int
    source_after_close: int
    receipt_unknown: int
    received_after_close: int | None
    close_source_received_late: int | None
    received_before_source: int | None
    received_after_input: int | None
    first_receipt: datetime | None
    last_receipt: datetime | None


def SummarizeQuoteTiming(
    quotes: Iterable[tuple[datetime, datetime | None]], *, cutoff: datetime, input_at: datetime,
) -> QuoteTiming:
    """Never substitute an observation or a formal commit for a missing receipt."""
    before = at_close = after = unknown = late = late_close = reversed_clock = after_input = 0
    first: datetime | None = None
    last: datetime | None = None
    for source, received in quotes:
        before += source < cutoff
        at_close += source == cutoff
        after += source > cutoff
        if received is None:
            unknown += 1
            continue
        late += received > cutoff
        late_close += source == cutoff and received > cutoff
        reversed_clock += received < source
        after_input += received > input_at
        if first is None or received < first:
            first = received
        if last is None or received > last:
            last = received
    return QuoteTiming(
        source_before_close=before,
        source_at_close=at_close,
        source_after_close=after,
        receipt_unknown=unknown,
        received_after_close=None if unknown else late,
        close_source_received_late=None if unknown else late_close,
        received_before_source=None if unknown else reversed_clock,
        received_after_input=None if unknown else after_input,
        first_receipt=first,
        last_receipt=last,
    )


@dataclass(frozen=True, slots=True)
class FrozenCandidateReview:
    observation: ResearchPopulationAudit
    candidate: ResearchCandidateAudit | None
    seat: FreezeItem | None
    stage: str
    tied_for_seat: bool | None
    rank_before_board: int | None


@dataclass(frozen=True)
class FrozenSelectionReview:
    stage_counts: tuple[tuple[str, int], ...]
    rejection_reasons: tuple[tuple[str, int], ...]
    unscored_reasons: tuple[tuple[str, int], ...]
    action_counts: tuple[tuple[str, int], ...]
    missing_pledge: int
    missing_unlock: int
    selected_quotes: QuoteTiming
    unselected_quotes: QuoteTiming
    rankable: int | None
    distinct_ranking_values: int | None
    tied_outside: int | None
    issues: tuple[str, ...]
    rows: tuple[FrozenCandidateReview, ...]

    @property
    def received_after_close(self) -> int | None:
        selected = self.selected_quotes.received_after_close
        unselected = self.unselected_quotes.received_after_close
        return None if selected is None or unselected is None else selected + unselected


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
    reproduced_d25_ranking: bool = False,
) -> FrozenSelectionReview:
    """Count mutually exclusive stages. Never infer a lost rank from a missing score."""
    population = audit.point_in_time_population
    if not population or audit.input_observed_at is None:
        raise ValueError("selection review requires a populated research trace")
    passed = {item.code: item for item in audit.passed_candidates}
    fixed = {seat.code: seat for seat in seats}
    selected_quotes, unselected_quotes = (
        SummarizeQuoteTiming(
            (
                (item.quote_source_time, item.decision.received_at if item.decision else None)
                for item in population if (item.code in fixed) == selected
            ),
            cutoff=cutoff,
            input_at=audit.input_observed_at,
        )
        for selected in (True, False)
    )
    stages: Counter[str] = Counter()
    filtered: Counter[str] = Counter()
    unscored: Counter[str] = Counter()
    issues: set[str] = set()
    recorded = all(item.decision is not None for item in population)
    rows: list[FrozenCandidateReview] = []
    ranked: dict[str, _Ranked] = {}
    pledge = unlock = tied_outside = 0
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

    if selected_quotes.received_before_source or unselected_quotes.received_before_source:
        issues.add("research_quote_time_mismatch")
    if selected_quotes.received_after_input or unselected_quotes.received_after_input:
        issues.add("quotes_received_after_input")
    if selected_quotes.received_after_close or unselected_quotes.received_after_close:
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
    if recorded and strategy is Strategy.D25 and profile == "v3" and ranked and not reproduced_d25_ranking:
        # V3 ranks raw LambdaRank outputs. Saved probabilities cannot reconstruct them.
        issues.add("research_d25_raw_rank_unavailable")
    ordered = tuple(sorted(ranked.values(), key=lambda row: row.order))
    selected = FixedBoardSeats(ordered, 6, 4)
    if recorded and tuple(row.code for row in selected) != tuple(fixed):
        issues.add("research_seat_order_mismatch")
    timing_issues = {"quotes_received_after_close", "quotes_received_after_input", "research_quote_time_mismatch"}
    verified = recorded and not issues.difference(timing_issues)
    ranks = {row.code: index for index, row in enumerate(ordered, 1)} if verified and include_rows else {}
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
            rows.append(FrozenCandidateReview(item, candidate, seat, stage, tied, ranks.get(item.code)))

    return FrozenSelectionReview(
        stage_counts=tuple(sorted(stages.items())),
        rejection_reasons=tuple(sorted(filtered.items())),
        unscored_reasons=tuple(sorted(unscored.items())),
        action_counts=tuple(sorted(Counter(seat.action.value for seat in seats).items())),
        missing_pledge=pledge,
        missing_unlock=unlock,
        selected_quotes=selected_quotes,
        unselected_quotes=unselected_quotes,
        rankable=len(ranked) if verified else None,
        distinct_ranking_values=len({row.value for row in ranked.values()}) if verified else None,
        tied_outside=tied_outside if verified else None,
        issues=tuple(sorted(issues)),
        rows=tuple(rows),
    )


__all__ = [
    "FrozenCandidateReview",
    "FrozenSelectionReview",
    "QuoteTiming",
    "ReviewFrozenSelection",
    "SummarizeQuoteTiming",
]
