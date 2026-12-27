"""Check sealed D25 rank controls against independent price and membership examples."""

from dataclasses import replace
from datetime import date, timedelta
from pathlib import Path
from typing import cast
from unittest.mock import Mock

import numpy as np
import pytest

from scripts.training.models.d25_industry import _replay
from scripts.training.models.d25_industry_metrics import IndustryScores, PublishedRankings
from scripts.training.models.d25_industry_returns import RankEvidenceError, RankReturnDiagnostics
from tests.helpers.shared.configuration import RuntimeSettingsFixture
from trader.download.domain.history_revision import HistoryTrainingPoint, HistoryTrainingRow
from trader.recommendation.domain.outcomes.prediction_target import PredictionTarget
from trader.recommendation.domain.publication.models import Strategy
from trader.recommendation.domain.selection.execution_cost import ExecutionCostScenario

_TARGET = PredictionTarget(Strategy.D25, 100)
_COSTS = tuple(ExecutionCostScenario(f"cost_{bp}bp", bp / 10_000) for bp in (20, 50, 100))
_Report = dict[str, object]


def _example(
    size: int = 21, *, periods: int = 1, pending: tuple[int, ...] = (),
) -> tuple[IndustryScores, Mock]:
    dates = tuple(date(2025, 1, 3) + timedelta(days=i) for i in range(periods * 6 + 5))
    codes = tuple(f"{i:06d}" for i in range(1, size + 1))
    boards = tuple("chinext" if i in (8, 9, 12, 13) else "main" for i in range(1, size + 1))
    industries = tuple("A" if i <= 6 else "B" if i <= 9 else "C" for i in range(1, size + 1))
    labels: list[int] = []
    rows: list[HistoryTrainingRow] = []
    for p in range(periods):
        for i in range(1, size + 1):
            labels.append(-1 if not p and i in pending else int(i <= 3 or i > 6))
        for shift in range(6):
            day = dates[p * 6 + shift]
            for i, code in enumerate(codes, 1):
                # T+1 affects the low only. The next four closes average exactly +1%, -5% or +3%.
                exits = (98, 100, 102, 104) if i <= 3 else (95,) * 4 if i <= 6 else (103,) * 4
                close = (100, 90, *exits)[shift]
                low = 50 if shift == 0 else 88 if shift == 1 else close - 1
                raw = None if p == 0 and i in pending and shift == 4 else close
                point = HistoryTrainingPoint(day, close, 1000, close, close, low, 100, raw_close_price=raw)
                board = "chinext" if i in (8, 9, 12, 13) else "main"
                rows.append(HistoryTrainingRow(code, day, board, industries[i - 1], point, "complete"))
    scores = IndustryScores(
        tuple(day for day in dates[:periods * 6:6] for _ in range(size)),
        codes * periods, industries * periods, boards * periods,
        np.tile(np.linspace(0, 1, size), periods), np.array(labels, dtype=np.int8),
        rank_raw=np.zeros(size * periods),
    )
    history = Mock()
    history.snapshot.calendar.open_dates = dates
    history.snapshot.listing_intervals = ()
    history.iter_training_rows.return_value = rows
    return scores, history


def _run(scores: IndustryScores, history: Mock) -> _Report:
    return RankReturnDiagnostics(scores, PublishedRankings(scores), history, _TARGET, _COSTS, lambda: None)


def test_board_replacements_are_distinct_from_raw_bands_and_matched_without_reuse() -> None:
    scores, history = _example()
    report = _run(scores, history)
    assert report["verified_rows"] == 21
    assert history.iter_training_rows.call_args.args[0] == frozenset(history.snapshot.calendar.open_dates[:6])
    day = cast(list[_Report], report["daily"])[0]
    assert day["tied_6_7"] is day["tied_20_21"] is True
    assert day["selected_from_7_20"] == 2
    assert cast(_Report, day["selected"])["ranks"] == [1, 2, 3, 4, 8, 9]
    assert cast(_Report, day["same_board"])["ranks"] == [7, 10, 11, 14, 12, 13]
    # 7 is already in industry B alongside seats 8 and 9. Only 10 and 11 fit the industry limit.
    assert cast(_Report, day["diversified"])["ranks"] == [1, 2, 10, 11, 8, 9]
    head = cast(_Report, report["first_six"])
    assert (head["hits"], head["drops"], head["worst_known_mae"]) == (3, 3, -0.12)
    assert head["gross"] == -0.02 and head["known_drop_sum"] == pytest.approx(-0.15)
    assert cast(_Report, report["next_minus_first"])["paired_delta"] == 0.05
    selected = cast(_Report, report["selected"])
    assert selected["gross"] == pytest.approx(0.04 / 6)
    assert cast(_Report, selected["net"])["cost_20bp"] == pytest.approx(0.04 / 6 - 0.002)
    assert cast(_Report, selected["net"])["cost_100bp"] == pytest.approx(0.04 / 6 - 0.01)
    candidate = cast(_Report, report["diversified"])
    assert candidate["hits"] == 6 and candidate["drops"] == 0 and candidate["at_target_days"] == 1
    assert candidate["paired_delta"] == pytest.approx(0.10 / 6)
    assert cast(_Report, candidate["without_best_industry"])["cost_20bp"] == pytest.approx(0.044 / 6)


def test_pending_unchanged_seat_excludes_that_day_from_paired_industry_attribution() -> None:
    scores, history = _example(periods=2, pending=(1,))
    report = _run(scores, history)
    candidate = cast(_Report, report["diversified"])
    assert candidate["paired_days"] == candidate["priced_days"] == 1
    assert candidate["gross"] is candidate["at_target_days"] is None
    assert candidate["pending"] == 1 and candidate["settled"] == 11
    assert cast(_Report, candidate["incoming"])["count"] == 4
    changes = cast(list[_Report], candidate["paired_industries"])
    assert sum(cast(int, cast(_Report, row["incoming"])["count"]) for row in changes) == 2
    for cost in _COSTS:
        contributions = [cast(dict[str, float], row["fixed_net_contribution"])[cost.scenario_id] for row in changes]
        assert sum(contributions) == pytest.approx(0.10 / 6)
    assert candidate["paired_delta"] == pytest.approx(0.10 / 6)


def test_unmatched_seats_stay_put_and_partial_bands_never_pass_for_full_groups() -> None:
    scores, history = _example(7)
    report = _run(scores, history)
    assert cast(_Report, report["next_minus_first"])["paired_days"] == 0
    assert cast(_Report, report["next_fourteen"])["vacant"] == 13
    candidate = cast(_Report, report["diversified"])
    assert candidate["unmatched"] == 1 and candidate["count"] == 4
    assert candidate["paired_delta"] is candidate["gross"] is None
    assert candidate["paired_industries"] == []
    day = cast(list[_Report], report["daily"])[0]
    assert cast(_Report, day["diversified"])["ranks"] == [1, 2, 7, 4]


def test_six_full_seats_cannot_be_compared_with_a_partial_band() -> None:
    scores, history = _example(13)
    report = _run(scores, history)
    assert cast(_Report, report["selected"])["count"] == 6
    assert cast(_Report, report["next_fourteen"])["priced_days"] == 0
    assert cast(_Report, report["next_minus_first"])["paired_delta"] is None
    assert cast(_Report, report["same_board"])["paired_days"] == 1


def test_reconstructed_exit_is_pending_and_a_missing_last_market_day_is_rejected() -> None:
    scores, history = _example(pending=(1,))
    rows = history.iter_training_rows.return_value
    point = replace(rows[84].point, raw_close_price=102, qfq_reconstruction_anchor=rows[-1].trade_date)
    rows[84] = replace(rows[84], point=point)
    selected = cast(_Report, _run(scores, history)["selected"])
    assert selected["pending"] == 1 and selected["gross"] is None
    del rows[-21:]
    with pytest.raises(RankEvidenceError, match="return_day_missing"):
        _run(scores, history)


def test_pending_candidates_do_not_get_replaced_and_missing_evidence_cannot_look_safe() -> None:
    scores, history = _example(pending=tuple(range(1, 22)))
    report = _run(scores, history)
    day = cast(list[_Report], report["daily"])[0]
    assert cast(_Report, day["diversified"])["ranks"] == [1, 2, 10, 11, 8, 9]
    candidate = cast(_Report, report["diversified"])
    assert candidate["pending"] == 6 and candidate["mae_known"] == 0
    assert candidate["expected_hits_settled"] is candidate["known_drop_sum"] is candidate["gross"] is None


def test_every_label_is_checked_even_after_rank_twenty_and_short_calendars_fail_closed(tmp_path: Path) -> None:
    scores, history = _example()
    labels = scores.labels.copy()
    labels[-1] = 0
    with pytest.raises(RankEvidenceError, match="return_label_mismatch"):
        _run(replace(scores, labels=labels), history)
    history.snapshot.calendar.open_dates = history.snapshot.calendar.open_dates[:5]
    with pytest.raises(RankEvidenceError, match="return_window_invalid"):
        _run(scores, history)
    with pytest.raises(ValueError, match="returns_require_sealed_samples"):
        _replay(RuntimeSettingsFixture(), "v2", tmp_path / "unused.sqlite3", rank_returns=True)
