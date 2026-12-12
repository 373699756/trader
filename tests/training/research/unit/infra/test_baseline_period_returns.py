"""Read D25 returns only from a self-consistent, complete settlement."""

import hashlib
import json
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

import pytest

from tests.helpers.shared.configuration import SQLitePolicyFixture
from tests.helpers.training.research.baseline_freezes import WriteBaselineFreeze
from trader.infra.settings.data_paths import DataPaths
from trader.infra.sqlite_connection import SQLiteSession, SQLiteTransaction
from trader.recommendation.application.ports.outcomes import OutcomeEvidenceConflictError
from trader.recommendation.domain.outcomes.models import D25CloseEvidence, D25RecommendationOutcome, OutcomeTarget
from trader.recommendation.domain.outcomes.prediction_target import PredictionTarget
from trader.recommendation.domain.outcomes.target_outcome import TargetOutcome
from trader.recommendation.domain.publication.models import Strategy
from trader.recommendation.infra.persistence.freeze_records import SQLiteFreezeRecords
from trader.recommendation.infra.persistence.outcome_evidence_index import SQLiteOutcomeEvidenceIndex

_DAY = date(2026, 8, 17)
_TARGET = PredictionTarget(Strategy.D25, 125)


def _index(root: Path) -> SQLiteOutcomeEvidenceIndex:
    paths = DataPaths(root)
    policy = SQLitePolicyFixture()
    records = SQLiteFreezeRecords(paths.recommendation("v3") / "freeze.sqlite3", sqlite_policy=policy)
    return SQLiteOutcomeEvidenceIndex(paths.research("v3"), records, sqlite_policy=policy)


def test_returns_use_the_comparable_signal_close_and_an_exact_threshold(tmp_path: Path) -> None:
    record = WriteBaselineFreeze(
        tmp_path, "v3", Strategy.D25, _DAY, target=_TARGET, probabilities=(0.82,), outcomes=(TargetOutcome.PENDING,),
    )
    index = _index(tmp_path)
    assert index.target_outcomes(record.version, Strategy.D25, _TARGET.identity) == ()
    target = OutcomeTarget(record.version, Strategy.D25, _DAY.isoformat(), "600001", 100.0, None,
                           prediction_target=_TARGET.identity)
    prices = D25CloseEvidence(
        "600001", _DAY, (date(2026, 8, 19), date(2026, 8, 20), date(2026, 8, 21), date(2026, 8, 24)),
        "fixture", Decimal(100), Decimal(10), (Decimal("9.50"), Decimal(10), Decimal("10.1"), Decimal("10.9")),
    )
    index.save_d25_outcomes((
        D25RecommendationOutcome(target, prices, TargetOutcome.HIT, record.committed_at + timedelta(days=7)),
    ))
    outcome, = index.target_outcomes(record.version, Strategy.D25, _TARGET.identity)
    assert outcome.d25_returns_pct == (-5.0, 0.0, 1.0, 9.0)
    assert outcome.actual_return_pct == 1.25 and outcome.label is TargetOutcome.HIT


@pytest.mark.parametrize("field,value", (
    ("snapshot_id", "other-freeze"),
    ("recommend_date", "2026-08-16"),
    ("stock_code", "600002"),
    ("strategy", "tomorrow"),
    ("prediction_target", PredictionTarget(Strategy.D25, 100).identity),
    ("horizon", 2),
    ("status", "pending"),
    ("label", "miss"),
    ("actual_return_pct", 1.249999),
    ("signal_close", "0"),
    ("signal_close", "1E-10000"),
    ("sample_dates", ["2026-08-19", "2026-08-21", "2026-08-20", "2026-08-22"]),
    ("sample_dates", ["2026-08-17", "2026-08-19", "2026-08-20", "2026-08-21"]),
    ("future_closes", ["101.25", "101.25", "101.25"]),
    ("future_closes", ["101.25", "101.25", "101.25", "NaN"]),
    ("future_closes", ["101.25", "101.25", "101.25", "102"]),
))
def test_valid_checksum_does_not_hide_conflicting_settlement(tmp_path: Path, field: str, value: object) -> None:
    record = WriteBaselineFreeze(tmp_path, "v3", Strategy.D25, _DAY, target=_TARGET, probabilities=(0.82,))
    database = DataPaths(tmp_path).research("v3") / "outcomes.sqlite3"
    with SQLiteSession(database, sqlite_policy=SQLitePolicyFixture()) as connection, SQLiteTransaction(connection):
        payload = json.loads(connection.run("SELECT record_bytes FROM recommendation_outcomes").require_one()[0])
        payload[field] = value
        changed = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
        connection.run(
            "UPDATE recommendation_outcomes SET record_bytes=?, record_hash=?",
            (changed, hashlib.sha256(changed).digest()),
        )
    with pytest.raises(OutcomeEvidenceConflictError):
        _index(tmp_path).target_outcomes(record.version, Strategy.D25, _TARGET.identity)
