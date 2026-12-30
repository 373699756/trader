"""Scoring profile names are allowed only under their actual code and test owners."""

from pathlib import Path

from trader.recommendation.domain.scoring.profile_identity import SCORING_PROFILE_IDS

_PROFILE_DIRECTORY_OWNERS = frozenset(
    {
        "src/trader/recommendation/infra/scoring/profiles",
        "src/trader/recommendation/application/pipeline/local_score",
        "src/trader/recommendation/application/tomorrow",
        "src/trader/recommendation/application/d25",
        "src/trader/recommendation/domain/market",
        "src/trader/training/infra/tomorrow",
        "src/trader/training/infra/d25",
        "src/trader/training/domain",
        "src/trader/training/entrypoints",
        "tests/training/profiles/unit",
        "tests/helpers/training/profiles",
        "tests/recommendation/scoring/unit",
        "tests/recommendation/runtime/unit",
    }
)


def IsScoringProfilePath(relative: Path) -> bool:
    if relative.parent.as_posix() in {"src/trader/download/entrypoints", "src/trader/download/infra"}:
        return relative.name == "v8_panel.py"
    if relative.parent.as_posix() in {"src/trader/recommendation/domain", "src/trader/recommendation/infra"}:
        return relative.name in ("v8.py", "v9.py") or relative.name.startswith(("v6_", "v8_", "v9_"))
    if relative.parent.as_posix() in {"src/trader/training/domain", "src/trader/training/infra"}:
        return relative.name == "v9.py" or relative.name.startswith("v9_")
    for index, part in enumerate(relative.parts):
        if part in SCORING_PROFILE_IDS and Path(*relative.parts[:index]).as_posix() in _PROFILE_DIRECTORY_OWNERS:
            return True
    if relative.parts[0] == "tests":
        if relative.parts[1] in ("training", "recommendation") and relative.name.startswith("test_v9"):
            return True
        if relative.parts[1] in ("download", "recommendation") and relative.name.startswith(("test_v6_", "test_v8_")):
            return True
        if relative.parent.as_posix() == "tests/helpers/recommendation/selection":
            return any(relative.name.startswith(f"{profile}_") for profile in SCORING_PROFILE_IDS)
        return any(relative.name.startswith(f"test_{profile}_") for profile in SCORING_PROFILE_IDS)
    if relative.parent.as_posix() in {
        "scripts/training/models", "scripts/training/samples",
    }:
        return any(relative.name.startswith(f"{profile}_") for profile in SCORING_PROFILE_IDS)
    return False
