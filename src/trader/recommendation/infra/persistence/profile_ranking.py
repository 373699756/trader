"""One durable, immutable set of admitted profile orders per trading day and target."""

from __future__ import annotations

import json
import logging
import sqlite3
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path

from trader.infra.serialization.canonical_codec import CanonicalDigest, CanonicalText
from trader.infra.sqlite_connection import (
    EnsureSQLiteSchema,
    SQLiteConnectionOptions,
    SQLiteSchema,
    SQLiteSession,
    SQLiteTransaction,
)
from trader.recommendation.application.runtime.schedule import ShanghaiNow
from trader.recommendation.domain.evidence.seat_review import ReviewFinding
from trader.recommendation.domain.publication.freeze_identity import FreezeItemPayload
from trader.recommendation.domain.publication.models import Strategy
from trader.recommendation.domain.scoring.profile_identity import ParseScoringProfile
from trader.recommendation.domain.selection.profile_ranking import RankingDecision, RankingLock
from trader.recommendation.infra.persistence.freeze_record_codec import DecodeFreezeItem

_SCHEMA = SQLiteSchema((
    """CREATE TABLE profile_orders (
           day TEXT NOT NULL, strategy TEXT NOT NULL, profile TEXT NOT NULL,
           evidence TEXT NOT NULL, digest TEXT NOT NULL, PRIMARY KEY(day,strategy,profile)
    )""",
))


def _encode(lock: RankingLock) -> str:
    return CanonicalText({
        "at": lock.at, "model": lock.model, "digest": lock.evidence, "decision": lock.decision,
        "items": tuple(FreezeItemPayload(item) for item in lock.items),
    })


def _decode(day: date, strategy: str, profile: str, evidence: str, digest: str) -> RankingLock:
    raw = json.loads(evidence)
    decision = raw["decision"]
    lock = RankingLock(
        Strategy(strategy), ShanghaiNow(datetime.fromisoformat(raw["at"])), raw["model"], raw["digest"],
        RankingDecision(
            ParseScoringProfile(profile), tuple(ReviewFinding(**row) for row in decision["findings"]),
            tuple(decision["order"]),
        ),
        tuple(DecodeFreezeItem(item) for item in raw["items"]),
    )
    if lock.at.date() != day or digest != CanonicalDigest((strategy, evidence)) or evidence != _encode(lock):
        raise ValueError("ranking_receipt_invalid")
    return lock


@dataclass(frozen=True, slots=True)
class SQLiteProfileRankings:
    path: Path

    def save(self, locks: tuple[RankingLock, ...]) -> None:
        try:
            with SQLiteSession(self.path, SQLiteConnectionOptions(timeout_seconds=2)) as db, SQLiteTransaction(db, immediate=True):
                EnsureSQLiteSchema(db, _SCHEMA, allow_create=True, exact=True)
                for lock in locks:
                    evidence = _encode(lock)
                    db.run(
                        "INSERT INTO profile_orders VALUES (?,?,?,?,?)",
                        (lock.at.date().isoformat(), lock.strategy.value, lock.decision.profile,
                         evidence, CanonicalDigest((lock.strategy.value, evidence))),
                    )
        except sqlite3.Error as exc:
            raise OSError("profile_ranking_not_saved") from exc

    def read(self, day: date) -> tuple[RankingLock, ...]:
        if not self.path.exists():
            return ()
        try:
            options = SQLiteConnectionOptions(read_only=True, timeout_seconds=2)
            with SQLiteSession(self.path, options) as db:
                EnsureSQLiteSchema(db, _SCHEMA, allow_create=False, exact=True)
                orders = []
                for strategy, profile, evidence, digest in db.run(
                    "SELECT strategy,profile,evidence,digest FROM profile_orders WHERE day=?", (day.isoformat(),)
                ):
                    try:
                        orders.append(_decode(day, strategy, profile, evidence, digest))
                    except (TypeError, KeyError, ValueError, OverflowError, RecursionError):
                        logging.getLogger(__name__).error("invalid profile ranking receipt day=%s", day)
                return tuple(orders)
        except (sqlite3.Error, TypeError, KeyError, ValueError, OverflowError, RecursionError) as exc:
            raise OSError("profile_ranking_unavailable") from exc
