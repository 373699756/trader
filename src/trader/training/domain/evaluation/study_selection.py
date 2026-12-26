"""Rerank an in-memory daily population without admitting outcome fields into selection."""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from datetime import date
from math import fsum, isfinite, log, log2
from statistics import fmean

from trader.download.domain.company_events import CompanyRiskType
from trader.recommendation.domain.market.factors import AverageRankPercentiles, RoundScore
from trader.recommendation.domain.market.models import Board
from trader.recommendation.domain.outcomes.prediction_target import PredictionTarget
from trader.recommendation.domain.publication.models import Strategy
from trader.training.domain.evaluation.baseline import PopulationSpearman
from trader.training.domain.evaluation.frozen_baseline import BASELINE_SEATS
from trader.training.domain.evaluation.probability_errors import MeasureProbabilityErrors
from trader.training.domain.evaluation.study_inputs import StudyDay, StudyHeatPasses
from trader.training.domain.evaluation.study_schedule import StudyCandidate


@dataclass(frozen=True, slots=True)
class StudyCount:
    count: int
    hits: int
    pending: int

    @property
    def mature(self) -> int:
        return self.count - self.pending


def CountLabels(labels: tuple[bool | None, ...]) -> StudyCount:
    return StudyCount(len(labels), labels.count(True), labels.count(None))


def SumCounts(parts: tuple[StudyCount, ...]) -> StudyCount:
    return StudyCount(sum(p.count for p in parts), sum(p.hits for p in parts), sum(p.pending for p in parts))


@dataclass(frozen=True, slots=True)
class CompanyExclusions:
    """Count a security once, even when several distinct risk reasons apply."""

    total: StudyCount
    by_reason: tuple[tuple[CompanyRiskType, StudyCount], ...]


def MeasureCompanyExclusions(day: StudyDay, target: PredictionTarget) -> CompanyExclusions | None:
    if day.qualification.company_hash is None:
        return None
    excluded = tuple((row.company_exclusions, row.hit(target)) for row in day.rows if row.company_exclusions)
    if not excluded and not any(row.eligible and row.announcements_visible for row in day.rows):
        return None
    reasons = sorted({reason for risks, _ in excluded for reason in risks})
    return CompanyExclusions(
        CountLabels(tuple(hit for _, hit in excluded)),
        tuple((reason, CountLabels(tuple(hit for risks, hit in excluded if reason in risks))) for reason in reasons),
    )


@dataclass(frozen=True, slots=True)
class HeatDay:
    trade_date: date
    before: StudyCount
    rejected: StudyCount
    retained: StudyCount
    missing_change: int
    missing_structure: int
    company_exclusions: CompanyExclusions | None


def ObserveHeat(day: StudyDay, target: PredictionTarget, group: str) -> HeatDay:
    rows = tuple(row for row in day.rows if row.eligible)
    kept: list[bool | None] = []
    rejected: list[bool | None] = []
    missing_change = missing_structure = 0
    for row in rows:
        change = row.change_pct
        if change is None:
            missing_change += 1
            continue
        if group == "F" and not StudyHeatPasses(row, "B"):
            point = row.history[-1]
            if (point is None or not point.raw_high or not point.raw_low or not point.raw_close_price
                    or point.raw_high <= point.raw_low or not point.raw_low <= point.raw_close_price <= point.raw_high):
                missing_structure += 1
        (kept if StudyHeatPasses(row, group) else rejected).append(row.hit(target))
    return HeatDay(
        day.trade_date, CountLabels(tuple(row.hit(target) for row in rows)), CountLabels(tuple(rejected)),
        CountLabels(tuple(kept)), missing_change, missing_structure, MeasureCompanyExclusions(day, target),
    )


@dataclass(frozen=True, slots=True)
class StudySignal:
    code: str
    board: Board
    industry: str | None
    raw: float
    probability: float
    local_score: float | None


@dataclass(frozen=True, slots=True)
class StudyRealization:
    code: str
    hit: bool | None
    return_pct: float | None
    resumed: bool = False
    resumed_after_inferred: bool = False


@dataclass(frozen=True, slots=True)
class StudyForecast:
    trade_date: date
    regime: int
    signals: tuple[StudySignal, ...]
    outcomes: tuple[StudyRealization, ...]
    eligible: tuple[str, ...]
    model_population: tuple[tuple[str, Board, str | None], ...]
    missing_factors: tuple[str, ...]
    company_vetoes: tuple[str, ...]
    weak_structure: tuple[str, ...] = ()
    company_exclusions: CompanyExclusions | None = None
    valuation_restored: tuple[str, ...] = ()
    pre_filter_signals: tuple[StudySignal, ...] | None = None


@dataclass(frozen=True, slots=True)
class StudyRanking:
    ordered: tuple[str, ...]
    selected: tuple[str, ...]
    board_exclusions: tuple[str, ...]
    rank_exclusions: tuple[str, ...]


def _selection_scores(
    candidate: StudyCandidate, signals: tuple[StudySignal, ...],
) -> tuple[tuple[StudySignal, float], ...]:
    if len({item.code for item in signals}) != len(signals):
        raise ValueError("duplicate_study_signal")
    d25 = candidate.target.strategy is Strategy.D25
    local = candidate.profile == "v1" and candidate.local_rule != "probability"
    valid = tuple(item for item in signals if (
        item.board in (Board.MAIN, Board.CHINEXT, Board.STAR)
        and isfinite(item.probability) and 0 <= item.probability <= 1
        and (not d25 or candidate.profile != "v3" or isfinite(item.raw))
        and (not local or item.local_score is not None and isfinite(item.local_score))
    ))
    if local:
        scores = tuple(item.local_score for item in valid if item.local_score is not None)
    elif d25:
        values = tuple(item.raw if candidate.profile == "v3" else item.probability for item in valid)
        scores = tuple(RoundScore(value) for value in AverageRankPercentiles(values, scale=100))
    else:
        scores = tuple(item.probability for item in valid)
    return tuple(zip(valid, scores, strict=True))


def RankStudySignals(candidate: StudyCandidate, signals: tuple[StudySignal, ...]) -> StudyRanking:
    scored = _selection_scores(candidate, signals)
    ranked = tuple(item for item, _ in sorted(scored, key=lambda pair: (-pair[1], pair[0].code)))
    return SelectStudySeats(tuple((item.code, item.board) for item in ranked))


def SelectStudySeats(ordered: tuple[tuple[str, Board], ...]) -> StudyRanking:
    if len({code for code, _ in ordered}) != len(ordered) or any(board is Board.UNSUPPORTED for _, board in ordered):
        raise ValueError("study_eligible_population_invalid")
    boards: Counter[Board] = Counter()
    selected: list[str] = []
    capped: list[str] = []
    lower: list[str] = []
    for code, board in ordered:
        if len(selected) == BASELINE_SEATS:
            lower.append(code)
        elif boards[board] >= 4:
            capped.append(code)
        else:
            boards[board] += 1
            selected.append(code)
    return StudyRanking(tuple(code for code, _ in ordered), tuple(selected), tuple(capped), tuple(lower))


@dataclass(frozen=True, slots=True)
class StudyCoverageGroup:
    group: str
    population: StudyCount
    scored: int
    selected: StudyCount
    priced: int
    losses: int
    entrants: int | None
    replaced: int | None


@dataclass(frozen=True, slots=True)
class SelectionDay:
    trade_date: date
    regime: int
    selected: StudyCount
    first_hit: int | None
    top_three_hits: int | None
    severe_losses: int
    priced: int
    mean_return_pct: float | None
    benchmark_pct: float | None
    net_excess_pct: tuple[float, ...]
    missing_features: StudyCount
    company_vetoes: StudyCount
    model_unavailable: StudyCount
    board_limited: StudyCount
    lower_rank: StudyCount
    entrants: StudyCount | None
    replaced: StudyCount | None
    common_hits: int | None
    common_control_hits: int | None
    rank_ic: float | None
    ndcg: float | None
    recall20: float | None
    recall50: float | None
    turnover: float | None
    seat_probability: float | None
    action_limited: StudyCount | None = None
    company_exclusions: CompanyExclusions | None = None
    common_rows: int | None = None
    coverage_groups: tuple[StudyCoverageGroup, ...] = ()


def EvaluateStudyDay(
    candidate: StudyCandidate, day: StudyForecast, ranking: StudyRanking,
    previous: frozenset[str] | None, costs: tuple[float, ...],
    control: StudyForecast | None, control_candidate: StudyCandidate,
) -> SelectionDay:
    results = {item.code: item for item in day.outcomes}
    if (
        len(results) != len(day.outcomes) or len(results) != len(day.eligible) or set(results) != set(day.eligible)
        or any(
            item.hit is not None and type(item.hit) is not bool
            or item.return_pct is not None and (item.hit is None or not isfinite(item.return_pct))
            for item in day.outcomes
        )
    ):
        raise ValueError("study_outcome_population_mismatch")
    population = {code: (board, industry) for code, board, industry in day.model_population}
    missing = set(day.missing_factors)
    vetoes = set(day.company_vetoes)
    if (
        len(population) != len(day.model_population) or not population.keys() <= results.keys()
        or len(missing) != len(day.missing_factors) or not missing <= population.keys()
        or len(vetoes) != len(day.company_vetoes) or not vetoes <= results.keys() - population.keys()
        or any(
            item.code in missing or population.get(item.code) != (item.board, item.industry) for item in day.signals
        )
    ):
        raise ValueError("study_signal_population_mismatch")
    selected_scores = {item.code: value for item, value in _selection_scores(candidate, day.signals)}
    if set(ranking.ordered) != selected_scores.keys():
        raise ValueError("study_ranking_population_mismatch")

    def count(codes: tuple[str, ...]) -> StudyCount:
        return CountLabels(tuple(results[code].hit for code in codes))

    selected = ranking.selected
    labels = count(selected)
    prices = tuple(results[code].return_pct for code in selected)
    observed = tuple(value for value in prices if value is not None)
    eligible = tuple(item.return_pct for item in day.outcomes if item.return_pct is not None)
    benchmark = fmean(eligible) if eligible and len(eligible) == len(results) else None
    net = tuple(
        fsum(value - benchmark - cost * 100 for value in observed) / BASELINE_SEATS for cost in costs
    ) if benchmark is not None and len(observed) == len(selected) else ()
    scores = {item.code: item.probability for item in day.signals if item.code in selected_scores}
    entrants = replaced = None
    original: tuple[str, ...] = ()
    common_rows = common_hits = common_control_hits = None
    if control is not None:
        if (day.trade_date != control.trade_date or day.outcomes != control.outcomes
                or day.company_exclusions != control.company_exclusions):
            raise ValueError("study_paired_input_mismatch")
        reference = RankStudySignals(control_candidate, control.signals)
        original = reference.selected
        entrants = count(tuple(code for code in selected if code not in original))
        replaced = count(tuple(code for code in original if code not in selected))
        common = scores.keys() & set(reference.ordered)
        common_rows = len(common)
        if common:
            new_seats = RankStudySignals(candidate, tuple(item for item in day.signals if item.code in common)).selected
            old_seats = RankStudySignals(control_candidate, tuple(item for item in control.signals if item.code in common)).selected
            if not count(new_seats).pending and not count(old_seats).pending:
                common_hits, common_control_hits = count(new_seats).hits, count(old_seats).hits
    ranked = ranking.ordered
    rank_ic = ndcg = recall20 = recall50 = None
    if ranked and all(results[code].hit is not None for code in ranked):
        ideal = min(BASELINE_SEATS, sum(results[code].hit is True for code in ranked))
        if ideal:
            ndcg = fsum(
                (results[code].hit is True) / log2(index + 2) for index, code in enumerate(ranked[:BASELINE_SEATS])
            ) / fsum(1 / log2(index + 2) for index in range(ideal))
        # Only selection breaks ties by security code. The statistical ranking uses
        # average ranks for the actual local score, probability or D25 percentile.
        rank_ic = PopulationSpearman(tuple(
            (selected_scores[code], float(results[code].hit is True)) for code in ranked
        ))
    if len(eligible) == len(results):
        oracle = sorted(day.outcomes, key=lambda item: (-(item.return_pct or 0), item.code))
        covered = set(ranked)
        if len(oracle) >= 20:
            recall20 = sum(item.code in covered for item in oracle[:20]) / 20
        if len(oracle) >= 50:
            recall50 = sum(item.code in covered for item in oracle[:50]) / 50
    absent = tuple(code for code, _, _ in day.model_population if code not in scores and code not in missing)
    groups = []
    for name, members in (
        ("first_trade_after_suspension", tuple(item.code for item in day.outcomes if item.resumed)),
        ("first_trade_after_inferred_suspension", tuple(item.code for item in day.outcomes if item.resumed_after_inferred)),
        ("valuation_restored", day.valuation_restored),
        ("newly_scored", tuple(code for code in ranking.ordered if code not in common) if control is not None else ()),
    ):
        if not members:
            continue
        codes = frozenset(members)
        if len(codes) != len(members) or not codes <= results.keys():
            raise ValueError("study_coverage_group_invalid")
        seats = tuple(code for code in selected if code in codes)
        returns = tuple(value for code in seats if (value := results[code].return_pct) is not None)
        groups.append(StudyCoverageGroup(
            name, count(members), len(codes.intersection(scores)), count(seats), len(returns),
            sum(value < 0 for value in returns),
            len(set(seats).difference(original)) if control is not None else None,
            len(codes.intersection(original).difference(selected)) if control is not None else None,
        ))
    return SelectionDay(
        day.trade_date, day.regime, labels, None if labels.pending else count(selected[:1]).hits,
        None if labels.pending else count(selected[:3]).hits, sum(value <= -5 for value in observed), len(observed),
        fmean(observed) if observed else None, benchmark, net, count(day.missing_factors), count(day.company_vetoes),
        count(absent), count(ranking.board_exclusions), count(ranking.rank_exclusions), entrants, replaced,
        common_hits, common_control_hits, rank_ic, ndcg, recall20, recall50,
        len(set(selected) - previous) / BASELINE_SEATS if previous is not None else None,
        fmean(scores[code] for code in selected) if selected else None,
        count(tuple(code for code in selected if code in day.weak_structure)) if candidate.group == "E" else None,
        company_exclusions=day.company_exclusions,
        common_rows=common_rows,
        coverage_groups=tuple(groups),
    )


@dataclass(frozen=True, slots=True)
class ProbabilityDiagnostics:
    count: int
    brier: float | None
    log_loss: float | None
    ece: float | None
    prevalence_brier: float | None
    high_count: int
    high_hit_rate: float | None
    unique_probabilities: int


def StudyProbabilityMetrics(observations: tuple[tuple[float, float, float], ...]) -> ProbabilityDiagnostics:
    """Each evaluated label is paired with its own fold's pre-evaluation prevalence."""
    if any(not 0 <= prior <= 1 for _, _, prior in observations):
        raise ValueError("study_training_prevalence_invalid")
    pairs = tuple((probability, label) for probability, label, _ in observations)
    errors = MeasureProbabilityErrors(pairs)
    high = tuple(label for probability, label in pairs if probability >= 0.5)
    loss = fmean(-log(max(1e-15, p if label else 1 - p)) for p, label in pairs) if pairs else None
    return ProbabilityDiagnostics(
        len(pairs), errors.brier, loss, errors.ece,
        fmean((label - prior) ** 2 for _, label, prior in observations) if pairs else None,
        len(high), fmean(high) if high else None, len({p for p, _ in pairs}),
    )
