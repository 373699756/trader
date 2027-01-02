"""Synthetic close diagnostics consume an isolated copy of the manifested model set."""

from datetime import datetime
from pathlib import Path
from shutil import copyfile
from zoneinfo import ZoneInfo

import pytest

from scripts.recommendation.pipeline import close_capture
from tests.helpers.shared.configuration import PROJECT_ROOT
from trader.infra.serialization.canonical import CanonicalJsonBytes
from trader.infra.serialization.shared_manifest import COMPANY_FILES, REFERENCE_FILES
from trader.infra.share_files import ReadShare, ShareFile, UpdateShare


def test_close_capture_requires_all_eight_shared_pairs_and_isolates_only_models(tmp_path: Path) -> None:
    inputs = tmp_path / "inputs"
    (inputs / "config").mkdir(parents=True)
    for name in close_capture.company_capture._CONFIG_FILES:
        relative = Path("config") / f"{name}.json"
        copyfile(PROJECT_ROOT / relative, inputs / relative)
    root = inputs / "data/share"
    at = datetime(2027, 1, 2, tzinfo=ZoneInfo("Asia/Shanghai"))
    models = tuple(
        ShareFile(f"models/{profile}/{strategy}/{name}.json", contents)
        for profile in ("v1", "v2", "v3", "v5") for strategy in ("tomorrow", "d25")
        for name, contents in (("model", b"{}"), ("metadata", CanonicalJsonBytes({"trained_at": at})))
    )
    download = tuple(
        ShareFile(f"{folder}/{name}", b'{"meta":{}}' if name.endswith(".json") else b"")
        for folder, names in (("company", COMPANY_FILES), ("meta", REFERENCE_FILES)) for name in names
    )
    UpdateShare(root, (*download, *models[:-2]), at)
    with pytest.raises(ValueError, match="incomplete_shared_models"):
        close_capture._snapshot(inputs, tmp_path / "partial")
    UpdateShare(root, models[-2:], at)
    before = ReadShare(root)
    scratch = tmp_path / "scratch"
    settings = close_capture._snapshot(inputs, scratch)
    assert settings.data_paths.shared_models == scratch / "data/share/models"
    copied = ReadShare(settings.data_paths.share)
    assert copied and set(copied.files) == set(models) and copied.download_cutoff is None
    assert ReadShare(root) == before and not settings.data_paths.models.exists()
    (root / models[0].path).write_bytes(b"[]")
    with pytest.raises(ValueError, match="share_file_mismatch"):
        close_capture._snapshot(inputs, tmp_path / "damaged")
