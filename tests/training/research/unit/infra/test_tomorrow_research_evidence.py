from __future__ import annotations

import hashlib
import json
from datetime import date

import pytest

from trader.training.application.tomorrow_research_evidence import (
    TomorrowResearchEvidenceGraph,
    TomorrowResearchEvidencePartitionRef,
    TomorrowResearchEvidenceRef,
    TomorrowResearchResourceProbe,
    TomorrowResearchStageHandoff,
)
from trader.training.application.tomorrow_research_orchestrator import (
    TomorrowResearchOrchestrator,
    TomorrowResearchPrerequisiteStatus,
)
from trader.training.domain.evaluation.research_identity import CanonicalResearchHash
from trader.infra.serialization.canonical_codec import CanonicalText
from trader.training.infra.research.tomorrow_research_evidence import (
    TomorrowResearchEvidenceIndex,
    TomorrowResearchEvidenceIndexError,
)


def _handoff() -> TomorrowResearchStageHandoff:
    return TomorrowResearchStageHandoff(
        stage="resource_probe",
        parent_graph_hash=None,
        artifacts=(TomorrowResearchEvidenceRef("resource_probe_report", "resource_probe", "a" * 64),),
        resource_probe=TomorrowResearchResourceProbe(100, 120, 2, 1024, 40.0, 8.0),
    )


class _ReadyPrerequisite:
    def inspect(self) -> TomorrowResearchPrerequisiteStatus:
        return TomorrowResearchPrerequisiteStatus("ready", "9" * 64, ())


def _development_handoff(
    graph: TomorrowResearchEvidenceGraph,
    evidence: tuple[TomorrowResearchEvidencePartitionRef, ...] = (),
) -> TomorrowResearchStageHandoff:
    return TomorrowResearchStageHandoff(
        stage="development_training",
        parent_graph_hash=graph.content_hash,
        artifacts=(
            TomorrowResearchEvidenceRef("h1_coverage_audit", "h1_research_completion", "b" * 64, ("a" * 64,)),
            TomorrowResearchEvidenceRef(
                "daily_close_model_selection", "daily_close_model_selection", "c" * 64, ("b" * 64,)
            ),
            TomorrowResearchEvidenceRef("filter_confirmation", "filter_confirmation", "d" * 64, ("a" * 64,)),
        ),
        evidence_partitions=evidence,
    )


def test_project_seals_handoff_idempotently_and_recovers_one_stage_commit(tmp_path) -> None:
    index = TomorrowResearchEvidenceIndex(tmp_path, available_disk_gb=lambda _path: 40.0)
    handoff = _handoff()

    index.seal_handoff(handoff)
    sealed = json.loads((tmp_path / ".handoffs" / "resource_probe.json").read_text(encoding="utf-8"))
    assert "owner" not in sealed["artifacts"][0]
    index.seal_handoff(handoff)
    graph = index.commit(index.load_graph().content_hash, handoff)

    assert index.load_graph() == graph
    assert index.load_handoff("resource_probe") is None
    assert len(graph.artifacts) == 1
    assert index.current_run_id() is not None
    assert (tmp_path / index.current_run_id() / ".report-checkpoint.json").is_file()
    assert not (tmp_path / index.current_run_id() / "report.json").exists()


def test_project_rejects_different_content_for_the_same_handoff_identity_and_tampering(tmp_path) -> None:
    index = TomorrowResearchEvidenceIndex(tmp_path, available_disk_gb=lambda _path: 40.0)
    index.seal_handoff(_handoff())
    path = tmp_path / ".handoffs" / "resource_probe.json"
    payload = json.loads(path.read_text(encoding="utf-8"))
    payload["parent_graph_hash"] = "f" * 64
    path.write_text(json.dumps(payload), encoding="utf-8")

    with pytest.raises(TomorrowResearchEvidenceIndexError, match="invalid"):
        index.load_handoff("resource_probe")


def test_project_rejects_legacy_owner_even_when_payload_hash_is_valid(tmp_path) -> None:
    index = TomorrowResearchEvidenceIndex(tmp_path, available_disk_gb=lambda _path: 40.0)
    index.seal_handoff(_handoff())
    path = tmp_path / ".handoffs" / "resource_probe.json"
    payload = json.loads(path.read_text(encoding="utf-8"))
    payload.pop("content_hash")
    evidence_rows = payload["artifacts"]
    assert isinstance(evidence_rows, list)
    reference = evidence_rows[0]
    assert isinstance(reference, dict)
    reference["owner"] = "h1_coverage"
    payload["content_hash"] = CanonicalResearchHash(payload)
    path.write_text(CanonicalText(payload), encoding="utf-8")

    with pytest.raises(TomorrowResearchEvidenceIndexError, match="invalid"):
        index.load_handoff("resource_probe")


@pytest.mark.parametrize("missing_field", ("resource_probe", "evidence_partitions"))
def test_report_checkpoint_rejects_missing_fields_even_when_hash_is_valid(tmp_path, missing_field: str) -> None:
    index = TomorrowResearchEvidenceIndex(tmp_path, available_disk_gb=lambda _path: 40.0)
    probe = _handoff()
    index.seal_handoff(probe)
    graph = index.commit(index.load_graph().content_hash, probe)
    run_id = index.current_run_id()
    assert run_id is not None
    checkpoint = tmp_path / run_id / ".report-checkpoint.json"
    payload = json.loads(checkpoint.read_text(encoding="utf-8"))
    payload.pop("content_hash")
    payload.pop(missing_field)
    payload["content_hash"] = CanonicalResearchHash(payload)
    checkpoint.write_text(CanonicalText(payload), encoding="utf-8")

    development = _development_handoff(graph)
    index.seal_handoff(development)
    with pytest.raises(TomorrowResearchEvidenceIndexError, match="report checkpoint is invalid"):
        index.commit(graph.content_hash, development)
    assert index.load_graph() == graph


def test_single_invocation_continues_all_available_stages_and_seals_terminal_documents(tmp_path) -> None:
    index = TomorrowResearchEvidenceIndex(tmp_path, available_disk_gb=lambda _path: 40.0)
    resource_probe = _handoff()
    graph = TomorrowResearchEvidenceGraph(resource_probe.artifacts)
    evidence_bytes = b"PAR1fixturePAR1"
    evidence_hash = hashlib.sha256(evidence_bytes).hexdigest()
    evidence = TomorrowResearchEvidencePartitionRef(
        relative_path="features/trade_date=2024-01-02/part-000.parquet",
        content_hash=evidence_hash,
        schema_hash="4" * 64,
        row_count=3,
        first_trade_date=date(2024, 1, 2),
        last_trade_date=date(2024, 1, 2),
    )
    evidence_source = tmp_path / "fixture.parquet"
    evidence_source.write_bytes(evidence_bytes)
    development = _development_handoff(graph, (evidence,))
    graph = graph.extend(development.artifacts)
    confirmation = TomorrowResearchStageHandoff(
        stage="confirmation",
        parent_graph_hash=graph.content_hash,
        artifacts=(
            TomorrowResearchEvidenceRef(
                "daily_close_confirmation_report", "daily_close_confirmation_report", "f" * 64, ("c" * 64,)
            ),
        ),
    )
    graph = graph.extend(confirmation.artifacts)
    proxy = TomorrowResearchStageHandoff(
        stage="daily_close_proxy_holdout",
        parent_graph_hash=graph.content_hash,
        artifacts=(
            TomorrowResearchEvidenceRef(
                "daily_close_proxy_validation_report",
                "daily_close_proxy_validation_report",
                "1" * 64,
                ("f" * 64,),
                "historical_daily_close_proxy_validated",
            ),
        ),
        outcome="historical_daily_close_proxy_validated",
    )
    graph = graph.extend(proxy.artifacts)
    point_in_time = TomorrowResearchStageHandoff(
        stage="point_in_time_holdout",
        parent_graph_hash=graph.content_hash,
        artifacts=(
            TomorrowResearchEvidenceRef(
                "tomorrow_point_in_time_holdout_report",
                "point_in_time_holdout",
                "2" * 64,
                ("1" * 64,),
                "historical_validated",
                ("historical_point_in_time_parity",),
            ),
            TomorrowResearchEvidenceRef(
                "cross_strategy_conclusion", "cross_strategy_conclusion", "3" * 64, ("2" * 64,)
            ),
        ),
        outcome="historical_validated",
    )
    for handoff in (resource_probe, development, confirmation, proxy, point_in_time):
        index.seal_handoff(handoff)
    index.seal_evidence_partition(evidence, evidence_source)

    result = TomorrowResearchOrchestrator(index, _ReadyPrerequisite()).advance()

    assert result.status == "advanced"
    assert result.completed_stages == (
        "resource_probe",
        "development_training",
        "confirmation",
        "daily_close_proxy_holdout",
        "point_in_time_holdout",
    )
    assert result.next_stage is None
    assert result.run_id is not None
    run_root = tmp_path / result.run_id
    assert (run_root / "report.json").is_file()
    assert not (run_root / "model.json").exists()
    assert (run_root / "evidence" / evidence.relative_path).read_bytes() == evidence_bytes
    report = json.loads((run_root / "report.json").read_text(encoding="utf-8"))
    assert report["publishable"] is True
    assert "owner" not in report["artifact_graph"][0]
    assert report["evidence_partitions"][0]["content_hash"] == evidence_hash
    assert report["production_blockers"] == ["manual_production_authorization_missing"]

    next_probe = TomorrowResearchStageHandoff(
        stage="resource_probe",
        parent_graph_hash=None,
        artifacts=(TomorrowResearchEvidenceRef("resource_probe_report", "resource_probe", "5" * 64),),
        resource_probe=TomorrowResearchResourceProbe(100, 120, 2, 900, 39.0, 7.0),
    )
    index.seal_handoff(next_probe)
    next_result = TomorrowResearchOrchestrator(index, _ReadyPrerequisite()).advance()

    assert next_result.run_id is not None and next_result.run_id != result.run_id
    assert next_result.completed_stages == ("resource_probe",)
    assert next_result.next_stage == "development_training"
    assert (run_root / "report.json").is_file()


def test_project_stops_before_committing_when_host_disk_is_below_30gb(tmp_path) -> None:
    index = TomorrowResearchEvidenceIndex(tmp_path, available_disk_gb=lambda _path: 29.999)
    handoff = _handoff()
    index.seal_handoff(handoff)

    with pytest.raises(TomorrowResearchEvidenceIndexError, match="below 30GB"):
        index.commit(index.load_graph().content_hash, handoff)

    assert index.current_run_id() is None
