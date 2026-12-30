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
from trader.training.infra.research.sequence_run import RunSequenceStudy
from trader.training.infra.research_settings import LoadResearchPlan

_CALENDAR = tuple(date(2020, 1, 1) + timedelta(days=i) for i in range(521))
_EVALUATION = _CALENDAR[-265:-205]


@pytest.fixture
def plan() -> ResearchExecutionPlan:
    config = Path(__file__).resolve().parents[5] / "config"
    return LoadResearchPlan(config, config / "strategy.json")


@pytest.mark.parametrize("strategy", [Strategy.TOMORROW, Strategy.D25])
def test_registered_sequence_schedule_precedes_all_reads(plan: ResearchExecutionPlan, strategy: Strategy) -> None:
    sequence = plan.settings.sequence_study
    assert (len(sequence.factors), sequence.steps, sequence.prior_sessions) == (20, 60, 81)
    split, = SequenceStudySplits(strategy, _CALENDAR, _EVALUATION, plan)
    assert split.fitting == _CALENDAR[81:201]
    assert split.early == _CALENDAR[206:226]
    assert split.calibration == _CALENDAR[231:251]
    assert split.evaluation == _CALENDAR[256:316]
    assert not SequenceStudySplits(strategy, _CALENDAR[1:], _EVALUATION, plan)
    with pytest.raises(ValueError, match="outside_development_period"):
        SequenceStudySplits(strategy, _CALENDAR, (_CALENDAR[316],), plan)

    def unread(day: date) -> ReturnSnapshot:
        raise AssertionError(f"unexpected input access on {day}")

    with pytest.raises(TrainingMemoryRequestExceedsBudget):
        RunSequenceStudy(
            strategy, plan=plan, calendar=_CALENDAR, evaluation=_EVALUATION,
            universe_size=2, snapshot=unread, budget=TrainingMemoryBudget(1), check=lambda: None,
        )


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
        if day != _EVALUATION[0]:
            return observed
        first, other = observed.day.rows
        bar = first.history[-2]
        assert bar is not None
        flat = replace(bar, raw_high=bar.raw_close_price, raw_low=bar.raw_close_price)
        changed = replace(first, history=first.history[:-2] + (flat, first.history[-1]))
        return replace(observed, day=replace(observed.day, rows=(changed, other)))

    study = RunSequenceStudy(
        strategy, plan=plan, calendar=_CALENDAR, evaluation=_EVALUATION[:1], universe_size=2,
        snapshot=sample, budget=TrainingMemoryBudget(1024**3), check=lambda: None,
    )
    assert not study.extra_factors
    ranking = study.days[0].rankings
    assert ranking is not None and ranking.local_static is None and ranking.local_lstm is None
    assert set(ranking.static.seats.selected) == set(ranking.lstm.seats.selected) == {"600001", "600002"}


@pytest.mark.parametrize("strategy", [Strategy.TOMORROW, Strategy.D25])
def test_sequence_ablation_uses_one_read_and_only_matched_probabilities(
    plan: ResearchExecutionPlan, strategy: Strategy,
) -> None:
    settings = plan.settings
    small = replace(settings.sequence_study, fit_sessions=2, epochs=1, hidden_size=2, batch_size=2)
    plan = replace(plan, settings=replace(settings, early_sessions=1, calibration_sessions=1, sequence_study=small))
    read = []
    evaluation = _EVALUATION[:2]

    def sample(day: date) -> ReturnSnapshot:
        read.append(day)
        observed = SequenceSnapshot(day, _CALENDAR, strategy)
        if day == evaluation[-1]:
            return replace(observed, references=observed.references[:1])
        return observed

    study = RunSequenceStudy(
        strategy, plan=plan, calendar=_CALENDAR, evaluation=evaluation, universe_size=2,
        snapshot=sample, budget=TrainingMemoryBudget(1024**3), check=lambda: None,
    )
    assert study.target == plan.prediction_targets.for_profile("v5", strategy)
    assert study.extra_factors == ("close_location",)
    assert tuple(read) == study.split.fitting + study.split.early + evaluation
    paired, partial = study.days
    assert partial.rankings is None and len(partial.predictions) == 2
    rankings = paired.rankings
    assert rankings is not None and rankings.matched_local is None
    assert rankings.matched_original.seats.selected == ("600001", "600002")
    for arm in (rankings.static, rankings.lstm, rankings.local_static, rankings.local_lstm):
        assert arm is not None
        assert set(arm.seats.selected) == set(rankings.matched_original.seats.selected)
        assert all(signal.probability == 0 and signal.predicted_return_pct == signal.order_value
                   for signal in arm.signals)
