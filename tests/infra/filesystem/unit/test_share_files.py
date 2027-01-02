"""The local share combines independent model receipts and a sealed download batch."""

import json
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from trader.infra.process_lock import ProcessLock, ProcessLockError
from trader.infra.serialization.canonical import CanonicalJsonBytes
from trader.infra.serialization.shared_manifest import COMPANY_FILES, REFERENCE_FILES
from trader.infra.share_files import ReadShare, ReadShareDownload, ReadShareIdentity, ReadSharePair, ShareFile, UpdateShare

_DAY = datetime(2027, 1, 2, 10, tzinfo=ZoneInfo("Asia/Shanghai"))
_LATER = _DAY + timedelta(days=2)


def _download():
    return tuple(
        ShareFile(f"{group}/{name}", b'{"meta":{}}\n' if name.endswith(".json") else b'{"value":2}\n')
        for group, names in (("company", COMPANY_FILES), ("meta", REFERENCE_FILES))
        for name in names
    )


def _pair(prefix="models/v1/tomorrow", at=_LATER):
    metadata = CanonicalJsonBytes({"trained_at": at})
    return (ShareFile(f"{prefix}/model.json", b'{"model":1}'), ShareFile(f"{prefix}/metadata.json", metadata))


@pytest.mark.parametrize("models_first", [True, False])
def test_partial_model_updates_preserve_download_and_independent_cutoffs(tmp_path, models_first):
    root = tmp_path / "share"
    assert ReadShare(root) is None
    steps = ((_pair(), _LATER), (_download(), _DAY))
    for files, cutoff in steps if models_first else reversed(steps):
        changed = UpdateShare(root, files, cutoff)
        assert changed == (*(item.path for item in files), "manifest.json")
        assert not UpdateShare(root, files, cutoff)
    first = ReadShare(root)
    assert first.identity == ReadShareIdentity(root)
    assert first.cutoff == _LATER and first.download_cutoff == _DAY
    assert len(first.files) == 11
    assert ReadSharePair(root, "v2", "d25") is None
    assert ReadSharePair(root, "v1", "tomorrow", include_model=False) == (None, _pair()[1].contents)
    assert ReadSharePair(root, "v1", "tomorrow") == tuple(item.contents for item in _pair())
    original = {item.path: (root / item.path).stat().st_mtime_ns for item in first.files}
    UpdateShare(root, _pair("models/v2/d25", _DAY), _DAY)
    latest = ReadShare(root)
    assert latest.cutoff == _LATER and len(latest.files) == 13
    assert all((root / name).stat().st_mtime_ns == stamp for name, stamp in original.items())
    files = json.loads((root / "manifest.json").read_bytes())["files"]
    assert {row["path"] for row in files} == {item.path for item in latest.files}
    model = next(row for row in files if row["path"] == "models/v2/d25/model.json")
    assert model["dependencies"] == ["models/v2/d25/metadata.json"]


def test_download_reader_validates_inventory_and_download_without_loading_models(tmp_path):
    root = tmp_path / "share"
    UpdateShare(root, _pair(), _LATER)
    assert ReadShareDownload(root) is None
    UpdateShare(root, _download(), _DAY)
    model = root / _pair()[0].path
    model.write_bytes(b'{"model":2}')
    download = ReadShareDownload(root)
    assert download.identity == ReadShareIdentity(root) and download.download_cutoff == _DAY
    assert len(download.files) == 9 and set(download.files) == set(_download())
    with pytest.raises(ValueError, match="share_file_mismatch"):
        ReadShare(root)
    model.write_bytes(b"{}")
    with pytest.raises(ValueError, match="share_file_size_mismatch"):
        ReadShareDownload(root)
    model.write_bytes(_pair()[0].contents)
    (root / "company/coverage.jsonl").write_bytes(b'{"value":3}\n')
    with pytest.raises(ValueError, match="share_file_mismatch"):
        ReadShareDownload(root)


def test_missing_conflicting_and_concurrent_updates_cannot_overwrite_a_valid_group(tmp_path):
    root = tmp_path / "share"
    files = _pair()
    UpdateShare(root, files, _LATER)
    original = ReadShare(root)
    assert original.download_cutoff is None
    invalid = (
        files[:1], files + files, _pair("models/v4/tomorrow"), _pair("../v1/d25"), _pair(at=_DAY),
        (ShareFile(files[0].path, b"{}"), files[1]), _download()[:-1],
    )
    for attempt in invalid:
        with pytest.raises(ValueError):
            UpdateShare(root, attempt, _LATER)
    with ProcessLock(tmp_path / ".share.lock"), pytest.raises(ProcessLockError):
        UpdateShare(root, _download(), _DAY)
    assert ReadShare(root) == original


def test_cancel_new_group_before_manifest_removes_candidate_directories(tmp_path):
    root = tmp_path / "share"
    UpdateShare(root, _download(), _DAY)
    first = ReadShare(root)
    manifest = (root / "manifest.json").read_bytes()

    def check():
        if (root / "models/v1/tomorrow/metadata.json").exists():
            raise InterruptedError("cancelled")

    with pytest.raises(InterruptedError):
        UpdateShare(root, _pair(), _LATER, check=check)
    assert not (root / "models").exists()
    assert (root / "manifest.json").read_bytes() == manifest
    assert ReadShare(root) == first


@pytest.mark.parametrize("damage", ["model", "extra", "link", "missing", "dependencies"])
def test_readers_and_updates_reject_wrong_files(tmp_path, damage):
    root = tmp_path / "share"
    UpdateShare(root, _pair(), _LATER)
    first = ReadShareIdentity(root)
    model = root / _pair()[0].path
    if damage == "model":
        model.write_bytes(b'{"model":2}')
        assert ReadShareIdentity(root) != first
    elif damage == "extra":
        (root / "extra").mkdir()
    elif damage == "link":
        other = model.rename(tmp_path / "other")
        model.symlink_to(other)
    elif damage == "missing":
        model.unlink()
    else:
        path = root / "manifest.json"
        doc = json.loads(path.read_bytes())
        doc["files"][-1]["dependencies"] = []
        path.write_bytes(CanonicalJsonBytes(doc))
    with pytest.raises((OSError, ValueError)):
        ReadShare(root)
    with pytest.raises((OSError, ValueError)):
        ReadSharePair(root, "v1", "tomorrow")
    with pytest.raises((OSError, ValueError)):
        UpdateShare(root, _download(), _DAY)
    assert not (root / "company").exists()


def test_replacing_the_manifest_during_a_read_rejects_the_entire_batch(tmp_path, monkeypatch):
    root = tmp_path / "share"
    UpdateShare(root, _download(), _DAY)
    manifest = root / "manifest.json"
    replacement = tmp_path / "replacement"
    replacement.write_bytes(manifest.read_bytes())
    entry = ShareFile.entry

    def changed(item):
        if replacement.exists():
            Path.replace(replacement, manifest)
        return entry(item)

    monkeypatch.setattr(ShareFile, "entry", changed)
    with pytest.raises(ValueError, match="changed_during_read"):
        ReadShare(root)
