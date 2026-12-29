from __future__ import annotations

from tests.helpers.training.research.application.shadow_model_evaluation import BuildShadowLabeledDay, RecordingTrainer
from trader.training.application.shadow_model_evaluation import TomorrowShadowModelEvaluator


def BuildShadowReport():
    days = tuple(day for index in range(70) for day in (BuildShadowLabeledDay(index, "tomorrow"), BuildShadowLabeledDay(index, "d25")))
    return TomorrowShadowModelEvaluator((RecordingTrainer("linear"), RecordingTrainer("lightgbm"))).build(days)
