"""Read the same study settings as the runner for synthetic research tests."""

from pathlib import Path

from trader.training.infra.research.study_scoring import LoadStudyFittingSettings, StudyFittingSettings
from trader.training.infra.research_settings import LoadResearchPlan


def StudySettingsFixture() -> StudyFittingSettings:
    root = Path(__file__).resolve().parents[2]
    plan = LoadResearchPlan(root / "config", root / "config" / "strategy.json")
    return LoadStudyFittingSettings(root, plan)
