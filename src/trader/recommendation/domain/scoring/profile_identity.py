"""Stable identity and parsing for the user-selected scoring profiles."""

from __future__ import annotations

from typing import Literal

ScoringProfileId = Literal["v1", "v2", "v3", "v5"]
SCORING_PROFILE_IDS: tuple[ScoringProfileId, ...] = ("v1", "v2", "v3", "v5")
WEIGHTED_EVIDENCE_SCORE_SCALE = "weighted_evidence_quality_0_100"
LEARNED_RANK_SCORE_SCALE = "learned_rank_percentile_0_100"
MODEL_PREDICTION_RANK_SCORE_SCALE = "model_prediction_percentile_0_100"
MODEL_RANK_SCORE_SCALES = frozenset((LEARNED_RANK_SCORE_SCALE, MODEL_PREDICTION_RANK_SCORE_SCALE))
TOMORROW_PROBABILITY_SCORE_SCALE = "tomorrow_close_gain_probability_0_100"
MODEL_SELECTION_SCORE_SCALES = MODEL_RANK_SCORE_SCALES | {TOMORROW_PROBABILITY_SCORE_SCALE}


def TomorrowScoreScale(profile_id: ScoringProfileId) -> str:
    return WEIGHTED_EVIDENCE_SCORE_SCALE if profile_id == "v1" else TOMORROW_PROBABILITY_SCORE_SCALE


def D25ScoreScale(profile_id: ScoringProfileId, *, utility_only: bool = False) -> str:
    """Identify the ranking source for D25 and explicit utility-only diagnostics."""
    if utility_only:
        if profile_id == "v1":
            return LEARNED_RANK_SCORE_SCALE
        if profile_id == "v5":
            return MODEL_PREDICTION_RANK_SCORE_SCALE
        return WEIGHTED_EVIDENCE_SCORE_SCALE
    if profile_id == "v1":
        return WEIGHTED_EVIDENCE_SCORE_SCALE
    if profile_id == "v3":
        return LEARNED_RANK_SCORE_SCALE
    return MODEL_PREDICTION_RANK_SCORE_SCALE


def ParseScoringProfile(value: str) -> ScoringProfileId:
    if value not in SCORING_PROFILE_IDS:
        raise ValueError("scoring profile must be v1, v2, v3 or v5")
    return value


__all__ = [
    "D25ScoreScale",
    "LEARNED_RANK_SCORE_SCALE",
    "MODEL_PREDICTION_RANK_SCORE_SCALE",
    "MODEL_RANK_SCORE_SCALES",
    "SCORING_PROFILE_IDS",
    "ScoringProfileId",
    "TOMORROW_PROBABILITY_SCORE_SCALE",
    "TomorrowScoreScale",
    "WEIGHTED_EVIDENCE_SCORE_SCALE",
    "ParseScoringProfile",
]
