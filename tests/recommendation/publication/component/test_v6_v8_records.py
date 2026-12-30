import json
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from trader.infra.serialization.canonical_codec import CanonicalDigest, CanonicalText
from trader.recommendation.application.research_boards import V8Anchor, V8Close, V8Result
from trader.recommendation.domain.outcomes.prediction_target import PredictionTarget
from trader.recommendation.domain.publication.models import Strategy
from trader.recommendation.domain.v6_ranking import RankV6Candidates, V6Candidate, V6Ranking, V6Weights
from trader.recommendation.domain.v8 import V8Basket, V8Position
from trader.recommendation.infra.board_records import BoardRecordError, BoardRecords

_NOW = datetime(2026, 12, 28, 17, 45, tzinfo=ZoneInfo("Asia/Shanghai"))
_DAY = _NOW.date()
_TARGET = PredictionTarget(Strategy.TOMORROW, 500)
_WEIGHTS = V6Weights(local=0.125, logistic=0.125, lightgbm=0.25, lambdarank=0.5, tcn=0.0)
_WITH_V5 = V6Weights(local=0.2, logistic=0.2, lightgbm=0.2, lambdarank=0.2, tcn=0.2)


def _ranking(weights: V6Weights = _WEIGHTS) -> V6Ranking:
    source = f"freeze:tomorrow:{_DAY}:local:1:target:{_TARGET.identity}:profile:"
    first = V6Candidate(
        "600123", "main", "C35", 6.2, 5e8, _NOW, 46.5, 0.1, 0.45, 0.03, 3.0, "observe_only", None,
        v5_probability=0.0 if weights.tcn else None,
        voter_downside=(0.2, 0.3, 0.5), voter_neutral=(0.7, 0.25, 0.47),
    )
    candidates = (first, replace(first, code="600124", v5_probability=0.3)) if weights.tcn else (first,)
    result = RankV6Candidates(
        candidates, strategy=_TARGET.strategy, trade_date=_DAY, observed_at=_NOW,
        population_count=190, source_counts=(42, 49, 48, 51) if weights.tcn else (42, 49, 48),
        source_versions=tuple(source + profile for profile in weights.profiles), weights=weights,
    )
    return replace(result, generated_at=_NOW + timedelta(days=1))


def _daily() -> V8Result:
    basket = V8Basket((V8Position("600001", "C35", 1, -0.04, 1.0, "new_entry", 15.6),), (), 1000)
    anchor = V8Anchor("600001", "样本", "main", _NOW, 2.0)
    close = V8Close("c" * 64, None, (anchor,), _TARGET.identity, PredictionTarget(Strategy.D25, 100).identity)
    return V8Result(_DAY, _NOW, _NOW + timedelta(seconds=1), "a" * 64, None, basket, close)


def test_v6_first_winner_is_bound_to_strategy_day_and_prediction_target(tmp_path: Path) -> None:
    records = BoardRecords(tmp_path)
    ranking = _ranking()
    assert records.read_v6(_TARGET, _DAY) is None
    with pytest.raises(BoardRecordError, match="v6_record_invalid"):
        records.publish_v6(PredictionTarget(Strategy.TOMORROW, 400), ranking)
    assert not tuple(tmp_path.iterdir())
    assert records.publish_v6(_TARGET, ranking) == ranking
    later = replace(_ranking(_WITH_V5), population_count=200)
    assert BoardRecords(tmp_path).publish_v6(_TARGET, later) == ranking
    assert BoardRecords(tmp_path).read_v6(_TARGET, _DAY) == ranking
    assert records.read_v6_history(Strategy.TOMORROW, _DAY) == (ranking, _TARGET)
    assert records.read_v6(PredictionTarget(Strategy.D25, 100), _DAY) is None
    with pytest.raises(BoardRecordError, match="v6_record_invalid"):
        records.read_v6(PredictionTarget(Strategy.TOMORROW, 400), _DAY)
    with pytest.raises(BoardRecordError, match="v6_record_invalid"):
        records.publish_v6(PredictionTarget(Strategy.D25, 100), ranking)


def test_v6_evidence_without_weights_stays_read_only(tmp_path: Path) -> None:
    records = BoardRecords(tmp_path)
    ranking = records.publish_v6(_TARGET, _ranking())
    path = tmp_path / "v6/tomorrow/2026-12-28.json"
    saved = json.loads(path.read_bytes())
    raw = saved["payload"]["result"]
    del raw["weights"], raw["generated_at"], raw["percentile_count"]
    saved["sha256"] = CanonicalDigest(saved["payload"])
    original = CanonicalText(saved).encode()
    path.write_bytes(original)
    historical = replace(ranking, weights=None, generated_at=None, percentile_count=None)
    assert records.read_v6(_TARGET, _DAY) == historical
    assert records.publish_v6(_TARGET, _ranking(_WITH_V5)) == historical
    assert path.read_bytes() == original
    with pytest.raises(BoardRecordError, match="v6_record_invalid"):
        BoardRecords(tmp_path / "new").publish_v6(_TARGET, historical)
    assert not (tmp_path / "new").exists()


def test_v6_preserves_exact_order_when_float_scores_coincide(tmp_path: Path) -> None:
    weights = V6Weights(local=0.4, logistic=0.4, lightgbm=0.1, lambdarank=0.09999999999999999, tcn=1e-17)
    ranking = _ranking(weights)
    assert [(seat.code, seat.score) for seat in ranking.seats] == [("600124", 50.0), ("600123", 50.0)]
    assert BoardRecords(tmp_path).publish_v6(_TARGET, ranking) == ranking
    assert BoardRecords(tmp_path).read_v6(_TARGET, _DAY) == ranking


def test_historical_v6_without_votes_stays_readable_and_cannot_be_republished(tmp_path: Path) -> None:
    records = BoardRecords(tmp_path)
    ranking = records.publish_v6(_TARGET, _ranking())
    path = tmp_path / "v6/tomorrow/2026-12-28.json"
    document = json.loads(path.read_bytes())
    raw = document["payload"]["result"]
    del raw["veto_count"], raw["generated_at"], raw["percentile_count"]
    for item in raw["seats"]:
        del item["voter_downside"], item["voter_neutral"]
    document["sha256"] = CanonicalDigest(document["payload"])
    original = CanonicalText(document).encode()
    path.write_bytes(original)
    seat = replace(ranking.seats[0], voter_downside=(), voter_neutral=())
    old = replace(ranking, seats=(seat,), veto_count=None, generated_at=None, percentile_count=None)
    assert records.read_v6(_TARGET, _DAY) == old
    assert records.publish_v6(_TARGET, _ranking()) == old
    assert path.read_bytes() == original
    with pytest.raises(BoardRecordError, match="v6_record_invalid"):
        BoardRecords(tmp_path / "new").publish_v6(_TARGET, old)


def test_complete_veto_is_an_empty_frozen_board(tmp_path: Path) -> None:
    records = BoardRecords(tmp_path)
    empty = replace(_ranking(), veto_count=1, seats=())
    assert records.publish_v6(_TARGET, empty) == empty
    assert BoardRecords(tmp_path).read_v6(_TARGET, _DAY) == empty
    assert records.publish_v6(_TARGET, _ranking()) == empty


def test_v6_historical_veto_keeps_original_percentiles_and_no_generation_time(tmp_path: Path) -> None:
    records = BoardRecords(tmp_path)
    ranking = _ranking()
    for invalid in (
        replace(ranking, generated_at=None),
        replace(ranking, generated_at=_NOW - timedelta(seconds=1)),
        replace(ranking, percentile_count=0),
        replace(ranking, common_count=2, veto_count=1, percentile_count=1),
    ):
        with pytest.raises(BoardRecordError, match="v6_record_invalid"):
            records.publish_v6(_TARGET, invalid)
    survivor = replace(ranking.seats[0], score=100, local_percentile=100, v1_percentile=100,
                       v2_percentile=100, v3_percentile=100)
    fixed = replace(ranking, common_count=2, veto_count=1, percentile_count=2, seats=(survivor,))
    assert records.publish_v6(_TARGET, fixed) == fixed
    path = tmp_path / "v6/tomorrow/2026-12-28.json"
    saved = json.loads(path.read_bytes())
    raw = saved["payload"]["result"]
    del raw["generated_at"], raw["percentile_count"]
    saved["sha256"] = CanonicalDigest(saved["payload"])
    path.write_bytes(CanonicalText(saved).encode())
    with pytest.raises(BoardRecordError, match="v6_record_invalid"):
        records.read_v6_history(Strategy.TOMORROW, _DAY)
    raw["seats"][0].update(score=50.0, local_percentile=50.0, v1_percentile=50.0,
                           v2_percentile=50.0, v3_percentile=50.0)
    saved["sha256"] = CanonicalDigest(saved["payload"])
    original = CanonicalText(saved).encode()
    path.write_bytes(original)
    old = replace(ranking, common_count=2, veto_count=1, generated_at=None, percentile_count=None)
    assert records.read_v6_history(Strategy.TOMORROW, _DAY) == (old, _TARGET)
    assert records.publish_v6(_TARGET, ranking) == old
    assert path.read_bytes() == original
    with pytest.raises(BoardRecordError, match="v6_record_invalid"):
        BoardRecords(tmp_path / "new").publish_v6(_TARGET, old)


@pytest.mark.parametrize("change", ["weights", "source", "count", "probability", "percentile", "score", "disabled"])
def test_v6_binds_v5_evidence_to_weights_even_with_valid_digest(tmp_path: Path, change: str) -> None:
    records = BoardRecords(tmp_path)
    ranking = _ranking(_WEIGHTS if change == "disabled" else _WITH_V5)
    assert records.publish_v6(_TARGET, ranking) == ranking
    assert BoardRecords(tmp_path).read_v6(_TARGET, _DAY) == ranking
    path = tmp_path / "v6/tomorrow/2026-12-28.json"
    saved = json.loads(path.read_bytes())
    raw = saved["payload"]["result"]
    if change == "weights":
        raw["weights"]["tcn"] = 0.25
    elif change == "source":
        raw["source_versions"][3] = raw["source_versions"][2]
    elif change == "count":
        raw["source_counts"][3] = True
    elif change == "probability":
        del raw["seats"][0]["v5_probability"]
    elif change == "percentile":
        raw["seats"][0]["v5_percentile"] = 99.5
    elif change == "score":
        raw["weights"].update(lambdarank=0.1, tcn=0.3)
    else:
        raw["seats"][0].update(v5_probability=0.3, v5_percentile=50.0)
    saved["sha256"] = CanonicalDigest(saved["payload"])
    path.write_bytes(CanonicalText(saved).encode())
    with pytest.raises(BoardRecordError, match="v6_record_invalid"):
        records.read_v6(_TARGET, _DAY)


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
    with pytest.raises(BoardRecordError, match="v8_record_invalid"):
        records.publish_v8(replace(daily, close=None))
    with pytest.raises(BoardRecordError, match="v8_record_invalid"):
        records.publish_v8(replace(daily, close=replace(daily.close, signal_at=_NOW)))
    with pytest.raises(BoardRecordError, match="v8_record_invalid"):
        records.publish_v8(replace(daily, close=replace(daily.close, anchors=())))
    assert records.read_v8(_DAY) is None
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
