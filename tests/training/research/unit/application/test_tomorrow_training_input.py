from dataclasses import dataclass
from datetime import date

from trader.download.infra.price_columns import PublishedTrainingFields
from trader.training.application.tomorrow_training_input import (
    VerifyTomorrowTrainingInputPort,
)
from trader.training.domain.daily_training_input import FrozenDailyInputDescriptor


@dataclass
class _FrozenPort:
    descriptor: FrozenDailyInputDescriptor
    describe_calls: int = 0

    def describe_frozen_daily_input(self) -> FrozenDailyInputDescriptor:
        self.describe_calls += 1
        return self.descriptor


def test_use_case_reads_only_descriptor_and_returns_hash_bound_compatibility() -> None:
    descriptor = FrozenDailyInputDescriptor(
        manifest_hash="a" * 64,
        source_identity="baostock_daily_core",
        source_cutoff=date(2026, 8, 31),
        requested_sessions=2000,
        primary_key=("code", "trade_date"),
        fields=PublishedTrainingFields(),
        raw_qfq_layout="same_row",
        row_hash_algorithm="sha256",
        frozen=True,
    )
    port = _FrozenPort(descriptor)

    report = VerifyTomorrowTrainingInputPort(
        port,
        expected_manifest_hash=descriptor.manifest_hash,
        expected_source_cutoff=descriptor.source_cutoff,
    )

    assert report.status == "compatible"
    assert report.parent_manifest_hash == descriptor.manifest_hash
    assert port.describe_calls == 1
    assert not hasattr(port, "rows")
    assert not hasattr(report, "predictions")
    assert not hasattr(report, "returns")
