from __future__ import annotations

from tests.helpers.shared.configuration import SQLitePolicyFixture

import json
from datetime import date

from trader.entrypoints.cli import Main as cli_main
from trader.training.application.h1_point_in_time_completion import CompleteH1Research
from trader.training.domain.evaluation.h1_point_in_time import (
    BuildH1CapabilityAudit,
    H1CapabilityProbe,
    H1PointInTimeSpec,
)
from trader.training.infra.research.h1_point_in_time_capability import H1CapabilityEvidenceIndex
from trader.training.infra.research.h1_point_in_time_completion import H1ResearchCompletionEvidenceFiles
from trader.training.infra.research.h1_point_in_time_snapshot import SQLiteH1PointInTimeSnapshot
from trader.training.infra.research.historical_label_evidence import HistoricalLabelEvidenceIndex
from trader.training.domain.evaluation.research_identity import CanonicalResearchHash


def _run_holdout(argv):
    from pathlib import Path

    config = Path(__file__).resolve().parents[4] / "config/runtime.json"
    return cli_main(["--config", str(config), "research-terminal-holdout", *argv])


def _seal_h1_research_parent(root):
    capability = BuildH1CapabilityAudit(
        (
            H1CapabilityProbe("tencent_qfq_daily", date(2024, 1, 9), False, "qfq", False, 640, 10, 100, 1.0),
            H1CapabilityProbe("eastmoney_historical_minute", None, False, "unsupported", False, 0, 0, 0, 0.0),
        ),
        probe_failures=("eastmoney_historical_minute_probe_failed",),
    )
    evidence = SQLiteH1PointInTimeSnapshot(root / "archive", sqlite_policy=SQLitePolicyFixture())
    completion = CompleteH1Research(
        capability=capability,
        metadata=tuple(evidence.label_metadata(H1PointInTimeSpec(strategy)) for strategy in ("tomorrow", "d25")),
    )
    H1CapabilityEvidenceIndex(root).write(capability)
    HistoricalLabelEvidenceIndex(root).write(completion.labels)
    H1ResearchCompletionEvidenceFiles(root).write(completion)
    parents = {
        status.strategy: {
            "candidate_status": "historical_data_insufficient",
            "parent_hash": capability.content_hash,
            "candidate_hash": completion.daily_close_selection.content_hash,
            "failure_reasons": list(status.failure_reasons or ("historical_data_insufficient",)),
            "date_split": None,
            "profile_id": None,
            "registration": None,
        }
        for status in capability.strategies
    }
    (root / "terminal_parents.json").write_text(
        json.dumps({**parents, "content_hash": CanonicalResearchHash(parents)}), encoding="utf-8"
    )


def test_point_in_time_script_seals_two_parent_insufficient_reports_and_conclusion(tmp_path, capsys) -> None:
    parent = tmp_path / "parent"
    output = tmp_path / "output"
    _seal_h1_research_parent(parent)

    result = _run_holdout(["--parent-artifact-dir", str(parent), "--evidence-dir", str(tmp_path / "terminal-inputs"), "--output-dir", str(output), "--output", "-"])

    payload = json.loads(capsys.readouterr().out)
    assert result == 1
    assert payload["status"] == "historical_data_insufficient"
    assert payload["production_authority"] is False
    assert all(item["terminal_holdout_opened"] is False for item in payload["strategies"])
    assert all(item["status"] == "historical_data_insufficient" for item in payload["strategies"])
    assert all(item["profile_id"] is None for item in payload["strategies"])
    assert all(item["failure_reasons"] for item in payload["strategies"])
    assert not (tmp_path / "terminal-inputs").exists()
    assert not (parent / "terminal_opened.json").exists()
    assert (output / "tomorrow" / "report.json").is_file()
    assert (output / "d25" / "report.json").is_file()
    assert (output / "cross_strategy" / "report.json").is_file()

    second = _run_holdout(["--parent-artifact-dir", str(parent), "--evidence-dir", str(tmp_path / "terminal-inputs"), "--output-dir", str(output), "--output", "-"])
    second_payload = json.loads(capsys.readouterr().out)
    assert second == 1
    assert second_payload["conclusion_hash"] == payload["conclusion_hash"]
    assert [item["report_hash"] for item in second_payload["strategies"]] == [
        item["report_hash"] for item in payload["strategies"]
    ]
