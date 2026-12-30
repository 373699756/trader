"""Check signal-time feature layouts and population alignment without fitting models."""

from __future__ import annotations

from dataclasses import replace
from datetime import date, timedelta
from math import isfinite, log, log1p
from struct import pack
from unittest.mock import Mock

import pytest

from trader.download.domain.history_revision import HistoryTrainingPoint
from trader.recommendation.domain.market.history_alignment import AlignedMarketSession
from trader.recommendation.domain.market.models import Board
from trader.recommendation.domain.outcomes.prediction_target import PredictionTarget
from trader.recommendation.domain.publication.models import Strategy
from trader.recommendation.domain.scoring.profile_identity import SCORING_PROFILE_IDS, ScoringProfileId
from trader.training.domain.evaluation.history_qualification import HistoryCoverage, HistoryDayQualification
from trader.training.domain.evaluation.study_factors import ComputeStudyFactors
from trader.training.domain.evaluation.study_inputs import StudyDay, StudySecurity
from trader.training.domain.evaluation.study_schedule import StudyCandidate
from trader.training.infra.research import study_features
from trader.training.infra.research.study_features import BuildStudyPopulation, StudyFitLookback, StudyPopulation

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


@pytest.mark.parametrize("case", ("consecutive", "skipped", "absent", "revised", "missing", "invalid", "estimated", "suspended"))
def test_rank_cache_verifies_the_complete_overlap_before_reuse(case: str, monkeypatch: pytest.MonkeyPatch) -> None:
    stock = _security()
    candidate = _candidate("v1", Strategy.D25)
    cache = study_features.StudyRankCache()
    last = stock.history[-1]
    assert last is not None
    steps = 2 if case == "skipped" else 1
    tail = tuple(replace(last, trade_date=last.trade_date + timedelta(days=i + 1)) for i in range(steps))
    history = list(stock.history[steps:] + tail)
    prior = history[-3]
    assert prior is not None
    valuations: tuple[tuple[int, AlignedMarketSession], ...] = ()
    if case == "revised":
        history[-3] = replace(prior, qfq_close_price=319.0)
    elif case in ("missing", "invalid", "estimated", "suspended"):
        history[-3] = replace(prior, qfq_amount=None) if case == "invalid" else None
        if case in ("estimated", "suspended"):
            valuation = AlignedMarketSession(
                prior.trade_date, 320, 0, 320, 320, 320, 0, "estimated" if case == "estimated" else "suspended",
            )
            valuations = ((len(history) - 3, valuation),)
    row = replace(stock, history=tuple(history), valuations=valuations)
    expected = study_features._d25_features((row,), candidate, lambda: None)
    cache.advance()
    study_features._d25_features((stock,), candidate, lambda: None, cache)
    if case == "absent":
        cache.advance()
    cache.advance()
    project = Mock(wraps=study_features.LearnedRankDailyPoint)
    monkeypatch.setattr(study_features, "LearnedRankDailyPoint", project)
    actual = study_features._d25_features((row,), candidate, lambda: None, cache)
    if case in ("invalid", "missing"):
        assert actual == expected == {}
    else:
        assert pack("10d", *actual[row.code]) == pack("10d", *expected[row.code])
        assert project.call_count == (1 if case == "consecutive" else 251)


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
        assert values[:4] == pytest.approx((352 / 349 - 1, 352 / 347 - 1, 0, 0))
        if profile == "v2":
            assert values[4:6] == pytest.approx((347 / 332 - 1, 347 / 317 - 1))
            width = 6
        else:
            assert values[4] == pytest.approx(0)
            width = 5
    assert values[width] == pytest.approx(1100 / 21)
    if profile == "v5":
        assert len(values) == width + 1 + 360
        assert values[-6:] == pytest.approx((0, 353 / 350 - 1, 349 / 350 - 1, 351 / 350 - 1, log1p(2250), log1p(1250)))
    else:
        assert len(values) == width + 1


@pytest.mark.parametrize(("profile", "strategy", "sessions"), (
    ("v1", Strategy.D25, 252), ("v2", Strategy.D25, 37), ("v3", Strategy.D25, 62),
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


def test_configured_v2_history_uses_the_same_prior_minimum_and_momentum_anchors() -> None:
    candidate = replace(_candidate("v2", Strategy.D25), v2_history_sessions=31)
    assert study_features.StudyFitLookback(candidate) == 31
    row = _security()
    exact = replace(row, history=row.history[-32:])
    values = _population(candidate, exact).rows[0].features
    assert values is not None and len(values) == candidate.width == 6
    assert values[4:] == pytest.approx((347 / 332 - 1, 347 / 322 - 1))
    assert _population(candidate, replace(row, history=row.history[-31:])).rows[0].features is None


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


@pytest.mark.parametrize(("profile", "sessions", "delta"), (
    ("v2", 36, (593 / 533 - 347 / 317) / 2),
    ("v3", 61, (593 / 483 - 347 / 292) / 2),
))
def test_d25_prior_window_removes_a_short_peer_before_residuals_regardless_of_label(
    profile: ScoringProfileId, sessions: int, delta: float,
) -> None:
    candidate = _candidate(profile, Strategy.D25)
    dates = _DATES[-sessions - 1:]
    primary, peer = _security(), _security("600001", slope=2)
    primary = replace(primary, history=primary.history[-len(dates):])
    short = replace(peer, history=(None, *peer.history[-sessions:]), listed_sessions=sessions, d25_return_pct=None)
    rows = _population(candidate, primary, short).rows
    assert rows[0].features is not None and rows[1].features is None and rows[1].short_listing
    assert rows[0].features == _population(candidate, primary).rows[0].features
    assert rows[0].features != _population(candidate, primary, peer).rows[0].features
    assert study_features.CompareD25HistoryWindows(rows, candidate, dates[1:], lambda: None) is None
    audit = study_features.CompareD25HistoryWindows(rows, candidate, dates, lambda: None)
    assert audit is not None and audit.common_rows == 1 and audit.required_prior == sessions
    assert audit.removed_short_listing == 1 and audit.removed_gaps == 0
    assert audit.removed_pending == 1 and audit.removed_hits == 0
    # Equal amounts, board and industry leave half the longest momentum spread on the surviving stock.
    assert audit.residual_changed == 1 and audit.max_residual_delta == pytest.approx(delta)
    if profile == "v2":
        assert audit.market_changed == 1 and audit.max_market_delta == pytest.approx(delta)
    else:
        assert audit.market_changed is audit.max_market_delta is None
    labeled = _population(candidate, primary, replace(short, d25_return_pct=5.0)).rows
    assert study_features.CompareD25HistoryWindows(labeled, candidate, dates, lambda: None) == replace(
        audit, removed_pending=0, removed_hits=1,
    )


def test_d25_prior_window_distinguishes_a_missing_first_day_from_an_aligned_valuation() -> None:
    candidate = _candidate("v2", Strategy.D25)
    primary, peer = _security(), _security("600001", slope=2)
    peer = replace(peer, history=peer.history[-37:])
    gap = replace(peer, history=(None, *peer.history[1:]), listed_sessions=len(_DATES))
    rows = _population(candidate, primary, gap).rows
    audit = study_features.CompareD25HistoryWindows(rows, candidate, _DATES, lambda: None)
    assert audit is not None and audit.removed_gaps == 1 and audit.removed_short_listing == 0
    for invalid in (HistoryTrainingPoint(_DATES[-37], None, 1000), HistoryTrainingPoint(_DATES[-37], 101, None)):
        broken = replace(gap, history=(invalid, *gap.history[1:]))
        partial = _population(candidate, primary, broken).rows
        assert study_features.CompareD25HistoryWindows(partial, candidate, _DATES, lambda: None) == audit
    empty = study_features.CompareD25HistoryWindows(_population(candidate, gap).rows, candidate, _DATES, lambda: None)
    assert empty is not None and empty.common_rows == 0 and empty.max_residual_delta is empty.max_market_delta is None
    valuation = AlignedMarketSession(_DATES[-37], 101, 0, 101, 101, 101, 0, "estimated")
    for complete in (peer, replace(gap, valuations=((0, valuation),))):
        restored = _population(candidate, primary, complete).rows
        assert restored[0].features != rows[0].features
        assert restored[1].features is not None and rows[1].features is None
        result = study_features.CompareD25HistoryWindows(restored, candidate, _DATES, lambda: None)
        assert result is not None and result.common_rows == 2
        assert result.membership_hash != audit.membership_hash
        assert result.removed_gaps == result.removed_short_listing == 0
        assert result.residual_changed == result.market_changed == 0


@pytest.mark.parametrize("candidate", (
    _candidate("v1", Strategy.D25), _candidate("v5", Strategy.D25), _candidate("v2", Strategy.TOMORROW),
    _candidate("v3", Strategy.D25, "close_location"), replace(_candidate("v2", Strategy.D25), change="window"),
))
def test_d25_window_audit_only_compares_unmodified_tree_controls(candidate: StudyCandidate) -> None:
    rows = _population(candidate, _security()).rows
    assert study_features.CompareD25HistoryWindows(rows, candidate, _DATES, lambda: None) is None


def test_d25_window_ranking_rebuilds_residuals_without_changing_selected_inputs() -> None:
    primary, hot = _security(), _security("600001", change=9, slope=2)
    candidate = _candidate("v5", Strategy.D25)
    day = StudyDay(_DATES[-1], (primary, hot), HistoryDayQualification(_DATES[-1], HistoryCoverage(2, 2, 2)))
    admitted = _population(candidate, primary, hot)
    full = study_features.BuildV5RankingRows(day, candidate, _PRECEDING, admitted, lambda: None)
    assert admitted.rows == _population(candidate, primary).rows
    assert full == _population(replace(candidate, group="E"), primary, hot).rows
    before, after = full[0].features, admitted.rows[0].features
    assert before and after and before[:5] != after[:5] and before[5:] == after[5:]
    missing = replace(day, rows=(primary, replace(hot, industry=None)))
    assert not study_features.BuildV5RankingRows(missing, candidate, _PRECEDING, admitted, lambda: None)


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


@pytest.mark.parametrize("strategy", (Strategy.TOMORROW, Strategy.D25))
@pytest.mark.parametrize("profile", SCORING_PROFILE_IDS)
def test_fitting_uses_only_needed_history_and_evaluation_preserves_the_local_rank(
    profile: ScoringProfileId, strategy: Strategy,
) -> None:
    candidate = _candidate(profile, strategy)
    full = (_security("600001"), _security("600002", slope=2))
    expected = _population(candidate, *full).rows
    lookback = StudyFitLookback(candidate)
    assert 1 <= lookback <= candidate.lookback
    shortened = tuple(replace(item, history=item.history[-lookback - 1:]) for item in full)
    actual = _population(candidate, *shortened).rows
    assert [(item.features, item.local_score) for item in actual] == [(item.features, item.local_score) for item in expected]
    qualification = HistoryDayQualification(_DATES[-1], HistoryCoverage(2, 2, 2))
    fitting = BuildStudyPopulation(
        StudyDay(_DATES[-1], shortened, qualification), candidate, _PRECEDING, lambda: None, include_local=False,
    )
    assert [item.features for item in fitting.rows] == [item.features for item in expected]
    assert all(item.local_score is None for item in fitting.rows)
    assert StudyFitLookback(replace(candidate, factors=("return_20d",))) == candidate.lookback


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


def test_sequence_cache_reuses_only_identical_consecutive_observations(monkeypatch: pytest.MonkeyPatch) -> None:
    stock = _security()
    cache = study_features.StudySequenceCache()
    project = Mock(wraps=study_features.ProjectSequencePoint)
    monkeypatch.setattr(study_features, "ProjectSequencePoint", project)

    def verify(index: int, expected_projections: int, source: StudySecurity = stock) -> None:
        preceding = _DATES[index - 61:index]
        row = replace(source, history=source.history[:index + 1])
        baseline = study_features._sequence(row, preceding)
        project.reset_mock()
        cache.advance(preceding)
        actual = study_features._sequence(row, preceding, cache)
        assert actual is not None and baseline is not None
        assert pack("360d", *actual) == pack("360d", *baseline)
        assert project.call_count == expected_projections
        assert project.call_args.args[0] is row.history[-2]

    verify(180, 61)
    verify(181, 1)
    verify(182, 1)
    point = stock.history[160]
    assert point is not None
    changed = replace(stock, history=(*stock.history[:160], replace(point, qfq_close_price=260.5), *stock.history[161:]))
    verify(183, 61, changed)
    verify(184, 61)
    verify(190, 61)
    cache.advance(_DATES[130:191])  # No retained row on this signal day.
    verify(192, 61)


@pytest.mark.parametrize("kind", ("missing", "invalid", "estimated", "suspended"))
def test_sequence_cache_respects_previous_day_gaps_and_valuations(kind: str) -> None:
    stock = _security()
    cache = study_features.StudySequenceCache()
    cache.advance(_DATES[-63:-2])
    previous = replace(stock, history=stock.history[:-1])
    assert study_features._sequence(previous, _DATES[-63:-2], cache) is not None
    yesterday = stock.history[-2]
    assert yesterday is not None
    replacement = replace(yesterday, qfq_open=None) if kind == "invalid" else None
    row = replace(stock, history=(*stock.history[:-2], replacement, stock.history[-1]))
    if kind in ("estimated", "suspended"):
        valuation = AlignedMarketSession(
            yesterday.trade_date, 350, 0, 350, 350, 350, 0, "estimated" if kind == "estimated" else "suspended",
        )
        row = replace(row, valuations=((len(row.history) - 2, valuation),))
    cache.advance(_PRECEDING)
    actual = study_features._sequence(row, _PRECEDING, cache)
    assert actual == study_features._sequence(row, _PRECEDING)
    if kind in ("estimated", "suspended"):
        assert actual is not None and actual[-6:] == (0.0,) * 6
    else:
        assert actual is None
