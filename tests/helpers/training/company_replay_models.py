"""Small matched publications for capture and end-to-end replay tests."""

from __future__ import annotations

import math
from dataclasses import replace
from datetime import timedelta
from pathlib import Path

import lightgbm as lgb
import numpy as np

from tests.helpers.training.company_replay import REPLAY_CALENDAR
from tests.helpers.training.configuration import TcnFittingParametersFixture, V1TrainingSettingsFixture
from tests.helpers.training.history_training_due import DiagnosticRunFixture
from tests.helpers.training.profiles.v3.profile import TreeModelFixture
from tests.helpers.training.tomorrow_probability import TomorrowV3ModelFixture
from trader.infra.serialization.canonical import ContentHash
from trader.recommendation.domain.market.tomorrow_probability import TOMORROW_FEATURE_NAMES
from trader.recommendation.domain.market.v1.features import LEARNED_RANK_FEATURE_IDS
from trader.recommendation.domain.publication.models import Strategy
from trader.recommendation.domain.scoring.profile_identity import SCORING_PROFILE_IDS, ScoringProfileId
from trader.training.domain.d25_assessment import D25Checkpoint
from trader.training.domain.tcn_checkpoints import TcnCheckpointEpochs
from trader.training.domain.tomorrow_probability import TomorrowEpochAssessment
from trader.training.domain.v1.learned_rank import LEARNED_RANK_CONTRACT, BuildLearnedRankDateSplit
from trader.training.infra.d25.contracts import StandardD25Profile
from trader.training.infra.d25.probability_model import D25ProbabilityModel, PublishD25Probability
from trader.training.infra.d25.v1.model import D25LogisticModel
from trader.training.infra.d25.v5.probability import D25TcnModel
from trader.training.infra.tcn.manifest import SEQUENCE_FEATURE_IDS
from trader.training.infra.tcn.tensors import TcnTensor, TensorShapes
from trader.training.infra.tomorrow.dates import PRODUCTION_CALIBRATION_DAYS, TomorrowWindows
from trader.training.infra.tomorrow.probability_model import (
    PublishTomorrowProbabilityModel,
    TomorrowFeatureNames,
    TomorrowProbabilityModel,
)
from trader.training.infra.tomorrow.settings import LoadTomorrowFitSettings
from trader.training.infra.tomorrow.v1.model import LogisticTomorrowModel
from trader.training.infra.tomorrow.v5.model import TomorrowTcnModel


def _tensors(width: int) -> tuple[TcnTensor, ...]:
    architecture = TcnFittingParametersFixture().architecture
    return tuple(
        TcnTensor(name, shape, (0.0,) * math.prod(shape))
        for name, shape in TensorShapes(width - len(SEQUENCE_FEATURE_IDS), architecture)
    )


def _tomorrow_model(directory: Path, profile: ScoringProfileId) -> TomorrowProbabilityModel:
    template = TomorrowV3ModelFixture(directory)
    if profile == "v3":
        return template
    settings = LoadTomorrowFitSettings(directory, profile)
    windows = TomorrowWindows(settings)
    end = windows.fitting + windows.reserve
    calendar = tuple(REPLAY_CALENDAR.previous_at.date() - timedelta(days=i) for i in reversed(range(end + 1)))
    fit, early, calibration = (
        calendar[start:stop] for start, stop in windows.partitions(end, PRODUCTION_CALIBRATION_DAYS)
    )
    fit_end = end - windows.assessment
    diagnostic = tuple(
        calendar[start:stop] for start, stop in windows.partitions(fit_end - windows.embargo, windows.calibration)
    )
    logistic, tree, tcn = None, None, None
    if profile == "v1":
        logistic = LogisticTomorrowModel((0.,) * 3, ((0.,) * 3,) * 6, (0.0,) * 6, (1.0,) * 6)
    elif profile == "v2":
        tree = lgb.train(
            {"objective": "multiclass", "num_class": 3, "num_threads": 1, "verbosity": -1, "min_data_in_leaf": 1},
            lgb.Dataset(np.eye(6), label=[0, 1, 2] * 2, feature_name=list(TOMORROW_FEATURE_NAMES)),
            num_boost_round=1,
        ).model_to_string()
    else:
        params = TcnFittingParametersFixture()
        width = len(TomorrowFeatureNames(profile))
        tcn = TomorrowTcnModel((0.0,) * width, (1.0,) * width, params.dropout, _tensors(width), params.architecture)
    return replace(
        template, profile=profile, training_contract_hash=settings.identity, fit_settings_hash=settings.fitting_identity,
        logistic=logistic, lightgbm=tree, tcn=tcn, windows=windows, training_calendar=calendar,
        fitting_dates=fit, early_stopping_dates=early, calibration_dates=calibration, source_cutoff=calendar[-1],
        trained_at=REPLAY_CALENDAR.previous_at, diagnostic=replace(
            template.diagnostic, fitting_dates=diagnostic[0], early_stopping_dates=diagnostic[1],
            calibration_dates=diagnostic[2], assessment_dates=calendar[fit_end:end],
            hits=None if profile == "v1" else 0, seats=None if profile == "v1" else 1,
            unsettled=None if profile == "v1" else 0,
            checkpoints=tuple(
                TomorrowEpochAssessment(epoch, 0.24, 0.23, 0.2, 1.1, 0, 1, 0, 0.)
                for epoch in TcnCheckpointEpochs(TcnFittingParametersFixture().epochs)
            ) if profile == "v5" else (),
        ),
    )


def _d25_model(profile: ScoringProfileId) -> D25ProbabilityModel:
    if profile in ("v2", "v3"):
        return TreeModelFixture(StandardD25Profile(profile))
    template = TreeModelFixture(StandardD25Profile("v3"))
    if profile == "v1":
        settings = V1TrainingSettingsFixture()
        calendar = tuple(template.binding.source_cutoff - timedelta(days=i) for i in reversed(range(900)))
        split = BuildLearnedRankDateSplit(calendar, settings, maturity_sessions=5)
        binding = replace(
            template.binding, date_settings=settings, training_calendar=calendar,
            training_contract_hash=ContentHash((LEARNED_RANK_CONTRACT, settings)),
        )
        model = D25LogisticModel((0.0,) * 10, (1.0,) * 10, (0.0,) * 3, ((0.0,) * 3,) * 10)
        return replace(
            template, profile=profile, binding=binding, features=LEARNED_RANK_FEATURE_IDS,
            fitting_dates=split.fitting, calibration_dates=split.calibration, industry_models=(("", model),),
        )
    lane = StandardD25Profile(profile)
    binding, diagnostic = DiagnosticRunFixture(lane, replace(template.binding, date_settings=30))
    features = lane.head_for_strategy(Strategy.D25).feature_manifest.names
    industry = binding.industry_snapshot.members[0].reference.industry_id
    width = len(features)
    params = TcnFittingParametersFixture()
    tcn = D25TcnModel((0.0,) * width, (1.0,) * width, params.dropout, _tensors(width), params.architecture)
    return replace(
        template, profile=profile, binding=binding, features=features,
        fitting_dates=diagnostic.fitting_dates, calibration_dates=diagnostic.calibration_dates,
        industry_models=((industry, tcn),),
        assessment=replace(
            template.assessment,
            checkpoints=tuple(
                D25Checkpoint(epoch, 0.15, 0.18, 0.2, 0.9, 20, 40) for epoch in TcnCheckpointEpochs(params.epochs)
            ),
        ),
    )


def PublishReplayModels(root: Path, project: Path) -> None:
    for profile in SCORING_PROFILE_IDS:
        PublishTomorrowProbabilityModel(root, _tomorrow_model(project, profile))
        PublishD25Probability(root, _d25_model(profile))
