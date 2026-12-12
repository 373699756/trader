from __future__ import annotations

import pytest

from tests.helpers.training.research.application.cost_aware_selection import BuildShadowReport
from trader.training.application.cost_aware_selection import TomorrowCostAwareSelectionEvaluator
from trader.training.infra.research.cost_aware_selection_reports import (
    CostAwareSelectionReportConflictError,
    CostAwareSelectionReportIndex,
)


def test_cost_aware_selection_report_is_idempotent_and_tamper_evident(tmp_path) -> None:
    report = TomorrowCostAwareSelectionEvaluator().build(BuildShadowReport())
    evidence = CostAwareSelectionReportIndex(tmp_path)

    assert evidence.seal(report) == report.content_hash
    assert evidence.seal(report) == report.content_hash
    report_path = tmp_path / report.selection_spec_hash / report.parent_report_hash / "selection-report.json"
    report_path.write_text(
        report_path.read_text(encoding="utf-8").replace('"top_k":6', '"top_k":5'),
        encoding="utf-8",
    )

    with pytest.raises(CostAwareSelectionReportConflictError, match="tampered"):
        evidence.seal(report)
