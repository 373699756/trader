"""Check signal-time feature layouts and population alignment without fitting models."""

from __future__ import annotations

from dataclasses import replace
from datetime import date, timedelta
from math import isfinite, log, log1p

import pytest

from trader.download.domain.history_revision import HistoryTrainingPoint
from trader.recommendation.domain.market.models import Board
from trader.recommendation.domain.outcomes.prediction_target import PredictionTarget
from trader.recommendation.domain.publication.models import Strategy
from trader.recommendation.domain.scoring.profile_identity import SCORING_PROFILE_IDS, ScoringProfileId
from trader.training.domain.evaluation.history_qualification import HistoryCoverage, HistoryDayQualification
from trader.training.domain.evaluation.study_factors import ComputeStudyFactors
from trader.training.domain.evaluation.study_inputs import StudyDay, StudySecurity
from trader.training.domain.evaluation.study_schedule import StudyCandidate
from trader.training.infra.research.study_features import BuildStudyPopulation, StudyPopulation

_DATES = tuple(date(2024, 1, 1) + timedelta(days=i) for i in range(252))
_PRECEDING = _DATES[-62:-1]


def _security(code: str = "600000", *, change: float = 1.0, slope: float = 1.0) -> StudySecurity:
    points = tuple(
        HistoryTrainingPoint(
            day, close, 1000.0 + i, close - 1, close + 2, close - 2, 2000.0 + i,
            raw_open=100.0, raw_high=111.0, raw_low=90.0, raw_close_price=100.0 + change,
            raw_preclose=100.0, raw_amount=1000.0 + i,
        )
        for i, day in enumerate(_DATES) for close in (101.0 + slope * i,)
    )
    return StudySecurity(code, Board.MAIN, points, "capco:C", True, 5.1, 2.8)


def _candidate(profile: ScoringProfileId, strategy: Strategy, *factors: str) -> StudyCandidate:
    algorithm = {"v1": "logistic", "v2": "lightgbm", "v3": "lambdarank", "v5": "tcn"}[profile]
    return StudyCandidate(profile, PredictionTarget(strategy, 500), algorithm, 750, factors)


def _population(
    candidate: StudyCandidate, *rows: StudySecurity, preceding: tuple[date, ...] = _PRECEDING,
) -> StudyPopulation:
    coverage = HistoryCoverage(len(rows), len(rows), sum(row.eligible for row in rows))
    day = StudyDay(_DATES[-1], rows, HistoryDayQualification(_DATES[-1], coverage))
    return BuildStudyPopulation(day, candidate, preceding, lambda: None)


@pytest.mark.parametrize("strategy", (Strategy.TOMORROW, Strategy.D25))
@pytest.mark.parametrize("profile", SCORING_PROFILE_IDS)
def test_signal_features_and_sequence_layout_ignore_future_outcomes(profile: ScoringProfileId, strategy: Strategy) -> None:
    candidate = _candidate(profile, strategy, "close_location")
    security = _security()
    row, = _population(candidate, security).rows
    values = row.features
    assert values is not None and len(values) == candidate.width and all(map(isfinite, values))
    assert (row.local_score is not None) == (profile == "v1")
    unseen = replace(security, tomorrow_return_pct=None, d25_return_pct=None, confirmed_suspended=True)
    blind, = _population(candidate, unseen).rows
    assert (blind.features, blind.local_score) == (values, row.local_score)
    if strategy is Strategy.TOMORROW:
        assert values[:6] == pytest.approx((0.01, log(111 / 90), 11 / 21, log1p(2251), 0.0, 0.0))
        width = 6
    elif profile == "v1":
        assert values[:7] == pytest.approx(tuple(351 / (351 - n) - 1 for n in (1, 3, 5, 20, 60, 120, 250)))
        assert values[8:10] == pytest.approx((0, log(1240.5)))
        width = 10
    else:
        assert values[:5] == pytest.approx((352 / 349 - 1, 352 / 347 - 1, 0, 0, 0))
        if profile == "v2":
            assert values[5:9] == pytest.approx((0, 0, 347 / 232 - 1, 347 / 102 - 1))
        width = 9 if profile == "v2" else 5
    assert values[width] == pytest.approx(1100 / 21)
    if profile == "v5":
        assert len(values) == width + 1 + 360
        assert values[-6:] == pytest.approx((0, 353 / 350 - 1, 349 / 350 - 1, 351 / 350 - 1, log1p(2250), log1p(1250)))
    else:
        assert len(values) == width + 1


@pytest.mark.parametrize(("profile", "strategy", "sessions"), (
    ("v1", Strategy.D25, 252), ("v2", Strategy.D25, 251), ("v3", Strategy.D25, 61),
    ("v5", Strategy.D25, 62), ("v5", Strategy.TOMORROW, 62),
))
def test_short_or_gapped_windows_do_not_shift_anchors(
    profile: ScoringProfileId, strategy: Strategy, sessions: int,
) -> None:
    candidate = _candidate(profile, strategy)
    row = _security()
    exact = replace(row, history=row.history[-sessions:])
    short = replace(row, history=row.history[1 - sessions:])
    gap = replace(row, history=(*row.history[:-12], None, *row.history[-11:]))
    assert _population(candidate, exact).rows[0].features is not None
    assert _population(candidate, short).rows[0].features is None
    assert _population(candidate, gap).rows[0].features is None
    if profile == "v5":
        assert _population(candidate, row, preceding=_DATES[-61:]).rows[0].features is None
        assert _population(candidate, row, preceding=_DATES[-63:-2]).rows[0].features is None


def test_extra_batches_use_eligible_context_then_project_the_retained_positions() -> None:
    hot = _security("600001", change=9, slope=2)
    first = _security("600002", change=-2)
    excluded = replace(_security("600003", change=-9), eligible=False)
    vetoed = replace(_security("600004"), company=(("financial_fraud_history", 1.0),))
    last = _security("600005", change=8, slope=0.5)
    factors = ("industry_member_return_rank", "market_advances", "market_breadth", "market_residual_5d",
               "industry_leader_spread", "relative_strength_5d")
    candidate = _candidate("v2", Strategy.TOMORROW, *factors)
    result = _population(candidate, hot, first, excluded, vetoed, last)
    assert tuple(row.security for row in result.rows) == (first, last)
    assert result.company_vetoes == (vetoed.code,)
    assert result.regime == 1
    eligible = (hot, first, vetoed, last)
    context = ComputeStudyFactors(eligible, factors[1:3])
    retained = ComputeStudyFactors((first, last), (factors[0], *factors[3:]))
    for index, row in enumerate(result.rows):
        assert row.features is not None
        assert row.features[6:] == (retained[index][0], *context[1 + index * 2], *retained[index][1:])
        assert row.features[7:9] == (3, 75)
    assert result.rows[-1].features is not None and result.rows[-1].features[6] == 100
    empty = _population(candidate, hot, excluded, vetoed)
    assert empty.rows == () and empty.company_vetoes == (vetoed.code,)


def test_v5_missing_sequence_does_not_change_other_d25_residuals() -> None:
    primary = _security()
    other = _security("600001", slope=2)
    prior = other.history[-2]
    assert prior is not None
    incomplete = replace(other, history=(*other.history[:-2], replace(prior, qfq_open=None), other.history[-1]))
    candidate = _candidate("v5", Strategy.D25)
    reference = _population(candidate, primary).rows[0].features
    pair = _population(candidate, primary, incomplete).rows
    assert pair[0].features == reference and pair[1].features is None
    assert _population(candidate, primary, other).rows[0].features != reference


@pytest.mark.parametrize("strategy", (Strategy.TOMORROW, Strategy.D25))
def test_local_industry_ranks_use_the_same_pre_heat_strength_as_model_features(strategy: Strategy) -> None:
    first = _security("600001", change=1)
    hot = _security("600002", change=9)
    second = replace(_security("600003", change=3), industry="other")
    candidate = replace(_candidate("v1", strategy, "industry_strength"), local_rule="with_industry")
    # Industry C averages 5% before heat, but only 1% after it. The other industry is at 3%.
    rows = _population(candidate, first, hot, second).rows
    assert tuple(row.security for row in rows) == (first, second)
    assert tuple(row.features[-1] for row in rows if row.features) == (100, 0)
    standalone = _population(replace(candidate, factors=()), first, hot, second).rows
    assert tuple(row.local_score for row in standalone) == tuple(row.local_score for row in rows)
    momentum = 60 if strategy is Strategy.TOMORROW else 75
    assert tuple(row.local_score for row in rows) == pytest.approx((
        0.8 * momentum / 2 + 20 - 5, 0.8 * (100 - momentum / 2) - 5,
    ))


@pytest.mark.parametrize(("strategy", "momentum"), ((Strategy.TOMORROW, 60.0), (Strategy.D25, 75.0)))
def test_local_proxy_ranks_after_heat_and_charges_volatility_once(strategy: Strategy, momentum: float) -> None:
    fast = _security("600001", change=-1, slope=2)
    slow = _security("600002", change=3, slope=0.5)
    hot = _security("600003", change=10, slope=3)
    candidate = _candidate("v1", strategy)

    def scores(rule: str) -> tuple[float | None, ...]:
        result = _population(replace(candidate, local_rule=rule), fast, hot, slow)
        return tuple(row.local_score for row in result.rows)

    assert scores("full") == (momentum - 10, 100 - momentum)
    assert scores("no_risk") == (momentum, 100 - momentum)
    assert scores("equal") == (56.67, 33.33)


def test_missing_inputs_stay_missing_for_the_affected_head_only() -> None:
    row = _security()
    signal = row.history[-1]
    assert signal is not None
    intraday = replace(row, history=(signal,))
    tomorrow = _candidate("v1", Strategy.TOMORROW)
    partial, = _population(tomorrow, intraday).rows
    assert partial.features is not None and partial.local_score is None
    assert _population(replace(tomorrow, factors=("return_5d",)), intraday).rows[0].features is None
    missing_raw = replace(row, history=(*row.history[:-1], replace(signal, raw_volume=None)))
    assert _population(tomorrow, missing_raw).rows[0].features is None
    missing_qfq = replace(row, history=(*row.history[:-1], replace(signal, qfq_amount=0.0)))
    missing_industry = replace(row, industry=None)
    for profile in SCORING_PROFILE_IDS:
        d25 = _candidate(profile, Strategy.D25)
        assert _population(d25, missing_raw).rows[0].features is not None
        for unavailable in (missing_qfq, missing_industry):
            assert _population(d25, unavailable).rows[0].features is None
            assert _population(_candidate(profile, Strategy.TOMORROW), unavailable).rows[0].features is not None
