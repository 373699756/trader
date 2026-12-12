"""Expose terminal metadata checks without projecting any outcome or per-day state."""

from __future__ import annotations

from trader.training.application.terminal_holdout_execution import TerminalPreflightReport
from trader.training.domain.evaluation.terminal_holdout import TerminalHoldoutParentState
from trader.training.domain.evaluation.terminal_inputs import TerminalHoldoutPartition


def _strategy(
    parent: TerminalHoldoutParentState, partition: TerminalHoldoutPartition | None,
) -> dict[str, object]:
    registration = parent.registration
    verified = parent.ready and partition is not None
    return {
        "profile": parent.profile_id,
        "parent_status": parent.candidate_status,
        "parent_hash": parent.parent_hash,
        "candidate_hash": parent.candidate_hash,
        "metadata_verified": verified,
        "failure_reasons": [] if verified else list(parent.failure_reasons or (parent.candidate_status,)),
        "registration_hash": registration.content_hash if registration else None,
        "prediction_target": registration.prediction_target.identity if registration else None,
        "declared_sessions": len(partition.trade_dates) if partition and verified else None,
        "declared_rows": partition.row_count if partition and verified else None,
    }


def ProjectTerminalPreflight(report: TerminalPreflightReport) -> dict[str, object]:
    evidence = report.evidence
    return {
        "status": (
            "terminal_metadata_verified" if report.complete else
            "terminal_metadata_partially_verified" if report.strategies else "historical_data_insufficient"
        ),
        "scope": "terminal_metadata_only",
        "research_plan_hash": report.plan_hash,
        "minimum_sessions": report.minimum_sessions,
        "evidence_hash": evidence.content_hash if evidence else None,
        "verified_strategies": list(report.strategies),
        "tomorrow": _strategy(report.parents[0], evidence.tomorrow if evidence else None),
        "d25": _strategy(report.parents[1], evidence.d25 if evidence else None),
        "memory_reserved": False,
        "outcome_rows_verified": False,
        "terminal_holdout_opened": False,
        "return_validation_passed": False,
        "production_authority": False,
    }
