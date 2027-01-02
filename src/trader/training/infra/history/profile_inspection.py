"""Share verified maintenance receipts for unchanged V2/V3 D25 directories."""

import os
import stat
import threading
import time
from dataclasses import dataclass
from pathlib import Path

from trader.recommendation.domain.scoring.profile_identity import ScoringProfileId
from trader.training.domain.model_publication import ModelPublicationIdentity
from trader.training.infra.d25.probability_model import D25ProbabilityBinding, ReadD25Metadata
from trader.training.infra.model_bundles.contracts import TrainedProfileContract
from trader.training.infra.model_bundles.profile_publication import (
    ProfilePublicationBusyError,
    ProfilePublicationLock,
)
from trader.training.infra.model_bundles.shared_models import IsSharedModels


@dataclass(frozen=True, slots=True)
class D25Publication:
    binding: D25ProbabilityBinding
    identity: ModelPublicationIdentity


def InspectD25Publication(root: Path, profile: TrainedProfileContract) -> tuple[D25Publication, ...]:
    if root.name != profile.profile_id:
        raise ValueError("d25_publication_path_mismatch")
    published = ReadD25Metadata(root.parent, profile.profile_id, cancel_requested=lambda: False)
    if published is None:
        raise FileNotFoundError(root / "d25")
    return (D25Publication(*published),)


@dataclass(frozen=True, slots=True)
class _VerifiedProfile:
    root: Path
    generation: tuple[tuple[int, ...], ...]
    contract: TrainedProfileContract
    heads: tuple[D25Publication, ...]


class StartupProfileInspections:
    """Keep one lightweight receipt per repeated profile in this system."""

    def __init__(self) -> None:
        self._verified: dict[ScoringProfileId, _VerifiedProfile] = {}
        self._locks = {"v2": threading.Lock(), "v3": threading.Lock()}

    def inspect(self, root: Path, profile: TrainedProfileContract) -> tuple[D25Publication, ...]:
        if (IsSharedModels(root.parent) or os.name != "posix" or profile.profile_id not in self._locks
                or tuple(head.directory_name for head in profile.heads) != ("d25",)):
            return InspectD25Publication(root, profile)
        if not root.parent.is_dir():
            raise FileNotFoundError(root)
        deadline = time.monotonic() + 2.0
        lock = self._locks[profile.profile_id]
        if not lock.acquire(timeout=2.0):
            raise ProfilePublicationBusyError("model_publication_busy")
        try:
            return self._inspect(root, profile, deadline)
        finally:
            lock.release()

    def _inspect(
        self, root: Path, profile: TrainedProfileContract, deadline: float,
    ) -> tuple[D25Publication, ...]:
        with ProfilePublicationLock(root, max(0.0, deadline - time.monotonic())):
            generation = _generation(root)
            cached = self._verified.get(profile.profile_id)
            if cached is not None and cached.root == root and cached.contract == profile and cached.generation == generation:
                return cached.heads
        heads = InspectD25Publication(root, profile)
        with ProfilePublicationLock(root, max(0.0, deadline - time.monotonic())):
            if _generation(root) != generation:
                raise ProfilePublicationBusyError("model publication changed during startup inspection")
            self._verified[profile.profile_id] = _VerifiedProfile(root, generation, profile, heads)
        return heads


def _generation(root: Path) -> tuple[tuple[int, ...], ...]:
    directory = root / "d25"
    paths = ((root, True), (directory, True), (directory / "metadata.json", False), (directory / "model.json", False))
    stamps = []
    for path, is_directory in paths:
        info = path.lstat()
        if not (stat.S_ISDIR(info.st_mode) if is_directory else stat.S_ISREG(info.st_mode)):
            raise ValueError("d25_startup_generation_has_invalid_file_type")
        stamps.append((info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns))
    return tuple(stamps)
