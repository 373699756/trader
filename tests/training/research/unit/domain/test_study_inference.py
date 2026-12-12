"""Paired daily evidence never acquires formal execution or terminal authority."""

from dataclasses import replace
from datetime import date, timedelta
from unittest.mock import Mock

import pytest

from trader.recommendation.domain.publication.models import Strategy
from trader.training.domain.evaluation.study_coefficients import StudyCoefficients, SummarizeStudyCoefficients
from trader.training.domain.evaluation.study_inference import EvaluateStudyFamily
from trader.training.domain.evaluation.study_run import CalibrationReceipt
from trader.training.domain.evaluation.study_selection import SelectionDay, StudyCount
from trader.training.entrypoints.study_inference_projection import ProjectCoefficientStability, ProjectStudyInference


def _day(index: int, hits: int = 1, mean: float = 0.6, seats: int = 6) -> SelectionDay:
    empty = StudyCount(0, 0, 0)
    return SelectionDay(
        date(2025, 11, 1) + timedelta(days=index), index % 3 - 1, StudyCount(seats, hits, 0),
        min(hits, 1), min(hits, 3), 0, seats, mean if seats else None, 0.2,
        tuple((mean - 0.2 - cost / 100) * seats / 6 for cost in (20, 50, 100)),
        empty, empty, empty, empty, empty, None, None, None, None, None, None, 1.0, 0.95,
        0.5 if index else None, 0.6 if seats else None,
    )


def test_complete_daily_proxy_retains_unavailable_challengers_without_unlocking_holdout() -> None:
    baseline = tuple(_day(i) for i in range(120))
    improved = tuple(_day(i, hits=3, mean=1.1) for i in range(120))
    report, unavailable = EvaluateStudyFamily(
        "sealed", Strategy.D25, baseline, (("improved", improved), ("missing", ())), check=Mock(),
    )
    assert report.proxy_passed and not report.terminal_eligible
    assert report.hit_rate.block_days == 10 and report.hit_rate.repetitions == 10_000
    assert report.hit_rate.confidence_lower == pytest.approx(2 / 6)
    assert report.holm.rejected_null and report.holm.threshold == pytest.approx(0.025)
    assert not unavailable.proxy_passed and not unavailable.holm.rejected_null
    assert unavailable.holm.p_value is None and unavailable.holm.family_rank == 2
    assert tuple(item.days for item in report.regimes) == (40, 40, 40)
    assert tuple(item.key for item in report.years) == (2025, 2026)
    main, robust, stress = report.costs
    assert main.mean_net_pct == pytest.approx(0.9) and main.mean_excess_pct == pytest.approx(0.7)
    assert main.increment is not None and main.increment.confidence_lower == pytest.approx(0.5)
    assert robust.increment is not None and robust.increment.paired_metric_confidence_lower == pytest.approx(0.4)
    assert stress.mean_excess_pct == pytest.approx(-0.1) and stress.net is None and stress.increment is None
    assert "capacity_unverified" in report.evidence_gaps and "delayed_exit_unverified" in report.evidence_gaps
    projection = ProjectStudyInference(report)
    assert projection["scope"] == "daily_development_proxy" and projection["terminal_eligible"] is False
    assert "return_rank_coverage_top20" in projection and "oracle_passed" not in projection


def test_pending_day_withholds_the_pair_instead_of_reducing_the_sample() -> None:
    control = tuple(_day(i) for i in range(6))
    pending = replace(_day(2), selected=StudyCount(6, 1, 1), recall20=None)
    challenger = control[:2] + (pending,) + control[3:]
    report, = EvaluateStudyFamily("fixed", Strategy.TOMORROW, control, (("a", challenger),), check=Mock())
    assert report.days == 6 and report.hit_rate.block_days == 5
    assert report.hit_rate.observed_mean is None and report.holm.p_value is None
    assert all(item.mean_increment_pct is None for item in report.costs)
    assert "paired_labels_missing" in report.failures and "top20_coverage_not_proven" in report.failures
    assert "regime_days_insufficient" in report.failures


def test_cost_units_cash_drawdown_and_unobserved_turnover() -> None:
    days = (
        _day(0, 1, 1.0),
        _day(1, 0, 0.0, 0),
        replace(_day(2, 0, -5.0, 3), severe_losses=1, turnover=None),
        _day(3, 2, 1.0),
    )
    report, = EvaluateStudyFamily("short", Strategy.TOMORROW, days, (("a", days),), check=Mock())
    assert report.risk.loss_rate == pytest.approx(1 / 15)
    assert report.risk.max_drawdown_pct == pytest.approx(2.7)
    assert report.risk.turnover is None and "turnover_noninferiority_unproven" in report.failures
    assert report.costs[0].mean_excess_pct == pytest.approx((0.6 + 0 - 2.7 + 0.6) / 4)
    assert not report.hit_rate.valid and not report.proxy_passed


def test_mismatched_days_and_reordered_costs_are_rejected_before_sampling() -> None:
    control = (_day(0), _day(1))
    for invalid in (
        (_day(1),), (_day(0), _day(0)), (_day(1), _day(0)),
        (_day(0), replace(_day(1), regime=-1)),
        (_day(0), replace(_day(1), net_excess_pct=_day(1).net_excess_pct[::-1])),
        (_day(0), replace(_day(1), mean_return_pct=float("nan"))),
    ):
        with pytest.raises(ValueError, match="study_inference"):
            EvaluateStudyFamily("sealed", Strategy.D25, control, (("a", invalid),), check=Mock())
    with pytest.raises(ValueError, match="family_invalid"):
        EvaluateStudyFamily("sealed", Strategy.D25, control, (("a", ()), ("a", control)), check=Mock())
    with pytest.raises(InterruptedError):
        EvaluateStudyFamily("sealed", Strategy.D25, control, (("a", control),), check=Mock(side_effect=InterruptedError))


def test_coefficients_report_only_comparable_folds_and_regimes() -> None:
    first = StudyCoefficients(1, (0.5, -0.2, 0.0))
    second = StudyCoefficients(1, (0.3, 0.2, 0.0))
    other = StudyCoefficients(-1, (0.1, 0.1, 0.2))
    receipt = CalibrationReceipt("production", 1, 1, False, 20, 100, 20, 0.1, coefficients=(first, other))
    summary = ProjectCoefficientStability((receipt, replace(receipt, coefficients=(second,))))
    assert len(summary) == 6
    assert summary[0]["mean"] == pytest.approx(0.4) and summary[0]["sign_stable"] is True
    assert summary[1]["sign_stable"] is False and summary[2]["zero_count"] == 2
    assert summary[3]["regime"] == -1 and summary[3]["missing_folds"] == 1
    assert summary[3]["sign_stable"] is None and summary[3]["standard_deviation"] is None
    with pytest.raises(ValueError, match="folds_inconsistent"):
        SummarizeStudyCoefficients(((first, first),))
    with pytest.raises(ValueError, match="folds_inconsistent"):
        SummarizeStudyCoefficients(((first,), (StudyCoefficients(1, (1.0,)),)))
