"""Simulate a hard exit on either side of an atomic D25 directory switch."""

import os
from pathlib import Path
from unittest.mock import patch

from trader.download.infra.history_control_index import HistoryMaintenanceLock
from trader.recommendation.domain.publication.models import Strategy
from trader.training.infra.model_bundles.profile_publication import PublishStrategyModelFiles


def CrashProfilePublication(model_root: Path, profile_id: str, point: str) -> None:
    profile_root = model_root / profile_id
    directory = profile_root / "d25"
    replace = os.replace

    def crash_replace(source: str | Path, destination: str | Path) -> None:
        replace(source, destination)
        if point == "old_moved" and Path(source) == directory:
            os._exit(86)
        if point == "new_moved" and Path(destination) == directory:
            os._exit(86)

    with HistoryMaintenanceLock(model_root / f".{profile_id}.training.lock"):
        with patch("os.replace", crash_replace):
            PublishStrategyModelFiles(
                profile_root, Strategy.D25,
                (directory / "model.json").read_text(encoding="utf-8"),
                (directory / "metadata.json").read_text(encoding="utf-8"),
            )
