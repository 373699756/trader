"""A V3 probability publication with full diagnostic and current fitting dates."""

from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import lightgbm as lgb
import numpy as np

from trader.recommendation.domain.outcomes.prediction_target import PredictionTarget
from trader.recommendation.domain.publication.models import Strategy
from trader.training.domain.probability_calibration import ProbabilityCalibration
from trader.training.domain.tomorrow_probability import TomorrowDiagnosticAssessment
from trader.training.infra.tomorrow.dates import PRODUCTION_CALIBRATION_DAYS, TomorrowWindows
from trader.training.infra.tomorrow.probability_model import TomorrowFeatureNames, TomorrowProbabilityModel
from trader.training.infra.tomorrow.settings import LoadTomorrowFitSettings


def TomorrowV3ModelFixture(project_root: Path) -> TomorrowProbabilityModel:
    settings = LoadTomorrowFitSettings(project_root, "v3")
    windows = TomorrowWindows(settings)
    days = tuple(date(2022, 1, 1) + timedelta(days=i) for i in range(windows.fitting + windows.reserve))
    assess_begin = len(days) - windows.assessment
    diag_cal_end = assess_begin - windows.embargo
    diag_cal_begin = diag_cal_end - windows.calibration
    diag_early_end = diag_cal_begin - windows.embargo
    production_early_end = len(days) - PRODUCTION_CALIBRATION_DAYS - windows.embargo
    production_fit_end = production_early_end - windows.early - windows.embargo
    names = TomorrowFeatureNames("v3")
    tree = lgb.train(
        {"objective": "lambdarank", "min_data_in_leaf": 1, "min_data_in_bin": 1, "num_threads": 1, "verbosity": -1},
        lgb.Dataset(
            np.arange(4 * len(names), dtype=float).reshape(4, len(names)),
            label=[0, 1, 0, 2], group=[2, 2], feature_name=list(names),
        ),
        num_boost_round=1,
    )
    conditional_loss = ProbabilityCalibration("fitted", 1., 0., 1., 2, 1, 0.5, False)
    calibration = ProbabilityCalibration("fitted", 1.0, 0., 1.0, 4, 2, 0.5, False, conditional_loss)
    return TomorrowProbabilityModel(
        "v3", PredictionTarget(Strategy.TOMORROW, 500), "a" * 64, settings.identity,
        days[production_fit_end - windows.fitting:production_fit_end], days[-PRODUCTION_CALIBRATION_DAYS:],
        calibration, None, tree.model_to_string(),
        windows=windows, training_calendar=(*days, days[-1] + timedelta(days=1)),
        source_cutoff=days[-1] + timedelta(days=1), trained_at=datetime(2026, 1, 1, tzinfo=timezone(timedelta(hours=8))),
        fit_settings_hash=settings.fitting_identity,
        early_stopping_dates=days[production_early_end - windows.early:production_early_end],
        diagnostic=TomorrowDiagnosticAssessment(
            "d" * 64, days[:windows.fitting], days[diag_early_end - windows.early:diag_early_end],
            days[diag_cal_begin:diag_cal_end], days[assess_begin:], 1, 0, 0.2, 0, 1, 0,
            calibration, 0.25, 0.24, 0.23, 1.1,
        ),
    )
