from __future__ import annotations

from hashlib import sha256

from tests.helpers.recommendation.publication.freeze_identity import NOW, BuildScoredFreeze
from trader.infra.cache import BoundedLruCache
from trader.infra.cache_contracts import CacheDatasetPolicy, CacheGroupPolicy, CachePolicy
from trader.recommendation.domain.publication.freeze_identity import CommittedFreezeRecord
from trader.recommendation.domain.publication.models import Strategy
from trader.recommendation.infra.persistence.freeze_record_codec import CommittedRecordBytes
from trader.recommendation.infra.persistence.freeze_records import SQLiteFreezeRecords


def SeedHistoricalRecord(records: SQLiteFreezeRecords, record: CommittedFreezeRecord) -> None:
    """Reproduce a row persisted before three-class probabilities were introduced."""
    payload = CommittedRecordBytes(record)
    with records._connect(write=True) as connection:
        records._insert(connection, record, payload, sha256(payload).digest())


def BuildCommittedRecord(strategy: Strategy = Strategy.TOMORROW, *, sequence: int = 1) -> CommittedFreezeRecord:
    return CommittedFreezeRecord(BuildScoredFreeze(strategy, sequence=sequence), NOW, "scheduled")


def BuildFreezeReadCache(*, capacity: int = 72, group_bytes: int = 1_000_000) -> BoundedLruCache[object]:
    policy = CachePolicy(
        datasets={
            dataset: CacheDatasetPolicy(
                86400,
                86400,
                None,
                None,
                60,
                capacity,
                "projection",
                False,
            )
            for dataset in ("published_recommendation_view", "published_date_index")
        },
        groups={"projection": CacheGroupPolicy(group_bytes)},
        unallocated_bytes=0,
        total_bytes=group_bytes,
        runtime_reserve_bytes=1024,
        pool_total_bytes=group_bytes + 1024,
        estimator="canonical_json_utf8",
    )
    return BoundedLruCache(policy, wall_clock=lambda: NOW)
