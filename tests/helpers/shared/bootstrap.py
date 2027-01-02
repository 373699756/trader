from __future__ import annotations

import json
import shutil
from datetime import date
from pathlib import Path

from tests.helpers.training.profiles.v3.profile import D25_TARGET, _publish_profile
from trader.infra.serialization.shared_manifest import ReadShareTrainingTime
from trader.infra.settings.data_paths import DataPaths
from trader.infra.share_files import ShareFile, UpdateShare
from trader.recommendation.application.ports.loaded_profile import LoadedScoringProfile
from trader.recommendation.domain.market.return_probabilities import ReturnProbabilities
from trader.recommendation.domain.publication.models import Strategy
from trader.recommendation.domain.scoring.profile_identity import ScoringProfileId
from trader.training.domain.model_publication import ModelPublicationIdentity
from trader.training.infra.d25.probability_model import LoadD25ScoringProfile
from trader.training.infra.d25.v2.contracts import V2_D25_PROFILE
from trader.training.infra.d25.v3.contracts import V3_D25_PROFILE

PROJECT_ROOT = Path(__file__).resolve().parents[3]


class TomorrowPredictor:
    def __init__(self, profile: ScoringProfileId, identity: str) -> None:
        self.identity = identity
        self.publication = ModelPublicationIdentity(
            profile, Strategy.TOMORROW, identity, identity, date(2026, 8, 1),
            "b" * 64, "c" * 64, probability_hash=identity,
        )

    def predict_probabilities(self, rows: tuple[tuple[float, ...], ...]) -> tuple[ReturnProbabilities, ...]:
        return (ReturnProbabilities(0.35, 0.4, 0.25),) * len(rows)


def LoadD25Fixture(root: Path, profile: ScoringProfileId) -> LoadedScoringProfile:
    return LoadD25ScoringProfile(root, profile, D25_TARGET)


def ShareBootstrapModels(tmp_path: Path) -> None:
    """Install only the local model pairs as a verified batch for application startup."""
    paths = DataPaths(tmp_path / "data")
    files = []
    times = []
    for metadata in sorted(paths.models.glob("*/*/metadata.json")):
        prefix = "models/" + metadata.parent.relative_to(paths.models).as_posix()
        contents = metadata.read_bytes()
        files.append(ShareFile(f"{prefix}/metadata.json", contents))
        files.append(ShareFile(f"{prefix}/model.json", metadata.with_name("model.json").read_bytes()))
        times.append(ReadShareTrainingTime(contents))
    UpdateShare(paths.share, tuple(files), max(times))


def BuildBootstrapConfig(tmp_path: Path) -> Path:
    config_dir = tmp_path / "config"
    shutil.copytree(PROJECT_ROOT / "config", config_dir, dirs_exist_ok=True)
    strategy = json.loads((config_dir / "strategy.json").read_text(encoding="utf-8"))
    strategy["scoring_profile"] = "v2"
    strategy_path = config_dir / "strategy.json"
    strategy_path.write_text(json.dumps(strategy), encoding="utf-8")
    runtime = json.loads((config_dir / "runtime.json").read_text(encoding="utf-8"))
    runtime["runtime_dir"] = str(tmp_path / "runtime")
    runtime["strategy_config"] = str(strategy_path)
    runtime["long_watchlist"] = str(config_dir / "long_watchlist.json")
    reference_dir = tmp_path / "data/metadata"
    reference_dir.mkdir(parents=True, exist_ok=True)
    for profile in (V2_D25_PROFILE, V3_D25_PROFILE):
        _publish_profile(tmp_path / "data/train", profile)
    ShareBootstrapModels(tmp_path)
    path = config_dir / "runtime.json"
    path.write_text(json.dumps(runtime), encoding="utf-8")
    return path


def BuildStrategyProfileConfig(tmp_path: Path, profile: str) -> Path:
    path = BuildBootstrapConfig(tmp_path)
    strategy_path = path.parent / "strategy.json"
    strategy = json.loads(strategy_path.read_text(encoding="utf-8"))
    strategy["scoring_profile"] = profile
    strategy_path.write_text(json.dumps(strategy), encoding="utf-8")
    return path
