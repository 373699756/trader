"""One training-contract identity shared by fitting and maintenance observations."""

from __future__ import annotations

from importlib.metadata import version

from trader.infra.serialization.canonical import ContentHash
from trader.recommendation.domain.market.history_alignment import HISTORY_ALIGNMENT_CONTRACT
from trader.recommendation.domain.publication.models import Strategy
from trader.training.application.tomorrow_training import TOMORROW_TRAINING_COMPUTE_THREADS, TOMORROW_TRAINING_PEAK_RSS_MIB
from trader.training.domain.production_diagnostic_dates import PRODUCTION_DIAGNOSTIC_CONTRACT
from trader.training.domain.training_input_identity import TRAINING_INDUSTRY_POLICY
from trader.training.infra.implementation_identity import LaneTrainingImplementationIdentity
from trader.training.infra.model_bundles.contracts import TrainedHeadContract, TrainedProfileContract
from trader.training.infra.fitting_settings import FittingParameterDocument
from trader.training.infra.tcn.settings import TcnFittingParameters
from trader.training.infra.training_settings import ProfileTrainingSettings


def BuildTrainingContractHash(
    profile: TrainedProfileContract,
    contract: TrainedHeadContract,
    settings: ProfileTrainingSettings,
    *,
    compute_threads: int = TOMORROW_TRAINING_COMPUTE_THREADS,
) -> str:
    fitting = settings.fitting
    return ContentHash(
        {
            "implementation_identity": LaneTrainingImplementationIdentity(Strategy.D25, profile.profile_id),
            "dependencies": {name: version(name) for name in profile.dependency_names},
            "profile_id": profile.profile_id,
            "history_sessions": profile.history_sessions,
            "feature_day_axis": HISTORY_ALIGNMENT_CONTRACT,
            "fit_dates": settings.fit_dates,
            "algorithm": profile.algorithm,
            "strategy_head": contract.strategy.value,
            "compute_threads": fitting.compute_threads
            if isinstance(fitting, TcnFittingParameters)
            else compute_threads,
            "peak_rss_mib": TOMORROW_TRAINING_PEAK_RSS_MIB,
            "training_input_scope": "complete_manifest",
            "feature_manifest_hash": contract.feature_manifest.content_hash,
            "feature_ids": list(contract.feature_manifest.names),
            "feature_units": list(contract.feature_manifest.units),
            "label_target": contract.label_target,
            "maturity_sessions": contract.maturity_sessions,
            "diagnostic_date_contract": PRODUCTION_DIAGNOSTIC_CONTRACT,
            "industry_policy": TRAINING_INDUSTRY_POLICY,
            "model_parameters": FittingParameterDocument(fitting),
            "parallel_industries": 1,
            "calibration": "independent_d25_logit_calibration",
            "training_anchor": "15:00_close_proxy",
            "runtime_anchor": contract.runtime_anchor,
            "point_in_time_parity": False,
            "validation_scope": "daily_close_engineering_proxy",
            "research_holdout_status": "not_part_of_recent_production_diagnostic",
            "automatic_model_update": False,
            "production_authority": False,
        }
    )


__all__ = ["BuildTrainingContractHash"]
