"""Hard exit at the backup rename in a dedicated publisher subprocess."""

import os
from pathlib import Path
from unittest.mock import patch

from tests.helpers.training.tomorrow_probability import TomorrowV3ModelFixture
from trader.training.infra.model_bundles import profile_publication
from trader.training.infra.tomorrow.probability_model import PublishTomorrowProbabilityModel


def InterruptTomorrowPublication(model_root: str, project_root: str) -> None:
    replace_directory = os.replace

    def stop_after_rename(source: Path, target: Path) -> None:
        replace_directory(source, target)
        if target.name.startswith(".v3.tomorrow.replaced."):
            os._exit(79)

    with patch.object(profile_publication.os, "replace", stop_after_rename):
        PublishTomorrowProbabilityModel(Path(model_root), TomorrowV3ModelFixture(Path(project_root)))
