import json
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from trader.infra.serialization.canonical_codec import CanonicalDigest, CanonicalText
from trader.recommendation.application.research_boards import V8Result
from trader.recommendation.domain.outcomes.prediction_target import PredictionTarget
from trader.recommendation.domain.publication.models import Strategy
from trader.recommendation.domain.v6_ranking import RankV6Candidates, V6Candidate, V6Ranking
from trader.recommendation.domain.v8 import V8Basket, V8Position
from trader.recommendation.infra.board_records import BoardRecordError, BoardRecords

_NOW = datetime(2026, 12, 28, 17, 45, tzinfo=ZoneInfo("Asia/Shanghai"))
_DAY = _NOW.date()
_TARGET = PredictionTarget(Strategy.TOMORROW, 500)


def _ranking() -> V6Ranking:
    source = f"freeze:tomorrow:{_DAY}:local:1:target:{_TARGET.identity}:profile:"
    candidates = (
        V6Candidate(
            "600123", "main", "C35", 6.2, 5e8, _NOW, 46.5, 0.1, 0.45, 0.03, 3.0, "observe_only", None,
        ),
    )
    return RankV6Candidates(
        candidates, strategy=_TARGET.strategy, trade_date=_DAY, observed_at=_NOW,
        population_count=190, source_counts=(42, 49, 48),
        source_versions=(source + "v1", source + "v2", source + "v3"),
    )


def _daily() -> V8Result:
    basket = V8Basket((V8Position("600001", "C35", 1, -0.04, 1.0, "new_entry", 15.6),), (), 1000)
    return V8Result(_DAY, _NOW, _NOW + timedelta(seconds=1), "a" * 64, None, basket)


def test_v6_first_winner_is_bound_to_strategy_day_and_prediction_target(tmp_path: Path) -> None:
    records = BoardRecords(tmp_path)
    ranking = _ranking()
    assert records.read_v6(_TARGET, _DAY) is None
    with pytest.raises(BoardRecordError, match="v6_record_invalid"):
        records.publish_v6(PredictionTarget(Strategy.TOMORROW, 400), ranking)
    assert not tuple(tmp_path.iterdir())
    assert records.publish_v6(_TARGET, ranking) == ranking
    later = replace(ranking, population_count=200)
    assert BoardRecords(tmp_path).publish_v6(_TARGET, later) == ranking
    assert BoardRecords(tmp_path).read_v6(_TARGET, _DAY) == ranking
    assert records.read_v6(PredictionTarget(Strategy.D25, 100), _DAY) is None
    with pytest.raises(BoardRecordError, match="v6_record_invalid"):
        records.read_v6(PredictionTarget(Strategy.TOMORROW, 400), _DAY)
    with pytest.raises(BoardRecordError, match="v6_record_invalid"):
        records.publish_v6(PredictionTarget(Strategy.D25, 100), ranking)


def test_v6_rejects_invalid_receipts_without_overwriting(tmp_path: Path) -> None:
    records = BoardRecords(tmp_path)
    records.publish_v6(_TARGET, _ranking())
    path = tmp_path / "v6/tomorrow/2026-12-28.json"
    saved = json.loads(path.read_bytes())
    saved["payload"]["result"]["seats"][0]["local_score"] = 75.0
    invalid = CanonicalText(saved).encode()
    path.write_bytes(invalid)
    with pytest.raises(BoardRecordError, match="v6_record_invalid"):
        records.publish_v6(_TARGET, _ranking())
    assert path.read_bytes() == invalid


def test_v8_restart_reads_last_strictly_earlier_basket_and_preserves_winner(tmp_path: Path) -> None:
    records = BoardRecords(tmp_path)
    assert records.previous_v8(_DAY) is None
    daily = _daily()
    records.publish_v8(daily)
    records.publish_v8(replace(daily, source_hash="b" * 64))
    assert BoardRecords(tmp_path).read_v8(_DAY) == daily
    assert records.previous_v8(_DAY) is None
    assert BoardRecords(tmp_path).previous_v8(_DAY + timedelta(days=1)) == daily
    path = tmp_path / "v8/2026-12-28.json"
    path.write_bytes(b"{")
    with pytest.raises(BoardRecordError, match="v8_record_invalid"):
        records.previous_v8(_DAY + timedelta(days=1))
    with pytest.raises(BoardRecordError, match="v8_record_invalid"):
        records.publish_v8(daily)
    assert path.read_bytes() == b"{"


@pytest.mark.parametrize("change", ["weight_identity", "bool_rank", "extra_field", "wrong_day"])
def test_v8_verifies_model_and_typed_values_even_with_valid_digest(tmp_path: Path, change: str) -> None:
    records = BoardRecords(tmp_path)
    records.publish_v8(_daily())
    path = tmp_path / "v8/2026-12-28.json"
    saved = json.loads(path.read_bytes())
    payload = saved["payload"]
    if change == "weight_identity":
        payload["identity"] = "b" * 64
    elif change == "bool_rank":
        payload["result"]["basket"]["positions"][0]["rank"] = True
    elif change == "extra_field":
        payload["result"]["unknown"] = None
    else:
        payload["result"]["trade_date"] = "2026-12-27"
    saved["sha256"] = CanonicalDigest(payload)
    path.write_bytes(CanonicalText(saved).encode())
    with pytest.raises(BoardRecordError, match="v8_record_invalid"):
        records.read_v8(_DAY)
