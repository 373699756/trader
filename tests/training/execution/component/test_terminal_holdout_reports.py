from __future__ import annotations

import json
from dataclasses import replace
from datetime import date, timedelta
from pathlib import Path

import pytest

from tests.helpers.training.research.registrations import CandidateRegistrationFixture
from trader.training.application.cross_strategy_conclusion import CrossStrategyConclusionService
from trader.training.domain.evaluation.research_identity import CanonicalResearchHash
from trader.training.domain.evaluation.selection_experiment import (
    SELECTION_RESEARCH_IDENTITY,
    ProductionSelectionEvidence,
)
from trader.training.domain.evaluation.terminal_holdout import (
    EvaluateTerminalHoldout,
    TerminalDecision,
    TerminalHoldoutEvaluation,
    TerminalHoldoutReport,
    TerminalHoldoutRow,
)
from trader.training.infra.research.cross_strategy_conclusion_reports import CrossStrategyConclusionReportIndex
from trader.training.infra.research.terminal_holdout_reports import (
    TerminalHoldoutReportConflictError,
    TerminalHoldoutReportIndex,
)


def _report() -> TerminalHoldoutReport:
    rows = tuple(
        TerminalHoldoutRow(
            trade_date=date(2025, 1, 1) + timedelta(days=day),
            code=("600", "300", "688")[(day + stock) % 20 % 3] + f"{(day + stock) % 20:03d}",
            board=("main", "chinext", "star")[(day + stock) % 20 % 3],
            industry=f"industry-{stock % 10}",
            market_state=("up", "down", "sideways")[day % 3],
            volatility_state=("low", "high")[day % 2],
            liquidity_state=("high", "low")[day % 2],
            ranking_score=(100.0 - stock) / 100.0 * 100.0,
            local_score=90.0,
            target_probability=(100.0 - stock) / 100.0,
            entry_price=100.0,
            exit_prices=(105.0 - 0.5 * stock,),
            benchmark_returns=(0.0025,),
            selected=stock < 6,
            baseline_selected=6 <= stock < 12,
            decision=TerminalDecision(
                True,
                True,
                ProductionSelectionEvidence(True, (100 - (stock - 6) % 20) / 100, None),
                False,
                True,
                True,
                True,
            ),
            severe_loss=False,
            baseline_severe_loss=False,
            mae_atr20=-0.3,
            baseline_mae_atr20=-0.3,
            exit_untradable=False,
            baseline_exit_untradable=False,
            capacity=1_000_000.0,
            baseline_capacity=1_000_000.0,
            point_in_time_parity=True,
        )
        for day in range(200)
        for stock in range(20)
    )
    return EvaluateTerminalHoldout(
        TerminalHoldoutEvaluation(
            strategy="tomorrow",
            profile_id="v2",
            research_identity=SELECTION_RESEARCH_IDENTITY,
            registration=CandidateRegistrationFixture(),
            action_threshold=78.0,
            parent_hash="a" * 64,
            candidate_hash="b" * 64,
            rows=rows,
        )
    )


def test_terminal_holdout_report_is_idempotent_and_detects_tampering(tmp_path: Path) -> None:
    report = _report()
    evidence = TerminalHoldoutReportIndex(tmp_path, strategy="tomorrow")

    assert evidence.write(report).content_hash == report.content_hash
    assert evidence.write(replace(report)).content_hash == report.content_hash
    payload = json.loads((tmp_path / "report.json").read_text(encoding="utf-8"))
    payload["candidate_hash"] = "c" * 64
    (tmp_path / "report.json").write_text(json.dumps(payload), encoding="utf-8")
    with pytest.raises(TerminalHoldoutReportConflictError):
        evidence.verify()


def test_terminal_verification_rechecks_top_six_order_even_with_a_matching_hash(tmp_path: Path) -> None:
    report = _report()
    assert report.status == "historical_validated"
    with pytest.raises(ValueError, match="registered control rankings"):
        replace(report, research_identity="score_tomorrow_historical_candidate")
    with pytest.raises(ValueError, match="same local score"):
        replace(report, profile_id="v1")
    evidence = TerminalHoldoutReportIndex(tmp_path, strategy="tomorrow")
    assert evidence.write(report).metrics == report.metrics
    path = tmp_path / "report.json"
    original = path.read_text(encoding="utf-8")
    for score, reason in (
        (report.metrics.ndcg_at_6, "ndcg_at_6_not_improved"),
        (None, "ndcg_at_6_comparison_missing"),
        (1.01, "rates"),
    ):
        payload = json.loads(original)
        del payload["content_hash"]
        payload["metrics"]["baseline_ndcg_at_6"] = score
        payload["content_hash"] = CanonicalResearchHash(payload)
        path.write_text(json.dumps(payload), encoding="utf-8")
        with pytest.raises(TerminalHoldoutReportConflictError) as failure:
            evidence.verify()
        assert reason in str(failure.value.__cause__)


def test_terminal_holdout_report_rejects_different_content(tmp_path: Path) -> None:
    report = _report()
    evidence = TerminalHoldoutReportIndex(tmp_path, strategy="tomorrow")
    evidence.write(report)

    conflicting = replace(report, candidate_hash="c" * 64)
    with pytest.raises(TerminalHoldoutReportConflictError, match="identity conflict"):
        evidence.write(conflicting)


def test_an_opened_or_validated_terminal_report_cannot_omit_its_profile() -> None:
    report = _report()
    with pytest.raises(ValueError, match="profile"):
        replace(report, profile_id=None)
    with pytest.raises(ValueError, match="profile"):
        replace(
            report, profile_id=None, terminal_holdout_opened=False, terminal_trade_dates=(),
            status="historical_validated", failure_reasons=(),
        )


def test_an_unopened_insufficient_report_can_preserve_an_unknown_profile(tmp_path: Path) -> None:
    report = EvaluateTerminalHoldout(TerminalHoldoutEvaluation(
        "tomorrow", "score_tomorrow_historical_candidate", "a" * 64, "b" * 64, (),
        profile_id=None, parent_status="historical_data_insufficient", parent_failure_reasons=("missing_profile_registration",),
    ))
    assert report.profile_id is None and not report.terminal_holdout_opened
    assert report.status == "historical_data_insufficient"
    evidence = TerminalHoldoutReportIndex(tmp_path, strategy="tomorrow")
    assert evidence.write(report).content_hash == evidence.verify().content_hash == report.content_hash


def test_terminal_holdout_report_rejects_strategy_and_schema_mismatch(tmp_path: Path) -> None:
    report = _report()
    evidence = TerminalHoldoutReportIndex(tmp_path, strategy="d25")
    with pytest.raises(TerminalHoldoutReportConflictError, match="strategy mismatch"):
        evidence.write(report)

    evidence = TerminalHoldoutReportIndex(tmp_path, strategy="tomorrow")
    evidence.write(report)
    payload = json.loads((tmp_path / "report.json").read_text(encoding="utf-8"))
    payload["unexpected"] = True
    (tmp_path / "report.json").write_text(json.dumps(payload), encoding="utf-8")
    with pytest.raises(TerminalHoldoutReportConflictError):
        evidence.verify()


def test_cross_strategy_conclusion_round_trips_and_detects_conflicts(tmp_path: Path) -> None:
    tomorrow = _report()
    d25 = EvaluateTerminalHoldout(
        TerminalHoldoutEvaluation(
            strategy="d25",
            profile_id="v2",
            research_identity="score_d25_historical_candidate",
            parent_hash="a" * 64,
            candidate_hash="b" * 64,
            rows=(),
            parent_status="historical_data_insufficient",
            parent_failure_reasons=("missing_parent",),
        )
    )
    conclusion = CrossStrategyConclusionService().execute(tomorrow, d25)
    evidence = CrossStrategyConclusionReportIndex(tmp_path)
    assert evidence.write(conclusion).content_hash == conclusion.content_hash
    assert evidence.write(replace(conclusion)).content_hash == conclusion.content_hash

    for status in ("historical_validated", "historical_rejected"):
        with pytest.raises(ValueError, match="status"):
            replace(conclusion, status=status)
    with pytest.raises(ValueError, match="mix terminal evidence"):
        CrossStrategyConclusionService().execute(tomorrow, replace(d25, evidence_hash="a" * 64))
    conflicting = CrossStrategyConclusionService().execute(tomorrow, replace(d25, parent_hash="d" * 64))
    with pytest.raises(TerminalHoldoutReportConflictError, match="identity conflict"):
        evidence.write(conflicting)

    payload = json.loads((tmp_path / "report.json").read_text(encoding="utf-8"))
    payload["unexpected"] = True
    (tmp_path / "report.json").write_text(json.dumps(payload), encoding="utf-8")
    with pytest.raises(TerminalHoldoutReportConflictError):
        evidence.verify()
