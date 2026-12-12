"""The strategy switch preserves all unowned content and all siblings."""

from pathlib import Path

import pytest

from tests.helpers.training.profiles.v3.profile import D25_TARGET, _publish_profile
from trader.training.infra.d25.probability_model import LoadD25ScoringProfile
from trader.training.infra.d25.v3.contracts import V3_D25_PROFILE
from trader.training.infra.model_bundles import profile_publication


@pytest.mark.parametrize("damage", ("profile_link", "directory_link", "file_link", "extra", "unresolved"))
def test_unowned_or_unresolved_data_blocks_the_switch_before_any_deletion(tmp_path, damage):
    _publish_profile(tmp_path, V3_D25_PROFILE)
    root = tmp_path / "v3"
    destination = root / "d25"
    if damage == "extra":
        (destination / "operator").write_text("keep")
    elif damage == "unresolved":
        (tmp_path / (".v3.d25.replaced." + "b" * 32)).mkdir()
    else:
        target = {"profile_link": root, "directory_link": destination, "file_link": destination / "model.json"}[damage]
        protected = tmp_path / "private"
        target.rename(protected)
        target.symlink_to(protected, target_is_directory=protected.is_dir())
    before = {path: path.read_bytes() for path in tmp_path.rglob("*") if path.is_file()}
    with pytest.raises(ValueError):
        _publish_profile(tmp_path, V3_D25_PROFILE)
    assert {path: path.read_bytes() for path in tmp_path.rglob("*") if path.is_file()} == before
    assert not tuple(tmp_path.glob(".v3.d25.publication.*"))


@pytest.mark.parametrize("damage", ("metadata", "extra", "failure", "old_unknown", "previous"))
def test_stage_failure_never_promotes_a_candidate_or_removes_operator_files(tmp_path, monkeypatch, damage):
    _publish_profile(tmp_path, V3_D25_PROFILE)
    root = tmp_path / "v3/d25"
    previous = {path: path.read_bytes() for path in root.iterdir()}
    fsync = profile_publication._fsync_directory
    preserved = []

    def after_write(directory):
        fsync(directory)
        if not directory.name.startswith(".v3.d25.publication."):
            return
        if damage == "failure":
            raise OSError("fixture disk failure")
        if damage == "metadata":
            (directory / "metadata.json").write_text("{}")
        else:
            if damage == "previous":
                directory = tmp_path / (".v3.d25.replaced." + "b" * 32)
                directory.mkdir()
            if damage == "old_unknown":
                directory = root
            keep = directory / "operator"
            keep.write_text("keep")
            preserved.append(keep)

    monkeypatch.setattr(profile_publication, "_fsync_directory", after_write)
    with pytest.raises(OSError if damage == "failure" else ValueError):
        _publish_profile(tmp_path, V3_D25_PROFILE)
    assert {path: path.read_bytes() for path in previous} == previous
    assert all(path.read_text() == "keep" for path in preserved)
    assert bool(tuple(tmp_path.glob(".v3.d25.publication.*"))) == (damage == "extra")


def test_foreign_file_in_backup_is_preserved_after_a_successful_switch(tmp_path, monkeypatch, caplog):
    _publish_profile(tmp_path, V3_D25_PROFILE)
    rename = profile_publication.os.replace

    def keep_previous(source, destination):
        rename(source, destination)
        if Path(destination) == tmp_path / "v3/d25":
            previous, = tmp_path.glob(".v3.d25.replaced.*")
            (previous / "operator").write_text("keep")

    monkeypatch.setattr(profile_publication.os, "replace", keep_previous)
    _publish_profile(tmp_path, V3_D25_PROFILE)
    previous, = tmp_path.glob(".v3.d25.replaced.*")
    assert (previous / "operator").read_text() == "keep"
    assert "strategy_model_directory_cleanup_failed" in caplog.text
    assert LoadD25ScoringProfile(tmp_path, "v3", D25_TARGET).publications


@pytest.mark.parametrize("missing", ("metadata.json", "model.json"))
def test_incomplete_owned_files_are_replaceable(tmp_path, missing):
    _publish_profile(tmp_path, V3_D25_PROFILE)
    (tmp_path / "v3/d25" / missing).unlink()
    _publish_profile(tmp_path, V3_D25_PROFILE)
    assert LoadD25ScoringProfile(tmp_path, "v3", D25_TARGET).publications
