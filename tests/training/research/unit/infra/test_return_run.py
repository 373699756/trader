"""Shared quote, supervision and six-seat contracts on synthetic development dates only."""

from dataclasses import replace
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

import numpy as np
import pytest

from trader.download.domain.history_reference import HistoryStEvidence
from trader.download.domain.history_revision import HistoryTrainingPoint
from trader.recommendation.application.pipeline.candidate_pool.candidate_builder import MaximumCandidateQuoteAgeSeconds
from trader.recommendation.application.pipeline.local_score.tomorrow_probability import BuildQuoteFeatures
from trader.recommendation.domain.market.models import Board, FeatureSnapshot, MarketQuote
from trader.recommendation.domain.market.quote_freshness import DEFAULT_QUOTE_SESSION_TIMES
from trader.recommendation.domain.market.return_probabilities import ReturnProbabilities
from trader.recommendation.domain.outcomes.prediction_target import ComparableCloseReturn
from trader.recommendation.domain.publication.models import RecommendationAction, Strategy
from trader.recommendation.domain.scoring.profile_identity import ScoringProfileId
from trader.training.domain.evaluation.history_qualification import HistoryCoverage, HistoryDayQualification
from trader.training.domain.evaluation.research_plan import ResearchExecutionPlan
from trader.training.domain.evaluation.return_study import (
    DailyReturnCandidate,
    RankReturnSignals,
    ReturnQuotePolicy,
    ReturnReference,
    ReturnSignal,
    ReturnSnapshot,
    SignalCutoff,
)
from trader.training.domain.evaluation.study_inputs import StudyDay, StudySecurity
from trader.training.domain.evaluation.study_local import LOCAL_FACTORS
from trader.training.domain.evaluation.study_schedule import RollingStudySplits, StudySplit
from trader.training.infra.memory_admission import TrainingMemoryBudget, TrainingMemoryRequestExceedsBudget
from trader.training.infra.research.return_inputs import PrepareReturnFold, ValidateReturnMaturity
from trader.training.infra.research.return_models import FitReturnModels
from trader.training.infra.research.return_run import RunReturnStudy
from trader.training.infra.research.study_scoring import LoadStudyFittingSettings
from trader.training.infra.research_settings import LoadResearchPlan

_ROOT = Path(__file__).resolve().parents[5]
_CALENDAR = tuple(date(2020, 1, 1) + timedelta(days=i) for i in range(790))
_EVALUATION = _CALENDAR[-207:-205]
_CODES = ("600001", "600002", "600003", "600004", "600005", "300001", "300002", "300003")
_SHORT = StudySplit(_CALENDAR[22:23], _CALENDAR[28:29], _CALENDAR[34:35], _CALENDAR[40:41])
_POLICY = ReturnQuotePolicy(MaximumCandidateQuoteAgeSeconds(Strategy.TOMORROW), DEFAULT_QUOTE_SESSION_TIMES)


@pytest.fixture
def plan() -> ResearchExecutionPlan:
    return LoadResearchPlan(_ROOT / "config", _ROOT / "config" / "strategy.json")


def _check() -> None:
    pass


def test_daily_maturity_cannot_substitute_for_receipts_or_erase_coverage() -> None:
    day = _CALENDAR[40]
    daily = _snapshot(day)
    proxy = replace(daily, labels_received_at=None, daily_label_maturity=_CALENDAR[41])
    ValidateReturnMaturity(proxy, _CALENDAR[41], _CALENDAR[42])
    for mature, boundary in ((41, 41), (45, 52)):
        with pytest.raises(ValueError, match="labels_not_mature"):
            ValidateReturnMaturity(proxy, _CALENDAR[mature], _CALENDAR[boundary])
    with pytest.raises(ValueError, match="daily_maturity_invalid"):
        replace(proxy, labels_received_at=SignalCutoff(_CALENDAR[41]))
    with pytest.raises(ValueError, match="daily_maturity_invalid"):
        replace(_snapshot(day, intraday=True), labels_received_at=None, daily_label_maturity=_CALENDAR[41])
    with pytest.raises(ValueError, match="snapshot_invalid"):
        replace(proxy, st=())
    with pytest.raises(ValueError, match="roster_conflict"):
        first = replace(proxy.day.rows[0], board=Board.CHINEXT)
        replace(proxy, day=replace(proxy.day, rows=(first, *proxy.day.rows[1:])))


def test_d25_return_schedule_preserves_500_fit_days_and_terminal_holdout(plan: ResearchExecutionPlan) -> None:
    candidate = DailyReturnCandidate(plan, "v2", Strategy.D25)
    calendar = tuple(date(2020, 1, 1) + timedelta(days=n) for n in range(841))
    evaluation = calendar[-265:-205]
    split, = RollingStudySplits(candidate, calendar, evaluation, 1, plan)
    assert len(split.fitting) == 500 and split.fitting[0] == calendar[21]
    assert not RollingStudySplits(candidate, calendar[1:], evaluation, 1, plan)
    assert not RollingStudySplits(candidate, calendar[-800:], evaluation, 1, plan)
    assert not RollingStudySplits(candidate, calendar[-800:], evaluation[-20:], 1, plan)
    shorter, = RollingStudySplits(candidate, calendar[-800:], evaluation[-19:], 1, plan)
    assert shorter.fitting == calendar[62:562]


def _snapshot(day: date, *, intraday: bool = False) -> ReturnSnapshot:
    end = _CALENDAR.index(day)
    observed = SignalCutoff(day) - timedelta(minutes=10 if intraday else 0)
    rows = []
    quotes = []
    for index, code in enumerate(_CODES):
        board = Board.MAIN if index < 5 else Board.CHINEXT
        price = 100.0 + index / 2
        history = tuple(
            HistoryTrainingPoint(
                current, price if i == 21 else 100 + i % 2, 1e6 + i * 1000,
                raw_close_price=price if i == 21 else 100, raw_preclose=100,
                raw_open=100, raw_high=105, raw_low=99, raw_volume=10_000 + index,
            )
            for i, current in enumerate(_CALENDAR[end - 21:end + 1])
        )
        quotes.append(MarketQuote(
            code, "样例", price, 100, 100, 105, 99, price - 100, None, None, None, None, 1e6,
            None, None, "", "fixture", observed, observed, "fixture", board=board, volume=10_000 + index,
        ))
        outcome = (-2.0, 0.0, 5.0, None, 6.0, 0.5, 1.0, -1.0)[index]
        rows.append(StudySecurity(
            code, board, history, None if index == 7 else "sector", True, outcome, outcome,
            confirmed_suspended=index == 3,
        ))
    coverage = HistoryCoverage(8, 8, 8, st_unknown=1)
    return ReturnSnapshot(
        StudyDay(day, tuple(rows), HistoryDayQualification(day, coverage)), observed,
        tuple(HistoryStEvidence(code, day, "unknown" if code == _CODES[-1] else "clear") for code in _CODES),
        SignalCutoff(_CALENDAR[end + 5]), quotes=tuple(quotes) if intraday else None,
        intraday_eligibility=tuple((code, True) for code in _CODES) if intraday else (),
    )


@pytest.mark.parametrize("profile", ("v1", "v2", "v3"))
@pytest.mark.parametrize("strategy", (Strategy.TOMORROW, Strategy.D25))
def test_one_registered_fold_keeps_probabilities_and_order_separate(
    plan: ResearchExecutionPlan, profile: ScoringProfileId, strategy: Strategy,
) -> None:
    settings = LoadStudyFittingSettings(_ROOT, plan)
    calls = []

    def sample(day: date) -> ReturnSnapshot:
        calls.append(day)
        observed = _snapshot(day)
        if day != _EVALUATION[0]:
            return observed
        references = tuple(
            ReturnReference(
                code, profile, strategy, observed.observed_at, ReturnProbabilities(0.4, 0.6, 0.0),
                float(i), float(i),
            )
            for i, code in enumerate(_CODES)
        )
        return replace(observed, references=references, labels_received_at=None)

    study = RunReturnStudy(
        profile, strategy, plan=plan, settings=settings, calendar=_CALENDAR, evaluation=_EVALUATION,
        universe_size=8, snapshot=sample, budget=TrainingMemoryBudget(3 * 1024**3), check=_check,
    )
    assert tuple(calls) == study.split.dates
    window = 500 if profile == "v2" and strategy is Strategy.D25 else 250
    assert len(study.split.fitting) == window
    assert study.coverage[0].st_unknown == (_CODES[-1],)
    market = tuple(trial for trial in study.trials if trial.scope == "market")
    assert len(market) == (2 if profile == "v1" else 4)
    assert len({trial.factors for trial in market}) == (1 if profile == "v1" else 2)
    if profile == "v1" or strategy is Strategy.D25:
        assert study.candidate.factors[-4:] == LOCAL_FACTORS
    else:
        assert "close_location" not in study.candidate.factors and "close_in_range" in study.candidate.base_factors
    for trial in market:
        assert trial.calibration.method == "production"
        assert not trial.calibration.probabilities.flags.writeable
        assert trial.hit_rows == window * (8 if strategy is Strategy.TOMORROW else 7)
        assert trial.return_rows == window * 7
        first, second = trial.days
        assert first.matched_original and first.matched_local
        assert second.matched_original is None and second.matched_local is None
        assert (first.matched_local_proxy is not None) == (profile == "v1")
        assert len(first.candidate.seats.selected) == 6
        assert set(first.candidate.seats.ordered) == set(_CODES)
        assert all(0 <= signal.probability <= 1 for signal in first.candidate.signals)
        assert first.candidate.executable == ()
    for factors in {trial.factors for trial in market}:
        left, right = (trial.days[0].candidate for trial in market if trial.factors == factors)
        assert {row.code: row.probability for row in left.signals} == {
            row.code: row.probability for row in right.signals
        }


def test_intraday_rebuild_matches_online_six_columns_without_a_final_close(plan: ResearchExecutionPlan) -> None:
    candidate = DailyReturnCandidate(plan, "v2", Strategy.TOMORROW)

    def sample(day: date) -> ReturnSnapshot:
        observed = _snapshot(day, intraday=True)
        assert observed.quotes
        rows = list(observed.day.rows)
        first = rows[0]
        current = first.history[-1]
        assert current
        rows[0] = replace(first, history=first.history[:-1] + (replace(current, qfq_close_price=999),))
        quotes = list(observed.quotes)
        quotes[1] = replace(quotes[1], received_time=SignalCutoff(day))
        quotes[2] = replace(quotes[2], previous_close=98)
        quotes[4] = replace(quotes[4], name="*ST样例")
        quotes[5] = replace(quotes[5], volume=None)
        return replace(observed, quotes=tuple(quotes), day=replace(observed.day, rows=tuple(rows)))

    fold = PrepareReturnFold(candidate, _CALENDAR, _SHORT, sample, 8, _check, quote_policy=_POLICY)
    inputs = fold.inputs
    quote = sample(_SHORT.evaluation[0]).quotes
    assert quote
    online = BuildQuoteFeatures(FeatureSnapshot(quote[0], {}, quote[0].received_time))
    assert online is not None
    np.testing.assert_array_equal(inputs.prediction.features[4, :6], np.asarray(online, dtype=np.float32))
    assert inputs.prediction.features[4, 6] == 0
    assert inputs.prediction.features[4, 7] == pytest.approx(-100 / 101)
    assert inputs.prediction.labels.tolist() == [-1] * 8
    assert np.isnan(inputs.prediction.returns_pct).all()
    assert not inputs.prediction.features.flags.writeable and not inputs.calibration_labels.flags.writeable
    assert fold.coverage[0].missing_features == (_CODES[5],)
    assert fold.coverage[0].ineligible == (_CODES[4],)
    assert fold.coverage[0].reference_conflict == (_CODES[2],)
    assert fold.coverage[0].unavailable_quote == (_CODES[1],)
    assert fold.coverage[0].missing_price == (_CODES[1],)
    assert fold.coverage[0].roster == _CODES
    assert _CODES[1] not in {code for code, _, _ in inputs.evaluation[0].population}


def test_missing_prices_unknown_labels_and_industry_cannot_rewrite_features(plan: ResearchExecutionPlan) -> None:
    candidate = DailyReturnCandidate(plan, "v2", Strategy.D25)
    original = PrepareReturnFold(candidate, _CALENDAR, _SHORT, _snapshot, 8, _check)

    def sample(day: date) -> ReturnSnapshot:
        observed = _snapshot(day)
        if day not in _SHORT.evaluation:
            return observed
        rows = [replace(row, industry=None, d25_return_pct=None) for row in observed.day.rows]
        rows[0] = replace(rows[0], history=rows[0].history[:-1] + (None,), eligible=False)
        bar = rows[1].history[-1]
        assert bar
        rows[1] = replace(rows[1], history=rows[1].history[:-1] + (replace(bar, raw_preclose=None),))
        return replace(observed, day=replace(observed.day, rows=tuple(rows)), labels_received_at=None)

    modified = PrepareReturnFold(candidate, _CALENDAR, _SHORT, sample, 8, _check)
    assert modified.coverage[0].missing_price == (_CODES[0],)
    assert modified.coverage[0].missing_preclose == (_CODES[1],)
    assert modified.coverage[0].roster == _CODES
    np.testing.assert_array_equal(modified.inputs.prediction.features[-6:], original.inputs.prediction.features[-6:])
    closes = tuple(map(Decimal, (98, 100, 102, 104)))
    realized = ComparableCloseReturn(Decimal(100), closes, sessions=4)
    assert realized is not None and realized * 100 == 1
    assert modified.inputs.fitting.labels.tolist() == [0, 0, 1, 1, 0, 1, 0]
    assert ComparableCloseReturn(Decimal(100), closes[:-1], sessions=4) is None


def test_date_memory_and_maturity_checks_precede_fitting(plan: ResearchExecutionPlan) -> None:
    candidate = DailyReturnCandidate(plan, "v2", Strategy.D25)
    assert not RollingStudySplits(candidate, _CALENDAR, _CALENDAR[575:576], 1, plan)
    with pytest.raises(ValueError, match="outside_development"):
        RollingStudySplits(candidate, _CALENDAR, _CALENDAR[-1:], 1, plan)
    with pytest.raises(TrainingMemoryRequestExceedsBudget):
        RunReturnStudy(
            "v1", Strategy.TOMORROW, plan=plan, settings=LoadStudyFittingSettings(_ROOT, plan),
            calendar=_CALENDAR, evaluation=_EVALUATION, universe_size=8, snapshot=lambda _: pytest.fail(),
            budget=TrainingMemoryBudget(1), check=_check,
        )

    def late(day: date) -> ReturnSnapshot:
        return replace(_snapshot(day, intraday=True), labels_received_at=SignalCutoff(_SHORT.early[0]))

    with pytest.raises(ValueError, match="labels_not_mature"):
        PrepareReturnFold(candidate, _CALENDAR, _SHORT, late, 8, _check, quote_policy=_POLICY)
    with pytest.raises(ValueError, match="return_daily_profile_invalid"):
        DailyReturnCandidate(plan, "v5", Strategy.D25)


def test_unrounded_order_and_board_limit_precede_action_without_backfill() -> None:
    signals = tuple(
        ReturnSignal(
            code, Board.MAIN if index < 5 else Board.CHINEXT, 0.0, value,
            RecommendationAction.OBSERVE if index == 7 else RecommendationAction.EXECUTABLE,
        )
        for index, (code, value) in enumerate(zip(_CODES, (10, 9, 8, 7, 6, 5, -1.002, -1.001), strict=True))
    )
    first = RankReturnSignals(_EVALUATION[0], signals)
    assert first.seats.selected == _CODES[:4] + (_CODES[5], _CODES[7])
    assert first.executable == first.seats.selected[:5]
    assert signals[6].display_value == signals[7].display_value == Decimal("-1.00")
    second = RankReturnSignals(_EVALUATION[0], signals[:6] + (replace(signals[6], order_value=-1.0), signals[7]))
    assert second.seats.selected == first.seats.selected[:5] + (_CODES[6],)


def test_unfinished_daily_bar_requires_independent_eligibility_and_fresh_quotes(plan: ResearchExecutionPlan) -> None:
    candidate = DailyReturnCandidate(plan, "v2", Strategy.TOMORROW)

    def sample(day: date) -> ReturnSnapshot:
        observed = _snapshot(day, intraday=True)
        assert observed.quotes
        rows = [replace(row, eligible=False, history=row.history[:-1] + (None,)) for row in observed.day.rows]
        prior = rows[2].history[-2]
        assert prior
        rows[2] = replace(
            rows[2], history=rows[2].history[:-2] + (replace(prior, qfq_reconstruction_anchor=day), None),
        )
        quotes = list(observed.quotes)
        quotes[0] = replace(quotes[0], high=100, low=100)
        quotes[1] = replace(quotes[1], source_time=observed.observed_at.replace(hour=9, minute=31))
        quotes[3] = replace(quotes[3], previous_close=None)
        quotes[4] = replace(quotes[4], price=None)
        qualification = HistoryDayQualification(day, HistoryCoverage(8, 0, 0, no_row=8, st_unknown=1))
        return replace(
            observed, quotes=tuple(quotes), day=StudyDay(day, tuple(rows), qualification),
            actions=((_CODES[1], RecommendationAction.EXECUTABLE),),
            intraday_eligibility=tuple((code, code != _CODES[5]) for code in _CODES),
        )

    with pytest.raises(ValueError, match="eligibility_missing"):
        replace(sample(_SHORT.fitting[0]), intraday_eligibility=())
    with pytest.raises(ValueError, match="policy_required"):
        PrepareReturnFold(candidate, _CALENDAR, _SHORT, sample, 8, _check)
    fold = PrepareReturnFold(candidate, _CALENDAR, _SHORT, sample, 8, _check, quote_policy=_POLICY)
    day = fold.coverage[0]
    assert day.stale_quote == (_CODES[1],)
    assert day.reference_conflict == (_CODES[2],)
    assert day.missing_preclose == (_CODES[3],)
    assert day.missing_price == (_CODES[4],)
    assert day.ineligible == (_CODES[5],)
    assert tuple(code for code, _, _ in fold.inputs.evaluation[0].population) == (_CODES[0], *_CODES[6:])
    assert fold.inputs.prediction.features[-3, 2] == 0.5


def test_intraday_control_reranks_only_the_matched_subset(plan: ResearchExecutionPlan) -> None:
    def sample(day: date) -> ReturnSnapshot:
        observed = _snapshot(day, intraday=True)
        if day != _EVALUATION[0]:
            return observed
        assert observed.quotes
        # The eighth stock leads the original ranking but its volume is unavailable to either candidate.
        quotes = (*observed.quotes[:-1], replace(observed.quotes[-1], volume=None))
        references = tuple(
            ReturnReference(
                code, "v2", Strategy.TOMORROW, observed.observed_at, ReturnProbabilities(0.2, 0.3, 0.5),
                float(i), float(i),
            ) for i, code in enumerate(_CODES)
        )
        return replace(observed, quotes=quotes, references=references)

    result = RunReturnStudy(
        "v2", Strategy.TOMORROW, plan=plan, settings=LoadStudyFittingSettings(_ROOT, plan),
        calendar=_CALENDAR, evaluation=_EVALUATION[:1], universe_size=8, snapshot=sample,
        budget=TrainingMemoryBudget(3 * 1024**3), check=_check, quote_policy=_POLICY,
    )
    coverage, = result.coverage
    assert coverage.uses_quotes and coverage.roster == _CODES
    assert len(coverage.references) == 8 and coverage.missing_features == (_CODES[-1],)
    for trial in result.trials:
        day, = trial.days
        assert day.matched_original and day.matched_local
        assert day.matched_original.seats.ordered == day.matched_local.seats.ordered == _CODES[:-1][::-1]
        assert set(day.candidate.seats.ordered) == set(_CODES[:-1])


def test_official_roster_requires_complete_matching_and_consistent_boards() -> None:
    observed = _snapshot(_SHORT.fitting[0])
    for official, conflicts in ((9, 0), (8, 1)):
        counts = HistoryCoverage(8, 8, 8, official=official, matched=8, identity_conflicts=conflicts, st_unknown=1)
        qualification = HistoryDayQualification(observed.day.trade_date, counts, reference_hash="a" * 64)
        with pytest.raises(ValueError, match="roster_conflict"):
            replace(observed, day=replace(observed.day, qualification=qualification))
    rows = list(observed.day.rows)
    rows[4] = replace(rows[4], board=Board.CHINEXT)
    with pytest.raises(ValueError, match="roster_conflict"):
        replace(observed, day=replace(observed.day, rows=tuple(rows)))


@pytest.mark.parametrize("strategy", (Strategy.TOMORROW, Strategy.D25))
def test_calibration_guard_cannot_be_bypassed_by_supplying_a_frozen_matrix(
    plan: ResearchExecutionPlan, strategy: Strategy,
) -> None:
    candidate = DailyReturnCandidate(plan, "v1", strategy)
    settings = LoadStudyFittingSettings(_ROOT, plan)
    inputs = PrepareReturnFold(candidate, _CALENDAR, _SHORT, _snapshot, 8, _check).inputs
    for labels in (inputs.calibration_labels[:0], inputs.prediction.labels):
        with pytest.raises(ValueError, match="calibration_overlap"):
            FitReturnModels(candidate, replace(inputs, calibration_labels=labels), settings, _check)
    dates = inputs.prediction.dates.copy()
    boundary = len(inputs.calibration_labels)
    dates[boundary:] = dates[boundary - 1] + (5 if strategy is Strategy.D25 else 1)
    dates.flags.writeable = False
    overlap = replace(inputs, prediction=replace(inputs.prediction, dates=dates))
    with pytest.raises(ValueError, match="calibration_overlap"):
        FitReturnModels(candidate, overlap, settings, _check)
