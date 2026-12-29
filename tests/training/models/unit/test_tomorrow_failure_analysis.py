"""Use unchanged selection stages to account for every eligible security exactly once."""

import json
from dataclasses import replace
from datetime import date

import pytest

from scripts.training.models.tomorrow_failure_analysis import FailureStudy
from scripts.training.models.tomorrow_rank_metrics import AdmitStudyDay, RankAdmission
from trader.recommendation.domain.market.models import Board
from trader.training.domain.evaluation.study_selection import (
    SelectStudySeats,
    StudyForecast,
    StudyRealization,
    StudySignal,
)


def test_failure_analysis_keeps_the_admission_order_and_missing_denominators() -> None:
    day = date(2024, 11, 12)
    codes = tuple(f"60000{i}" for i in range(1, 9))
    population = tuple((code, Board.MAIN, "A") for code in codes)
    gate = RankAdmission(day, codes[1:6], (codes[6],), (codes[-1],))
    signals = tuple(StudySignal(*row, 0, p, None) for row, p in zip(
        population, (.4, .2, .1999999, .18, .17, .16, .15, .14), strict=True,
    ))
    outcomes = tuple(StudyRealization(code, None if gain is None else gain >= 5, gain) for code, gain in zip(
        codes, (6., -5., -4.9999, 5., None, 6., 5., None), strict=True,
    ))
    original = StudyForecast(day, -1, signals, outcomes, codes, population, (), ())
    admitted = AdmitStudyDay(original, gate)
    full = SelectStudySeats(tuple((s.code, s.board) for s in signals))
    seats = SelectStudySeats(tuple((s.code, s.board) for s in admitted.signals))
    study = FailureStudy()
    study.add(original, admitted, gate, full, seats)
    report = json.loads(json.dumps(study.report(), allow_nan=False))
    overall = report["overall"]
    assert report["by_regime"]["-1"] == overall
    assert report["by_regime"]["1"]["selected_high"]["down_five_rate"] is None
    assert overall["selected_high"]["down_five_rate"] == 1 and overall["selected_high"]["paired_expected_hits"] == .2
    assert overall["selected_low"]["down_five"] == 0 and overall["selected_low"]["unpriced"] == 1
    assert overall["not_selected"]["unknown_labels"] == 1 and overall["known_hit_recall"] == .25
    stages = overall["first_exit_or_selected"]
    assert sum(row["rows"] for row in stages.values()) == 8
    assert stages["heat"]["hits"] == stages["company_veto"]["hits"] == stages["board_cap"]["hits"] == 1
    assert [item["stage"] for item in report["cases"]] == ["selected", "heat", "board_cap", "company_veto"]
    no_rank = FailureStudy()
    limited = SelectStudySeats(tuple((s.code, s.board) for s in signals[1:]))
    no_rank.add(replace(original, signals=signals[1:]), admitted, gate, limited, seats)
    examples = json.loads(json.dumps(no_rank.report()))["cases"]
    assert [row["stage"] for row in examples] == ["selected", "board_cap", "company_veto", "heat"]
    assert examples[-1]["rank_before_filters"] is None and examples[-1]["probability"] is None
    with pytest.raises(ValueError, match="day_invalid"):
        study.add(original, admitted, gate, full, seats)
    with pytest.raises(ValueError, match="population_invalid"):
        FailureStudy().add(replace(original, outcomes=outcomes[:-1]), admitted, gate, full, seats)
