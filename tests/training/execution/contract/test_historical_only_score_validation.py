from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[4]
SOURCE = ROOT / "src/trader"


def test_production_tree_has_no_forward_score_validation_owner() -> None:
    retired_paths = (
        SOURCE / "domain/research/tomorrow_profile_comparison.py",
        SOURCE / "application/research/tomorrow_profile_comparison.py",
        SOURCE / "application/research/tomorrow_profile_reporting.py",
        SOURCE / "application/research/tomorrow_profile_settlement.py",
        SOURCE / "infra/persistence/tomorrow_profile_comparison.py",
        SOURCE / "infra/persistence/tomorrow_profile_comparison_codec.py",
        SOURCE / "infra/research/forward_evidence.py",
        SOURCE / "infra/research/preregistered_shadow_artifacts.py",
    )
    assert not [path for path in retired_paths if path.exists()]

    production = "\n".join(
        path.read_text(encoding="utf-8")
        for path in (
            SOURCE / "bootstrap.py",
            SOURCE / "recommendation/infra/status_projection.py",
            SOURCE / "recommendation/application/pipeline/data_source/source_router.py",
            SOURCE / "recommendation/application/ports/runtime.py",
            SOURCE / "http_api/handlers/product_handler.py",
            SOURCE / "http_api/response/status_projection.py",
        )
    )
    for retired in (
        "TomorrowProfileComparator",
        "TomorrowProfileSettlementService",
        "tomorrow_profile_comparison",
        "tomorrow_profile_research_input",
    ):
        assert retired not in production


def test_online_outcomes_remain_monitoring_only_without_changing_scoring_or_freeze() -> None:
    strategy = (ROOT / "docs/c_评分设计.md").read_text(encoding="utf-8")
    bootstrap = (SOURCE / "bootstrap.py").read_text(encoding="utf-8")

    for invariant in (
        "applied_risk_penalty = min(去重风险合计, 风险扣分上限, base_score)",
        "local_score = ROUND_HALF_UP(base_score - applied_risk_penalty, 2)",
        "15:00 first-wins 冻结，已有同日正式记录不被迟到结果覆盖",
        "已保存结果不因后来价格修订改写",
    ):
        assert invariant in strategy
    assert "OutcomeSettlementService" in bootstrap
    assert "profile_factory.BuildProfileScoring" in bootstrap


def _compact(path: Path) -> str:
    return " ".join(path.read_text(encoding="utf-8").split())


def test_forward_score_validation_owners_and_commands_are_retired() -> None:
    retired_paths = (
        SOURCE / "application/research/score_r5.py",
        SOURCE / "application/research/score_r7.py",
        SOURCE / "application/research/preregistered_shadow.py",
        SOURCE / "application/research/tomorrow_profile_comparison.py",
        SOURCE / "application/research/tomorrow_profile_reporting.py",
        SOURCE / "application/research/tomorrow_profile_settlement.py",
        SOURCE / "domain/research/tomorrow_profile_comparison.py",
        SOURCE / "infra/research/forward_evidence.py",
        SOURCE / "infra/research/score_r7_artifacts.py",
        SOURCE / "infra/persistence/tomorrow_profile_comparison.py",
    )
    assert not [path for path in retired_paths if path.exists()]

    combined = "\n".join(
        path.read_text(encoding="utf-8")
        for path in (
            SOURCE / "entrypoints/cli.py",
            ROOT / "run.sh",
            ROOT / "run.ps1",
        )
    )
    assert "research-r7-dossier" not in combined
    assert "research-tomorrow-profile-report" not in combined


def test_remaining_offline_research_is_historical_and_production_isolated() -> None:
    design = _compact(ROOT / "docs/b_系统设计.md")
    research_sources = "\n".join(
        path.read_text(encoding="utf-8")
        for path in (
            SOURCE / "training/application/tomorrow_historical_screening.py",
            SOURCE / "training/application/tomorrow_point_in_time_holdout.py",
            SOURCE / "training/application/tomorrow_historical_validation.py",
        )
    )

    for token in ("tomorrow_historical", "TomorrowPointInTimeHoldout", "tomorrow_historical_risk_probability"):
        assert token in research_sources
    assert "download" in design
    assert "./run.sh train" in design


def test_research_and_manual_production_override_remain_explicit() -> None:
    strategy = _compact(ROOT / "docs/c_评分设计.md")

    for token in (
        "V1/V5 已获人工生产授权，这不表示收益验证通过",
        "未建模的风险概率保持“未建模”",
        "历史通过仍为`production_authority=false`",
    ):
        assert token in strategy
    runtime_sources = "\n".join(
        path.read_text(encoding="utf-8")
        for path in (
            SOURCE / "training/domain/evaluation/tomorrow_historical.py",
            SOURCE / "recommendation/application/ports/loaded_profile.py",
        )
    )
    for token in ("daily_reconstructible_ensemble", "single_candidate_pass_or_stop", "historical_ohlcv_cross_section"):
        assert token in runtime_sources
    assert "automatic_t1_outcome_settlement" in runtime_sources
    assert "manual_user_override" in runtime_sources
    assert 'loss_probability_status: Literal["not_modeled"] = "not_modeled"' in runtime_sources
    historical_model_hash = "27034e52813f1776e2ed218c1c397f481b244fb852b01be08ddc21249d887da5"
    assert historical_model_hash not in strategy


def test_historical_evidence_does_not_create_a_running_collection_gate() -> None:
    strategy = _compact(ROOT / "docs/c_评分设计.md")
    design = _compact(ROOT / "docs/b_系统设计.md")
    holdout = _compact(SOURCE / "training/application/tomorrow_point_in_time_holdout.py")

    assert "TomorrowPointInTimeHoldout" in holdout
    for retired in ("522 个有效交易日", "tomorrow_v1_v2_paired_forward_v1"):
        assert retired not in strategy
        assert retired not in design
