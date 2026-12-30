"""Synthetic pre-heat ranking, supervised labels, and same-window research receipts."""

import json
import sys
from collections.abc import Generator
from dataclasses import replace
from datetime import date, timedelta
from hashlib import sha256
from io import BytesIO
from math import inf, nextafter
from pathlib import Path
from unittest.mock import Mock

import numpy as np
import pytest

from scripts.core.cli import ParseArguments
from scripts.training.models import tomorrow_rank_resolution as resolution
from scripts.training.models import tomorrow_rank_study as study
from scripts.training.models.tomorrow_rank_metrics import RankAdmission, RankComparison
from tests.helpers.shared.configuration import RuntimeSettingsFixture
from tests.training.study_settings import StudySettingsFixture
from trader.download.domain.history_revision import HistoryTrainingPoint, HistoryTrainingRow
from trader.recommendation.domain.market.models import Board
from trader.recommendation.domain.market.v3.tomorrow_features import BuildV3Signals
from trader.recommendation.domain.publication.models import Strategy
from trader.training.domain.evaluation.history_qualification import HistoryCoverage, HistoryDayQualification
from trader.training.domain.evaluation.study_inputs import StudyDay, StudySecurity
from trader.training.domain.evaluation.study_run import CalibrationReceipt, StudyRun
from trader.training.domain.evaluation.study_schedule import StudySplit
from trader.training.domain.evaluation.study_selection import StudyForecast, StudyRealization, StudySignal
from trader.training.infra.implementation_identity import TrainingImplementationIdentity
from trader.training.infra.research import study_fit
from trader.training.infra.research.study_history import StudyHistory
from trader.training.infra.research.study_trees import Relevance
from trader.training.infra.research_settings import LoadResearchPlan

_CONFIG = Path(__file__).resolve().parents[4] / "config"
_CALENDAR = tuple(date(2025, 3, 27) + timedelta(days=i) for i in range(-570, 29)) + tuple(
    date(2025, 5, 13) + timedelta(days=i) for i in range(206)
)


@pytest.mark.parametrize("edge,grade", [(-5.0, 1), (0.0, 2), (3.0, 3), (5.0, 4), (8.0, 5)])
def test_rank_matrix_keeps_the_original_side_of_each_edge(edge: float, grade: int) -> None:
    values = [nextafter(edge, -inf), edge, nextafter(edge, inf), 4.999999772727283, 5.0000001]
    returns = study_fit.AllocateStudyMatrix(len(values), _jobs().control).returns_pct
    returns[:] = values
    assert returns.tolist() == values
    edges = StudySettingsFixture().rank_edges(Strategy.TOMORROW)
    assert Relevance(edges, returns).tolist() == [grade - 1, grade, grade, 3, 4]


def _jobs() -> study.RankPlan:
    return study.BuildRankPlan(_CALENDAR, LoadResearchPlan(_CONFIG, _CONFIG / "strategy.json"))


def test_same_windows_and_terminal_isolation() -> None:
    jobs = _jobs()
    assert jobs.challenger == replace(jobs.control, algorithm="lambdarank_graded", change="algorithm")
    assert jobs.control.window == len(jobs.split.fitting) == 500
    assert len(jobs.split.early) == len(jobs.split.calibration) == 20
    assert len(jobs.split.evaluation) == 30
    with pytest.raises(ValueError, match="outside_development_period"):
        study.BuildRankPlan(_CALENDAR[:-1], LoadResearchPlan(_CONFIG, _CONFIG / "strategy.json"))
    with pytest.raises(ValueError, match="challenger_invalid"):
        study.BuildRankPlan(_CALENDAR, LoadResearchPlan(_CONFIG, _CONFIG / "strategy.json"), "lambdarank")


def test_resolution_folds_use_disjoint_evaluation_dates_and_leave_terminal_labels_blind() -> None:
    plan = LoadResearchPlan(_CONFIG, _CONFIG / "strategy.json")
    calendar = _CALENDAR[-800:]
    splits = resolution.ResolutionSplits(calendar, plan, 250)
    assert len(splits) == 3
    assert tuple(day for split in splits for day in split.evaluation) == calendar[-265:-205]
    for split in splits:
        periods = split.fitting, split.early, split.calibration, split.evaluation
        assert tuple(map(len, periods)) == (250, 20, 20, 20)
        assert all(calendar.index(right[0]) - calendar.index(left[-1]) == 6
                   for left, right in zip(periods[:-1], periods[1:], strict=True))
    with pytest.raises(ValueError, match="history_insufficient"):
        resolution.ResolutionSplits(calendar[-500:], plan, 250)


def test_resolution_uses_the_same_signal_window_and_units_as_the_production_ranker() -> None:
    prices = tuple(float(i) for i in range(1, 21))
    changes = np.diff(np.arange(1., 22.)) / np.arange(1., 21.)
    signals = BuildV3Signals(prices, (2.,) * 5, 21., 8.)
    assert signals == pytest.approx((21 / 20 - 1, 21 / 16 - 1, 4., changes.std()))
    gaps = BuildV3Signals(prices[:10] + (None,) + prices[11:], (0.,) * 5, 21., 8.)
    assert gaps[:2] == signals[:2] and gaps[2:] == (None, None)


def test_resolution_matches_features_by_code_and_does_not_select_by_next_day_availability() -> None:
    dates = _CALENDAR[:22]
    codes = ("600002", "000001")

    def rows() -> Generator[HistoryTrainingRow, None, None]:
        for index, day in enumerate(dates):
            for code in reversed(codes):
                if index == 21 and code == "000001":
                    continue
                close = 10. if index < 20 or code == "000001" else 11. if index == 20 else 12.
                point = HistoryTrainingPoint(
                    day, close, 100., raw_open=close, raw_close_price=close, raw_high=close, raw_low=close,
                    raw_volume=100., raw_amount=100.,
                )
                yield HistoryTrainingRow(code, day, "main", None, point, "complete")

    source = Mock()
    source.reader.iter_training_rows.return_value = rows()
    plan = LoadResearchPlan(_CONFIG, _CONFIG / "strategy.json")
    base, expanded = resolution._read_samples(source, codes, dates, plan, lambda: None)
    assert base.offsets == expanded.offsets == (0, 2)
    np.testing.assert_array_equal(expanded.codes, [1, 600002])
    assert isinstance(base.features, np.ndarray) and isinstance(expanded.features, np.ndarray)
    np.testing.assert_array_equal(base.features, expanded.features[:, :6])
    np.testing.assert_array_equal(expanded.labels, [np.nan, 2.])
    np.testing.assert_allclose(expanded.features[:, 6], [0., .1])


def test_resolution_counts_exact_top_ties_after_board_cap() -> None:
    raw = np.arange(7, dtype=float)
    probabilities = np.array([.0691] * 6 + [nextafter(.0691, 0.)])
    boards = np.array([0, 0, 0, 0, 0, 1, 1])
    measured = resolution.MeasureResolution(raw, probabilities, boards)
    assert measured == resolution.ResolutionMetrics(7, 7, 2, 6, False)
    boards[4] = 2
    assert resolution.MeasureResolution(raw, probabilities, boards).six_equal


def test_resolution_cli_cannot_write_signals_or_mix_challengers(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    ledger = tmp_path / "ledger.jsonl"
    arguments = ["worker", "--config", str(_CONFIG / "runtime.json"), "--resolution-sample", "512"]
    for extra in (["--signals-file", str(ledger)], ["--challenger", "rank_xendcg"]):
        monkeypatch.setattr(sys, "argv", arguments + extra)
        with pytest.raises(SystemExit):
            study.Main()
    capsys.readouterr()
    compare = Mock(return_value={"scope": "development_price_only_subsample"})
    monkeypatch.setattr(resolution, "CompareRankResolution", compare)
    monkeypatch.setattr(sys, "argv", arguments)
    assert study.Main() == 0
    assert compare.call_args.args[2] == 512
    assert not ledger.exists()


def test_public_entry_protects_the_signals_and_binds_script_sources(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    action = ["training", "models", "tomorrow-rank-study"]
    ledger = tmp_path / "ledger.jsonl"
    native = ["--config", str(_CONFIG / "runtime.json"), "--signals-file", str(ledger)]
    definition, args = ParseArguments([*action, "--", *native])
    assert definition.worker == study.__name__ and args.command_timeout_seconds == 10_860
    with pytest.raises(SystemExit):
        ParseArguments([*action, "--report", str(ledger), "--", *native])
    capsys.readouterr()
    monkeypatch.setattr(sys, "argv", ["worker", *args.native_arguments])
    ledger.write_bytes(b"existing")
    monkeypatch.setattr(study, "LoadRuntimeSettings", Mock(return_value=RuntimeSettingsFixture()))
    assert study.Main() == 1
    assert json.loads(capsys.readouterr().out)["summary"]["reason"] == "FileExistsError"
    assert ledger.read_bytes() == b"existing"
    primary, metrics = tmp_path / "tomorrow_rank_study.py", tmp_path / "tomorrow_rank_metrics.py"
    monkeypatch.setattr(study, "__file__", str(primary))
    primary.write_bytes(b"one")
    metrics.write_bytes(b"two")
    costs = tmp_path / "d25_market_metrics.py"
    costs.write_bytes(b"three")
    first = study.RankImplementationIdentity()
    metrics.write_bytes(b"four")
    second = study.RankImplementationIdentity()
    primary.write_bytes(b"five")
    third = study.RankImplementationIdentity()
    costs.write_bytes(b"six")
    assert len({first, second, third, study.RankImplementationIdentity()}) == 4


def test_research_receipts_recheck_the_training_sources(monkeypatch: pytest.MonkeyPatch) -> None:
    from scripts.training.models.tomorrow_selection_study import _implementation

    original = Path.read_bytes
    before = study.RankImplementationIdentity(), _implementation()

    def edited(path: Path) -> bytes:
        content = original(path)
        return content + b"\n" if path.name == "study_fit.py" else content

    monkeypatch.setattr(Path, "read_bytes", edited)
    try:
        assert study.RankImplementationIdentity() != before[0]
        assert _implementation() != before[1]
    finally:
        TrainingImplementationIdentity.cache_clear()


def test_full_ranking_includes_heat_reject_and_does_not_invent_incomplete_returns() -> None:
    jobs = _jobs()
    day = jobs.split.evaluation[0]
    codes = tuple(f"60000{i}" for i in range(5)) + ("688001", "688002", "688003", "688004")
    population = tuple((code, Board.MAIN if code.startswith("60") else Board.STAR, "A") for code in codes)
    outcomes = tuple(StudyRealization(code, code == codes[-1], 7.0 if code == codes[-1] else 0.0) for code in codes)
    signals = tuple(StudySignal(*item, 0.0, 0.5, None) for item in population)
    forecast = StudyForecast(day, 0, signals, outcomes, codes, population, (), ())
    challenger = signals[:-2] + (
        replace(signals[-2], probability=0.7), replace(signals[-1], probability=0.9),
    )
    receipt = CalibrationReceipt("production", 1.0, 1.0, False, 20, 100, 20, 0.1)
    ledger = BytesIO()

    def record(payload: bytes) -> None:
        ledger.write(payload)

    def compare(original: StudyForecast) -> dict[str, object]:
        return RankComparison(
            (jobs.control, jobs.challenger),
            (StudyRun((original,), (receipt,)), StudyRun((replace(original, signals=challenger),), (receipt,))),
            StudySplit((), (), (), (day,)), (day,), (0.002, 0.005, 0.01),
            (RankAdmission(day, codes[:-1], ()),), record,
            identity="b" * 64, check=lambda: None, challengers=(jobs.challenger.algorithm,),
        )

    actual = json.loads(json.dumps(compare(forecast), allow_nan=False))
    assert actual["full_population_net_return_ndcg_at_6"] == [0.0, 1.0]
    daily, = actual["daily"]
    assert daily["incoming_codes"] == ["688003"] and daily["outgoing_codes"] == ["688002"]
    for name in actual["order"]:
        stages = daily[name]["seat_summary"]["first_exit_or_selected"]
        assert stages["heat"]["hits"] == 1
        assert stages["selected"]["hits"] == 0
        assert sum(stage["count"] for stage in stages.values()) == len(codes)
    before, after = (json.loads(line) for line in ledger.getvalue().splitlines())
    assert before["competing_codes"] == ["600004", "688003"]
    assert after["rows"][-1][-3:] == [0.9, None, None]
    missing = replace(forecast, outcomes=outcomes[:-1] + (StudyRealization(codes[-1], None, None),))
    assert compare(missing)["full_population_net_return_ndcg_at_6"] is None


def _synthetic_history(monkeypatch: pytest.MonkeyPatch) -> None:
    def init(source: StudyHistory, *args: object, **kwargs: object) -> None:
        source.calendar = _CALENDAR
        source.universe_size = 8
        source.snapshot_hash = "d" * 64

    def days(source: StudyHistory, dates: tuple[date, ...], *, lookback: int) -> Generator[StudyDay, None, None]:
        for day in dates:
            bar = HistoryTrainingPoint(
                day, 100, 1_000_000, raw_volume=1000, raw_open=99, raw_high=102,
                raw_low=98, raw_close_price=100, raw_preclose=100,
            )
            rows = tuple(
                StudySecurity(
                    f"60000{i}", Board.MAIN,
                    (replace(bar, raw_volume=1000 + i, raw_preclose=90 if i == 7 else 100),),
                    "A", True, (4.999999772727283 if i == 4 else float(i)), None,
                ) for i in range(8)
            )
            yield StudyDay(day, rows, HistoryDayQualification(day, HistoryCoverage(8, 8, 8), company_hash="a" * 64))

    monkeypatch.setattr(StudyHistory, "__init__", init)
    monkeypatch.setattr(StudyHistory, "days", days)
    monkeypatch.setattr(StudyHistory, "check_publication", Mock())
    monkeypatch.setattr(study, "RequireHistoryRepackIdle", Mock())


def test_source_change_stops_before_fitting_or_writing_signals(monkeypatch: pytest.MonkeyPatch) -> None:
    _synthetic_history(monkeypatch)
    fit = Mock()
    monkeypatch.setattr(study, "RankImplementationIdentity", Mock(side_effect=("a" * 64, "b" * 64)))
    monkeypatch.setattr(study, "FitStudyScores", fit)
    output = BytesIO()
    with pytest.raises(ValueError, match="tomorrow_rank_implementation_changed"):
        study._run(_CONFIG / "runtime.json", RuntimeSettingsFixture(), inf, output)
    fit.assert_not_called()
    assert not output.getvalue()


@pytest.mark.parametrize("challenger", ("lambdarank_graded", "lambdarank_percentile", "rank_xendcg"))
def test_synthetic_pair_records_both_early_curves_and_the_pre_filter_signals(
    monkeypatch: pytest.MonkeyPatch, challenger: str,
) -> None:
    _synthetic_history(monkeypatch)
    output = BytesIO()
    summary = json.loads(json.dumps(study._run(
        _CONFIG / "runtime.json",
        RuntimeSettingsFixture(),
        inf,
        output,
        challenger,
    ), allow_nan=False))
    assert summary["inputs"]["lambdarank"] == summary["inputs"][challenger]
    inference = summary["comparison"]["fixed_six_inference"]
    assert len(inference["registered_challengers"]) == 3
    assert len(inference["not_evaluated_in_this_run"]) == 2
    assert challenger not in inference["not_evaluated_in_this_run"]
    for arm in ("lambdarank", challenger):
        early = summary["early_stopping"][arm]
        assert 1 <= early["best_iteration"] <= len(early["early_ndcg_at_6"]) <= 200
    assert summary["signal_evidence"] == {"sha256": sha256(output.getvalue()).hexdigest(), "lines": 60}
    lines = output.getvalue().splitlines()
    assert len(lines) == 60 and len(json.loads(lines[0])["rows"]) == 8
    assert summary["comparison"]["daily"][0]["model_population"] == 7
