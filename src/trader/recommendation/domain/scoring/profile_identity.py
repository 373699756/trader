"""Stable identity and parsing for the user-selected scoring profiles."""

from __future__ import annotations

from collections.abc import Mapping
from types import MappingProxyType
from typing import Literal

ScoringProfileId = Literal["v1", "v2", "v3", "v5"]
SCORING_PROFILE_IDS: tuple[ScoringProfileId, ...] = ("v1", "v2", "v3", "v5")
D25_MODEL_IDS: Mapping[ScoringProfileId, str] = MappingProxyType({
    "v1": "v1_d25_l2_logistic",
    "v2": "v2_d25_industry_lightgbm_binary",
    "v3": "v3_d25_lambdarank",
    "v5": "v5_d25_industry_tra_multiclass",
})
WEIGHTED_EVIDENCE_SCORE_SCALE = "weighted_evidence_quality_0_100"
LEARNED_RANK_SCORE_SCALE = "learned_rank_percentile_0_100"
MODEL_PREDICTION_RANK_SCORE_SCALE = "model_prediction_percentile_0_100"
MODEL_RANK_SCORE_SCALES = frozenset((LEARNED_RANK_SCORE_SCALE, MODEL_PREDICTION_RANK_SCORE_SCALE))
TOMORROW_PROBABILITY_SCORE_SCALE = "tomorrow_close_gain_probability_0_100"
MODEL_SELECTION_SCORE_SCALES = MODEL_RANK_SCORE_SCALES | {TOMORROW_PROBABILITY_SCORE_SCALE}


def TomorrowScoreScale(profile_id: ScoringProfileId) -> str:
    return WEIGHTED_EVIDENCE_SCORE_SCALE if profile_id == "v1" else TOMORROW_PROBABILITY_SCORE_SCALE


def D25ScoreScale(profile_id: ScoringProfileId) -> str:
    if profile_id == "v1":
        return WEIGHTED_EVIDENCE_SCORE_SCALE
    if profile_id == "v3":
        return LEARNED_RANK_SCORE_SCALE
    return MODEL_PREDICTION_RANK_SCORE_SCALE


def RankingSource(score_scale: str) -> str:
    return {
        WEIGHTED_EVIDENCE_SCORE_SCALE: "local_score",
        TOMORROW_PROBABILITY_SCORE_SCALE: "target_probability",
        MODEL_PREDICTION_RANK_SCORE_SCALE: "d25_target_probability_percentile",
        LEARNED_RANK_SCORE_SCALE: "d25_event_lambdarank_raw_percentile",
    }[score_scale]


def ParseScoringProfile(value: str) -> ScoringProfileId:
    if value not in SCORING_PROFILE_IDS:
        raise ValueError("scoring profile must be v1, v2, v3 or v5")
    return value


__all__ = [
    "D25_MODEL_IDS",
    "D25ScoreScale",
    "LEARNED_RANK_SCORE_SCALE",
    "MODEL_PREDICTION_RANK_SCORE_SCALE",
    "MODEL_RANK_SCORE_SCALES",
    "RankingSource",
    "SCORING_PROFILE_IDS",
    "ScoringProfileId",
    "TOMORROW_PROBABILITY_SCORE_SCALE",
    "TomorrowScoreScale",
    "WEIGHTED_EVIDENCE_SCORE_SCALE",
    "ParseScoringProfile",
]
