from __future__ import annotations

import json

import pytest

from tests.helpers.training.research.application.historical_extraction import (
    HistoricalEvaluator,
    HistoricalExtractionPort,
)
from tests.helpers.training.research.application.historical_ports import TRADE_DATE
from trader.training.application.extraction import HistoricalExtractor
from trader.training.infra.research.historical_partitions import (
    HistoricalPartitionConflictError,
    PolarsHistoricalPartitionSnapshot,
)


def test_polars_partition_and_top_manifest_are_immutable_and_verifiable(tmp_path) -> None:
    extraction = HistoricalExtractor(HistoricalExtractionPort(), HistoricalEvaluator()).extract()
    evidence = PolarsHistoricalPartitionSnapshot(tmp_path)

    first = evidence.write_extraction(extraction)
    second = evidence.write_extraction(extraction)

    assert first == second
    assert evidence.verify_extraction()["extraction_hash"] == extraction.content_hash
    assert evidence.verify_day(TRADE_DATE).day_hash == extraction.days[0].content_hash
    manifest = json.loads((tmp_path / "2026-08-10" / "manifest.json").read_text(encoding="utf-8"))
    assert len(manifest["content_hash"]) == 64
    assert {item["path"] for item in manifest["files"]} >= {
        "candidates.parquet",
        "board_coverage.parquet",
        "daily_bars.parquet",
        "evaluated_candidates.parquet",
        "hard_filter_aggregates.parquet",
        "minute_bars.parquet",
        "adjustment_windows.parquet",
        "settlements.parquet",
        "proofs.parquet",
    }

    conflicting = HistoricalExtractor(HistoricalExtractionPort(), HistoricalEvaluator(61.0)).extract()
    with pytest.raises(HistoricalPartitionConflictError):
        evidence.write_extraction(conflicting)


def test_partition_verification_rejects_tampered_file_and_top_manifest(tmp_path) -> None:
    extraction = HistoricalExtractor(HistoricalExtractionPort(), HistoricalEvaluator()).extract()
    evidence = PolarsHistoricalPartitionSnapshot(tmp_path)
    evidence.write_extraction(extraction)

    parquet = tmp_path / "2026-08-10" / "candidates.parquet"
    parquet.write_bytes(parquet.read_bytes() + b"tampered")
    with pytest.raises(HistoricalPartitionConflictError, match="file verification"):
        evidence.verify_day(TRADE_DATE)

    manifest_path = tmp_path / "extraction-manifest.json"
    payload = json.loads(manifest_path.read_text(encoding="utf-8"))
    payload["status"] = "extracted"
    manifest_path.write_text(json.dumps(payload), encoding="utf-8")
    with pytest.raises(HistoricalPartitionConflictError, match="hash mismatch"):
        evidence.verify_extraction()
