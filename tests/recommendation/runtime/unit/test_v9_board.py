"""Independent local research boards, immutable replays and HTTP projections."""

from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import Mock
from zoneinfo import ZoneInfo

import pytest

from trader.entrypoints.cli import BuildParser
from trader.http_api.route_services import ProfiledWebServices, UnifiedWebServices
from trader.infra.settings import LoadRuntimeSettings
from trader.infra.settings.data_paths import DataPaths
from trader.recommendation.application.pipeline.freeze_publish.event_stream import UnifiedFreezeEventStream
from trader.recommendation.application.pipeline.freeze_publish.read_only_queries import UnifiedFreezeQueries
from trader.recommendation.application.research_boards import BoardView
from trader.recommendation.domain.outcomes.prediction_target import PredictionTarget
from trader.recommendation.domain.publication.models import Strategy
from trader.recommendation.domain.v9 import RankV9Candidates, V9Candidate, V9Ranking
from trader.recommendation.entrypoints.research_boards import ExecuteBoards
from trader.recommendation.infra.board_records import BoardRecordError, BoardRecords
from trader.recommendation.infra.derived_boards import BoardEngine
from trader.recommendation.infra.settings.loading import LoadStrategySettings
from trader.web import CreateApp

_ROOT = Path(__file__).resolve().parents[4]
_CLOSE = datetime(2026, 12, 28, 15, tzinfo=ZoneInfo("Asia/Shanghai"))
_DAY = _CLOSE.date()
_TARGET = PredictionTarget(Strategy.TOMORROW, 500)
_FIRST = V9Candidate(
    "600001", "样本", "main", "A", 10.0, 10000.0, _CLOSE, "observe_only", "limit", 0.01, 0.3, 0.2,
)


def _result() -> V9Ranking:
    return V9Ranking(
        _TARGET.strategy, _DAY, _TARGET.identity, _CLOSE, _CLOSE + timedelta(minutes=2),
        _CLOSE - timedelta(days=1), _DAY - timedelta(days=2), "a" * 64, "b" * 64,
        12, 1, RankV9Candidates((_FIRST,)),
    )


def _settings(tmp_path: Path):
    runtime = LoadRuntimeSettings(_ROOT / "config/runtime.json", offline=True)
    return replace(runtime, data_paths=DataPaths(tmp_path))


def _engine(tmp_path: Path, now: datetime) -> BoardEngine:
    runtime = _settings(tmp_path)
    strategy = LoadStrategySettings(runtime.strategy_config_path)
    return BoardEngine(runtime, strategy, runtime.sqlite_policy.for_medium("ssd"), lambda: now, v8_enabled=False)


def test_v9_rank_uses_lower_risk_exact_ties_and_board_limit() -> None:
    safer = replace(_FIRST, code="600002", predicted_return=0.0, risk_probability=0.1)
    ranked = RankV9Candidates((_FIRST, safer))
    assert [seat.score for seat in ranked] == [57.5, 42.5]
    assert ranked[1].safety_percentile == 100
    seats = RankV9Candidates(tuple(
        replace(_FIRST, code=f"{index:06d}", board="main" if index < 6 else "star") for index in reversed(range(9))
    ))
    assert [int(seat.code) for seat in seats] == [0, 1, 2, 3, 6, 7]
    assert [seat.score for seat in seats] == [50] * 6
    with pytest.raises(ValueError, match="v9_invalid_predictions"):
        RankV9Candidates((_FIRST, _FIRST))
    with pytest.raises(ValueError, match="v9_input_unavailable"):
        RankV9Candidates(())


def test_v9_immutable_strategy_records_and_invalid_evidence(tmp_path: Path) -> None:
    records = BoardRecords(tmp_path)
    board = _result()
    for invalid in (
        replace(board, generated_at=_CLOSE - timedelta(seconds=1)),
        replace(board, strategy=Strategy.D25), replace(board, source_cutoff=_DAY),
        replace(board, seats=(replace(board.seats[0], safety_percentile=100),)),
        replace(board, seats=(replace(board.seats[0], score=80.0),)),
    ):
        with pytest.raises(BoardRecordError, match="v9_record_invalid"):
            records.publish_v9(invalid)
    assert not tuple(tmp_path.iterdir())
    assert records.publish_v9(board) == board
    assert records.publish_v9(replace(board, source_hash="d" * 64)) == board
    assert records.read_v9(Strategy.D25, _DAY) is None
    assert records.dates(Strategy.TOMORROW, v9=True) == (_DAY,)
    assert not records.dates(Strategy.TOMORROW)


def test_v9_restart_without_weights_retains_original_history(tmp_path: Path) -> None:
    engine = _engine(tmp_path, _CLOSE + timedelta(hours=1))
    board = _result()
    BoardRecords(engine.root).publish_v9(board)
    assert "research-v9" in {worker._name for worker in engine.workers(lambda: (_DAY,))}
    engine.refresh_v9(lambda: (_DAY,))
    assert engine.queries.read(Strategy.D25).v9.status == "v9_model_missing"
    assert engine.queries.read(Strategy.TOMORROW).v9.result == board
    services = ProfiledWebServices(
        {"v1": UnifiedWebServices(Mock(spec=UnifiedFreezeQueries), UnifiedFreezeEventStream(), lambda: {})},
        "v1", long_profile="v1", boards=engine.queries.read, board_history=engine.history,
    )
    client = CreateApp(services=services).test_client()
    current = client.get("/api/research/boards/tomorrow").get_json()
    assert current["v8"]["status"] == "v8_disabled"
    assert current["v9"]["seats"][0]["predicted_return"] == 0.01
    assert current["v9"]["seats"][0]["risk_probability"] == 0.2
    assert "model_hash" not in current["v9"] and current["v9"]["frozen_at"] == board.generated_at.isoformat()
    url = "/api/freezes/tomorrow/"
    assert client.get(url + "dates?profile=v9&year=2026&month=12").get_json()["dates"] == [str(_DAY)]
    detail = client.get(url + f"history?profile=v9&date={_DAY}").get_json()
    assert detail["scoring_profile"] == "v9" and detail["freeze_kind"] == "close_fallback"
    assert detail["items"][0]["action"] == "observe"
    assert detail["items"][0]["scores"]["price_volume"]["predicted_return"] == 0.01
    assert detail["items"][0]["scores"]["price_volume"]["risk_probability"] == 0.2
    assert client.get(url + "current?profile=v9").status_code == 400
    later = _engine(tmp_path, _CLOSE + timedelta(days=1, hours=-5))
    later.refresh_v9(lambda: ())
    assert later.history.dates("v9", Strategy.TOMORROW) == (_DAY,)
    assert later.queries.read(Strategy.TOMORROW).v9.status == "calendar_unavailable"
    later.refresh_v9(lambda: (_DAY, _DAY + timedelta(days=1)))
    assert later.queries.read(Strategy.TOMORROW).v9.status == "v9_model_missing"


def test_v9_expiry_and_cross_session_isolation(tmp_path: Path) -> None:
    now = _CLOSE - timedelta(hours=1)
    engine = _engine(tmp_path, now)
    engine.refresh_v9(lambda: (_DAY,))
    assert engine.queries.read(Strategy.TOMORROW).v9.status == "v9_model_missing"
    assert not engine.root.exists()
    old = now - timedelta(minutes=50)
    result = replace(_result(), observed_at=old, generated_at=old)
    engine.queries.update_v9(_DAY, BoardView("live", _DAY, result), BoardView("preopen"))
    view = engine.queries.read(Strategy.TOMORROW).v9
    assert (view.status, view.failure) == ("stale", "v9_round_expired")
    with pytest.raises(ValueError, match="board_session_not_closed"):
        engine.closed_v9(Strategy.TOMORROW, (_DAY,), save=True)


def test_board_command_selected_training_and_read_only_comparison(tmp_path, monkeypatch, capsys) -> None:
    parser = BuildParser()
    runtime = _settings(tmp_path)
    engine = _engine(tmp_path, _CLOSE)
    train = Mock(return_value="trained")
    monkeypatch.setattr(engine.v9, "train", train)
    monkeypatch.setattr("trader.bootstrap.BuildBoardReplay", lambda runtime, root: (engine, (_DAY,)))
    assert ExecuteBoards(parser.parse_args(["train-v9", "d25"]), runtime) == 0
    assert train.call_args.args[0] is Strategy.D25
    assert "trained" in capsys.readouterr().out
    compare = ["research-boards", "--date", str(_DAY), "--lane", "v6", "--strategy", "d25", "--compare-v6"]
    assert ExecuteBoards(parser.parse_args([*compare, "--save"]), runtime) == 1
    assert "v6_comparison_read_only" in capsys.readouterr().out
    assert not engine.root.exists()
