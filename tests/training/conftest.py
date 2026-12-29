from collections.abc import Iterator

import pytest

from tests.helpers.shared.market_features import application_feature_factory as application_feature_factory
from tests.helpers.shared.worker_cleanup import StopFixtureWorkers
from trader.infra.workers import BoundedExecutor


@pytest.fixture
def training_worker_pool() -> Iterator[BoundedExecutor]:
    pool = BoundedExecutor(worker_count=5, queue_capacity=5, thread_name_prefix="test-training-worker")
    pool.start()
    try:
        yield pool
    finally:
        StopFixtureWorkers(pool)
