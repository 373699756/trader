"""Ambiguous or unowned publication residues stay untouched during explicit recovery."""

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from tests.helpers.training.profiles.v3.profile import D25_TARGET, _publish_profile
from tests.helpers.training.tomorrow_probability import TomorrowV3ModelFixture
from trader.recommendation.domain.publication.models import Strategy
from trader.training.infra.d25.probability_model import LoadD25ScoringProfile, RecoverD25ProbabilityModel
from trader.training.infra.d25.v3.contracts import V3_D25_PROFILE
from trader.training.infra.model_bundles.profile_publication import (
    ProfilePublicationBusyError,
    ProfilePublicationLock,
    PublishStrategyModelFiles,
    RecoverStrategyPublication,
    RequireStrategyPublicationReady,
)
from trader.training.infra.tomorrow.probability_model import (
    LoadTomorrowProbabilityModel,
    PublishTomorrowProbabilityModel,
    RecoverTomorrowProbabilityModel,
)


@pytest.mark.parametrize("strategy", (Strategy.TOMORROW, Strategy.D25))
def test_replacement_check_respects_lock_and_preserves_late_backup(tmp_path: Path, strategy: Strategy) -> None:
    root = tmp_path / "v3"
    destination = root / strategy.value
    backup = tmp_path / (f".v3.{strategy.value}.replaced." + "a" * 32)
    PublishStrategyModelFiles(root, strategy, "first", "metadata")
    with ProfilePublicationLock(root), pytest.raises(ProfilePublicationBusyError):
        RequireStrategyPublicationReady(root, strategy, timeout_seconds=0)
    RequireStrategyPublicationReady(root, strategy)
    shutil.copytree(destination, backup)
    with pytest.raises(ValueError, match="unresolved previous strategy"):
        PublishStrategyModelFiles(root, strategy, "second", "changed")
    assert not tuple(tmp_path.glob(f".v3.{strategy.value}.publication.*"))
    for directory in (destination, backup):
        assert (directory / "model.json").read_bytes() == b"first"
        assert (directory / "metadata.json").read_bytes() == b"metadata"


def test_replacement_check_only_follows_unambiguous_recovery(tmp_path: Path) -> None:
    root = tmp_path / "v3"
    destination = root / "d25"
    backup = tmp_path / (".v3.d25.replaced." + "a" * 32)
    other = tmp_path / (".v3.d25.replaced." + "b" * 32)
    PublishStrategyModelFiles(root, Strategy.D25, "first", "metadata")
    destination.rename(backup)
    shutil.copytree(backup, other)
    validated: list[Path] = []
    with pytest.raises(ValueError, match="ambiguous"):
        RecoverStrategyPublication(root, Strategy.D25, validated.append)
    assert not validated and not destination.exists() and backup.is_dir() and other.is_dir()
    other.rename(tmp_path / "operator")
    RecoverStrategyPublication(root, Strategy.D25, validated.append)
    RequireStrategyPublicationReady(root, Strategy.D25)
    assert validated == [backup] and (destination / "model.json").read_bytes() == b"first"


@pytest.mark.parametrize("damage", ("ambiguous", "symlink", "extra_file", "model", "metadata", "suffix"))
def test_invalid_d25_generation_cannot_be_restored_or_destroyed(tmp_path, damage):
    _publish_profile(tmp_path, V3_D25_PROFILE)
    destination = tmp_path / "v3/d25"
    backup = tmp_path / (".v3.d25.replaced." + ("invalid" if damage == "suffix" else "a" * 32))
    destination.rename(backup)
    if damage == "ambiguous":
        shutil.copytree(backup, tmp_path / (".v3.d25.replaced." + "b" * 32))
    elif damage == "symlink":
        backup.rename(tmp_path / "away")
        backup.symlink_to(tmp_path / "away", target_is_directory=True)
    elif damage == "extra_file":
        (backup / "private").write_text("keep")
    elif damage in {"metadata", "model"}:
        (backup / f"{damage}.json").write_text("{}")
    before = {path: path.read_bytes() for path in backup.iterdir()}
    with pytest.raises(ValueError):
        RecoverD25ProbabilityModel(tmp_path, "v3")
    assert not destination.exists()
    assert {path: path.read_bytes() for path in backup.iterdir()} == before


def test_d25_recovery_requires_the_lock_and_never_promotes_an_unpublished_candidate(tmp_path):
    _publish_profile(tmp_path, V3_D25_PROFILE)
    destination = tmp_path / "v3/d25"
    previous = LoadD25ScoringProfile(tmp_path, "v3", D25_TARGET)
    candidate = tmp_path / ".v3.d25.publication.private"
    destination.rename(candidate)
    RecoverD25ProbabilityModel(tmp_path, "v3")
    assert candidate.is_dir() and not destination.exists()
    backup = tmp_path / (".v3.d25.replaced." + "1" * 32)
    candidate.rename(backup)
    with ProfilePublicationLock(tmp_path / "v3"), pytest.raises(ProfilePublicationBusyError):
        RecoverD25ProbabilityModel(tmp_path, "v3")
    assert backup.is_dir() and not destination.exists()
    RecoverD25ProbabilityModel(tmp_path, "v3")
    RecoverD25ProbabilityModel(tmp_path, "v3")
    assert LoadD25ScoringProfile(tmp_path, "v3", D25_TARGET).publications == previous.publications


def test_explicit_recovery_after_strategy_publisher_hard_exit(tmp_path):
    project = Path(__file__).resolve().parents[4]
    model = TomorrowV3ModelFixture(project)
    old_identity = PublishTomorrowProbabilityModel(tmp_path, model)
    sibling = tmp_path / "v3/d25"
    sibling.mkdir()
    (sibling / "model.json").write_bytes(b"sibling")
    completed = subprocess.run([
        sys.executable, "-c",
        "from tests.helpers.training.publication_interruption import InterruptTomorrowPublication; "
        "import sys; InterruptTomorrowPublication(*sys.argv[1:])", str(tmp_path), str(project),
    ], cwd=project, env={**os.environ, "PYTHONPATH": str(project / "src")}, timeout=45, check=False)
    assert completed.returncode == 79
    assert LoadTomorrowProbabilityModel(tmp_path, "v3", model.target, project_root=project) is None
    RecoverTomorrowProbabilityModel(tmp_path, "v3", project_root=project)
    RecoverTomorrowProbabilityModel(tmp_path, "v3", project_root=project)
    loaded = LoadTomorrowProbabilityModel(tmp_path, "v3", model.target, project_root=project)
    assert loaded is not None and loaded.identity == old_identity
    assert (sibling / "model.json").read_bytes() == b"sibling"


@pytest.mark.parametrize("damage", ("ambiguous", "invalid", "link"))
def test_strategy_recovery_rejects_ambiguous_or_invalid_backup_without_replacement(tmp_path, damage):
    model = TomorrowV3ModelFixture(Path(__file__).resolve().parents[4])
    PublishTomorrowProbabilityModel(tmp_path, model)
    head = tmp_path / "v3/tomorrow"
    backup = tmp_path / (".v3.tomorrow.replaced." + "a" * 32)
    head.rename(backup)
    if damage == "ambiguous":
        shutil.copytree(backup, tmp_path / (".v3.tomorrow.replaced." + "b" * 32))
    elif damage == "invalid":
        (backup / "model.json").write_text("{}", encoding="utf-8")
    else:
        backup.rename(tmp_path / "elsewhere")
        backup.symlink_to(tmp_path / "elsewhere", target_is_directory=True)
    with pytest.raises(ValueError):
        RecoverTomorrowProbabilityModel(tmp_path, "v3", project_root=Path(__file__).resolve().parents[4])
    with pytest.raises(ValueError, match="unresolved previous strategy"):
        PublishTomorrowProbabilityModel(tmp_path, model)
    assert not head.exists() and backup.exists()
