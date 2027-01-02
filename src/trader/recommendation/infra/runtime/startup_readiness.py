"""Bounded startup notices for absent local research inputs; no readiness writes."""

from __future__ import annotations

import logging
import sys
from pathlib import Path
from typing import TYPE_CHECKING

from trader.infra.serialization.canonical import ContentHash
from trader.infra.settings.data_paths import DataPaths
from trader.recommendation.domain.outcomes.prediction_target import PredictionTarget
from trader.recommendation.domain.publication.model_use import LoadedForecastModel
from trader.recommendation.domain.scoring.profile_identity import ScoringProfileId
from trader.training.domain.model_publication import ModelPublicationIdentity

if TYPE_CHECKING:
    from trader.recommendation.application.ports.loaded_profile import LoadedScoringProfile
    from trader.training.infra.tomorrow.probability_model import LoadedTomorrowProbabilityModel

_LOGGER = logging.getLogger(__name__)


def LoadTomorrowForStartup(
    paths: DataPaths, profile: ScoringProfileId, target: PredictionTarget, project_root: Path,
) -> LoadedTomorrowProbabilityModel | None:
    from trader.training.infra.tomorrow.probability_model import LoadTomorrowProbabilityModel

    try:
        return LoadTomorrowProbabilityModel(paths.shared_models, profile, target, project_root=project_root)
    except (OSError, ValueError, RuntimeError) as exc:
        _LOGGER.warning(
            "tomorrow_probability_model_unavailable profile=%s target=%s category=%s",
            profile, target.identity, type(exc).__name__,
        )
        return None


def ProfileModelIdentity(
    profile: LoadedScoringProfile | None, tomorrow: LoadedTomorrowProbabilityModel | None, failure: str,
) -> str:
    version = (
        ContentHash(tuple((strategy.value, head.predictor.model_hash) for strategy, head in profile.heads.items()))
        if profile is not None else failure
    )
    return ContentHash((version, tomorrow.identity)) if tomorrow is not None else version


def ReportLoadedModels(
    d25: LoadedScoringProfile | None, tomorrow: LoadedTomorrowProbabilityModel | None,
) -> tuple[tuple[ModelPublicationIdentity, ...], tuple[LoadedForecastModel, ...]]:
    publications = d25.publications if d25 is not None else ()
    if tomorrow is not None:
        publications = (*publications, tomorrow.publication)
    for model in publications:
        _log_model_quality(model)
    forecasts = tuple(
        LoadedForecastModel(model.strategy, model.model_hash, model.quality)
        for model in publications if model.quality is not None
    )
    return publications, forecasts


def _log_model_quality(model: ModelPublicationIdentity) -> None:
    quality = model.quality
    if quality is None:
        print(f"已加载 {model.profile_id.upper()} {model.strategy.value}｜校准证据未记录", file=sys.stderr, flush=True)
        return
    assessment = "验证资料不足"
    if quality.coverage_complete and quality.brier is not None and quality.baseline_brier is not None:
        assessment = "验证优于历史平均" if quality.brier < quality.baseline_brier else "验证未优于历史平均"
    calibration = quality.calibration
    method = {
        "fitted": "概率斜率没有调过", "fixed_negative": f"训练后调过概率，原斜率 {calibration.raw_slope}，现固定为 1",
        "fixed_zero": "训练后调过概率，原斜率为零，现固定为 1", "fixed_nonfinite": "训练后调过概率，原斜率数值异常，现固定为 1",
    }[calibration.method]
    diagnostic = quality.diagnostic_calibration
    if diagnostic is not None:
        diagnostic_method = "没有调过" if diagnostic.method == "fitted" else "已固定为 1"
        assessment = f"诊断模型斜率{diagnostic_method}，{assessment}"
    print(f"已加载 {model.profile_id.upper()} {model.strategy.value}｜训练完成 {quality.trained_at.isoformat()}｜"
          f"资料截至 {quality.source_cutoff}｜{method}｜{assessment}", file=sys.stderr, flush=True)


def WarnMissingLocalData(paths: DataPaths, profile_id: ScoringProfileId, *, model_failure: str | None) -> None:
    """Warn about absent files without claiming existing files are validated."""

    if model_failure is not None:
        detail = "缺失" if model_failure in {"production_model_missing", "d25_target_model_missing"} else f"不可用（{model_failure}）"
        _LOGGER.warning(
            "警告：%s D25 模型工件%s，看板继续启动，D25 评分待就绪；"
            "请检查或运行 ./run.sh train，完成后重启以加载模型。",
            profile_id.upper(),
            detail,
        )
    if not (paths.history / "catalog.sqlite3").is_file():
        _LOGGER.warning(
            "警告：缺少已发布完整历史，看板继续启动；模型输入、离线训练与回溯待就绪。"
            "可运行 ./run.sh sync history 补齐；需要训练时运行 ./run.sh train。",
        )


__all__ = ["ProfileModelIdentity", "ReportLoadedModels", "WarnMissingLocalData"]
