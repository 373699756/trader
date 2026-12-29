"""Profile-complete synthetic workload checks without fitting or external I/O."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

from trader.infra.settings.models import (
    DatabaseMediumPerformanceSettings,
    DatabasePerformanceSettings,
    PerformanceBudgetSettings,
    PerformanceMemorySettings,
    PerformanceRoundSettings,
    PerformanceWorkloadSettings,
)
from trader.recommendation.application.ports.loaded_profile import (
    HeadRuntime,
    LoadedScoringProfile,
    ModelInput,
    ModelPrediction,
    ProfileEvidence,
)
from trader.recommendation.domain.market.v1.features import LEARNED_RANK_FEATURE_IDS
from trader.recommendation.domain.publication.models import Strategy
from trader.recommendation.domain.scoring.profile_identity import D25_MODEL_IDS, ScoringProfileId
from trader.recommendation.domain.scoring.residualization import TRAINED_HEAD_EXPOSURE_CONTRACT
from trader.recommendation.infra.performance.process_memory import PerformanceMemorySample
from trader.training.infra.d25.v2.contracts import V2_D25_PROFILE
from trader.training.infra.d25.v3.contracts import V3_D25_PROFILE
from trader.training.infra.d25.v5.contracts import V5_D25_PROFILE
from trader.training.infra.training_settings import LoadRuntimeTrainingSettings


@dataclass(frozen=True)
class _Predictor:
    profile_id: ScoringProfileId
    feature_ids: tuple[str, ...]
    industry_ids: tuple[str, ...]
    model_id: str
    model_hash: str = "a" * 64
    exposure_contract = TRAINED_HEAD_EXPOSURE_CONTRACT

    def predict(self, inputs: Sequence[ModelInput]) -> tuple[ModelPrediction, ...]:
        raise AssertionError("fixture qualification must not call prediction")


def _profile(profile_id: ScoringProfileId) -> LoadedScoringProfile:
    contracts = {"v2": V2_D25_PROFILE, "v3": V3_D25_PROFILE, "v5": V5_D25_PROFILE}
    strategy = Strategy.D25
    names = (
        LEARNED_RANK_FEATURE_IDS
        if profile_id == "v1"
        else tuple(
            name for name in contracts[profile_id].head_for_strategy(strategy).feature_manifest.names
            if not name.startswith("sequence_")
        )
    )
    predictor = _Predictor(
        profile_id, names,
        industry_ids=() if profile_id in {"v1", "v3"} else ("capco:fixture-bank", "capco:fixture-energy"),
        model_id=D25_MODEL_IDS[profile_id],
    )
    head = HeadRuntime(strategy, predictor, ProfileEvidence("historical_unavailable", (), "trained_artifact"))
    return LoadedScoringProfile(profile_id, {strategy: head})


def _history_sessions(profile_id: ScoringProfileId) -> int:
    return LoadRuntimeTrainingSettings(Path.cwd(), profile_id).history_sessions


def _budgets() -> PerformanceBudgetSettings:
    return PerformanceBudgetSettings(
        PerformanceWorkloadSettings(12, 12),
        PerformanceRoundSettings(1, 5),
        {},
        {},
        PerformanceMemorySettings(536870912, 3221225472, 20.0),
        10.0,
        DatabasePerformanceSettings(
            hdd=DatabaseMediumPerformanceSettings(10.0, 15.0, 4, "validated"),
            ssd=DatabaseMediumPerformanceSettings(10.0, 15.0, 4, "unverified"),
        ),
    )


def MemoryWithGrowth(peak_bytes: int) -> Callable[[], PerformanceMemorySample]:
    baseline = iter((PerformanceMemorySample(2 * 1024**3, peak_bytes),))
    later = PerformanceMemorySample(5 * 1024**3 // 2, peak_bytes)
    return lambda: next(baseline, later)
