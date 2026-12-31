"""Exercise the independent V5 schedule and paired signals on synthetic observations."""

from dataclasses import replace
from datetime import date, timedelta
from pathlib import Path

import pytest

from tests.training.research.unit.infra.test_sequence_returns import SequenceSnapshot
from trader.recommendation.domain.publication.models import Strategy
from trader.training.domain.evaluation.research_plan import ResearchExecutionPlan
from trader.training.domain.evaluation.return_study import ReturnSnapshot
from trader.training.domain.evaluation.study_schedule import SequenceStudySplits
from trader.training.infra.memory_admission import TrainingMemoryBudget, TrainingMemoryRequestExceedsBudget
from trader.training.infra.research.sequence_returns import SequenceSampleBytes
from trader.training.infra.research.sequence_run import RunSequenceStudy, SequenceWorkspaceBytes
from trader.training.infra.research_settings import LoadResearchPlan

_CALENDAR = tuple(date(2020, 1, 1) + timedelta(days=i) for i in range(651))
_EVALUATION = _CALENDAR[-265:-205]


@pytest.fixture
def plan() -> ResearchExecutionPlan:
    config = Path(__file__).resolve().parents[5] / "config"
    return LoadResearchPlan(config, config / "strategy.json")


def test_configured_window_cannot_exceed_published_history_reader(plan: ResearchExecutionPlan) -> None:
    sequence = plan.settings.sequence_study
    assert replace(sequence, steps=230).prior_sessions == 251
    with pytest.raises(ValueError, match="study_history_lookback_invalid"):
        replace(sequence, steps=231)


@pytest.mark.parametrize("strategy", [Strategy.TOMORROW, Strategy.D25])
def test_registered_sequence_schedule_precedes_all_reads(plan: ResearchExecutionPlan, strategy: Strategy) -> None:
    sequence = plan.settings.sequence_study
    assert (len(sequence.factors), sequence.steps, sequence.prior_sessions) == (20, 60, 81)
    split, = SequenceStudySplits(strategy, _CALENDAR, _EVALUATION, plan)
    assert split.fitting == _CALENDAR[81:331]
    assert split.early == _CALENDAR[336:356]
    assert split.calibration == _CALENDAR[361:381]
    assert split.evaluation == _CALENDAR[386:446]
    assert not SequenceStudySplits(strategy, _CALENDAR[1:], _EVALUATION, plan)
    with pytest.raises(ValueError, match="outside_development_period"):
        SequenceStudySplits(strategy, _CALENDAR, (_CALENDAR[446],), plan)

    def unread(day: date) -> ReturnSnapshot:
        raise AssertionError(f"unexpected input access on {day}")

    combined = replace(sequence, factors=sequence.factors + ("close_location",))
    required = SequenceWorkspaceBytes(2, split, combined)
    assert required > SequenceWorkspaceBytes(2, split, sequence)
    with pytest.raises(TrainingMemoryRequestExceedsBudget, match=f"exceeds_budget:{required}:"):
        RunSequenceStudy(
            strategy, plan=plan, calendar=_CALENDAR, evaluation=_EVALUATION,
            universe_size=2, snapshot=unread, budget=TrainingMemoryBudget(required - 1), check=lambda: None,
        )


def test_full_universe_reserves_only_simultaneous_sequence_stores(plan: ResearchExecutionPlan) -> None:
    settings = plan.settings.sequence_study
    combined = replace(settings, factors=settings.factors + ("close_location",))
    split, = SequenceStudySplits(Strategy.D25, _CALENDAR, _EVALUATION, plan, extra_factors=("close_location",))
    universe = 4_366
    training = sum(SequenceSampleBytes(universe, len(days), combined) for days in (split.fitting, split.early))
    assert training == 284_593_344 + 282_916_800 + 18_861_120
    required = SequenceWorkspaceBytes(universe, split, combined)
    assert training * 5 // 4 + 192 * 1024**2 < required < 1_400 * 1024**2
    for sessions in (1, 19):
        assert SequenceWorkspaceBytes(universe, replace(split, evaluation=_EVALUATION[:sessions]), combined) == required
    assert SequenceWorkspaceBytes(universe, replace(split, evaluation=_CALENDAR[:180]), combined) > required
    assert SequenceWorkspaceBytes(universe, replace(split, calibration=_CALENDAR[:400]), combined) > required


def test_sequence_registration_owns_formula_order_and_lookback(plan: ResearchExecutionPlan) -> None:
    sequence = plan.settings.sequence_study
    changed = replace(sequence, factors=tuple(reversed(sequence.factors)))
    updated = replace(plan, settings=replace(plan.settings, sequence_study=changed))
    assert updated.configuration_hash != plan.configuration_hash
    assert replace(sequence, steps=3, factors=("return_5d",)).prior_sessions == 8
    for invalid in ((), ("return_5d", "return_5d"), ("turnover_pct",), ("future_return",)):
        with pytest.raises(ValueError, match="sequence_study_factors"):
            replace(sequence, factors=invalid)


def test_sequence_base_only_keeps_a_stock_without_local_range(plan: ResearchExecutionPlan) -> None:
    strategy = Strategy.TOMORROW
    sequence = replace(
        plan.settings.sequence_study, compare_local=False, fit_sessions=2, epochs=1, hidden_size=2, batch_size=2,
    )
    plan = replace(plan, settings=replace(plan.settings, early_sessions=1, calibration_sessions=1, sequence_study=sequence))

    def sample(day: date) -> ReturnSnapshot:
        observed = SequenceSnapshot(day, _CALENDAR, strategy)
        if day == _EVALUATION[1]:
            first, other = observed.day.rows
            current = other.history[-1]
            assert current is not None and current.raw_close_price is not None
            hot = replace(current, raw_preclose=current.raw_close_price / 1.09)
            other = replace(other, history=(*other.history[:-1], hot))
            return replace(observed, day=replace(observed.day, rows=(first, other)))
        if day != _EVALUATION[0]:
            return observed
        first, other = observed.day.rows
        bar = first.history[-2]
        assert bar is not None
        flat = replace(bar, raw_high=bar.raw_close_price, raw_low=bar.raw_close_price)
        changed = replace(first, history=first.history[:-2] + (flat, first.history[-1]))
        return replace(observed, day=replace(observed.day, rows=(changed, other)))

    study = RunSequenceStudy(
        strategy, plan=plan, calendar=_CALENDAR, evaluation=_EVALUATION[:2], universe_size=2,
        snapshot=sample, budget=TrainingMemoryBudget(1024**3), check=lambda: None,
    )
    assert not study.extra_factors
    ranking = study.days[0].rankings
    assert ranking.local_static is None and ranking.local_lstm is None
    assert set(ranking.static.seats.selected) == set(ranking.lstm.seats.selected) == {"600001", "600002"}
    assert study.days[1].roster == ("600001", "600002")
    assert study.days[1].rankings.static.seats.ordered == ("600001",)


@pytest.mark.parametrize("strategy", [Strategy.TOMORROW, Strategy.D25])
def test_sequence_one_read_per_day_and_independent_probabilities_without_complete_controls(
    plan: ResearchExecutionPlan, strategy: Strategy,
) -> None:
    settings = plan.settings
    small = replace(settings.sequence_study, fit_sessions=2, epochs=1, hidden_size=2, batch_size=2)
    plan = replace(plan, settings=replace(settings, early_sessions=1, calibration_sessions=1, sequence_study=small))
    read = []
    evaluation = _EVALUATION[:3]

    def sample(day: date) -> ReturnSnapshot:
        read.append(day)
        observed = SequenceSnapshot(day, _CALENDAR, strategy)
        if day not in evaluation:
            assert observed.labels_received_at is not None
            return replace(
                observed,
                labels_received_at=None,
                daily_label_maturity=observed.labels_received_at.date(),
                references=(),
                actions=(),
            )
        if day == evaluation[-1]:
            rows = tuple(replace(row, tomorrow_return_pct=None, d25_return_pct=None) for row in observed.day.rows)
            return replace(
                observed,
                day=replace(observed.day, rows=rows),
                labels_received_at=None,
                references=(),
                actions=(),
            )
        if day == evaluation[1]:
            return replace(observed, references=(replace(observed.references[0], local_score=80.0),))
        return observed

    study = RunSequenceStudy(
        strategy, plan=plan, calendar=_CALENDAR, evaluation=evaluation, universe_size=2,
        snapshot=sample, budget=TrainingMemoryBudget(1024**3), check=lambda: None,
    )
    assert study.target == plan.prediction_targets.for_profile("v5", strategy)
    assert study.extra_factors == ("close_location",)
    assert tuple(read) == study.split.dates
    assert study.hit_rows == study.return_rows == 4
    assert (study.calibration.rows, study.calibration.positive_rows) == (2, 1)
    paired, partial, blind = study.days
    assert partial.rankings.matched_original is None and partial.rankings.matched_local is None
    assert blind.rankings.matched_original is None and blind.rankings.matched_local is None
    assert not blind.rankings.static.executable and not blind.rankings.lstm.executable
    rankings = paired.rankings
    assert rankings.matched_original is not None and rankings.matched_local is None
    assert rankings.matched_original.seats.selected == ("600001", "600002")
    assert all(signal.probability == 0 for signal in rankings.matched_original.signals)
    for result in study.days:
        probabilities = {row.code: row.probability for row in result.predictions}
        assert len(probabilities) == 2 and all(0 < value <= 1 for value in probabilities.values())
        candidates = result.rankings
        for arm in (candidates.static, candidates.lstm, candidates.local_static, candidates.local_lstm):
            assert arm is not None
            assert set(arm.seats.selected) == set(rankings.matched_original.seats.selected)
            assert {signal.code: signal.probability for signal in arm.signals} == probabilities
            assert all(signal.predicted_return_pct == signal.order_value for signal in arm.signals)
            assert arm.signals[0].order_value >= arm.signals[1].order_value
