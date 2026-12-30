"""Ordered, explicit selection of the scoring profiles hosted or trained together."""

from trader.recommendation.domain.scoring.profile_identity import ParseScoringProfile, ScoringProfileId

DEFAULT_PROFILES: tuple[ScoringProfileId, ...] = ("v1", "v2", "v3")


def ParseProfileSelection(value: str) -> tuple[ScoringProfileId, ...]:
    """Parse a comma-separated selection, rejecting empty and duplicate profiles."""
    profiles = tuple(ParseScoringProfile(part.strip()) for part in value.split(","))
    if len(set(profiles)) != len(profiles):
        raise ValueError("profile selection must not contain duplicates")
    return profiles


def ParseTrainingProfiles(value: str, *, explicit: bool = False) -> tuple[ScoringProfileId, ...]:
    """Allow V5 only as an explicit, standalone production training request."""
    profiles = ParseProfileSelection(value)
    if "v5" in profiles and not (explicit and profiles == ("v5",)):
        raise ValueError("V5 仅允许单独显式执行 train v5")
    return profiles


__all__ = [
    "DEFAULT_PROFILES",
    "ParseProfileSelection",
    "ParseTrainingProfiles",
]
