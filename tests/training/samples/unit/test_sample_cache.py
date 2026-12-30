
import os
import sqlite3
from datetime import date, timedelta
from multiprocessing import get_context
from pathlib import Path

import pytest

from tests.helpers.shared.configuration import SQLitePolicyFixture
from tests.helpers.training.training_resources import TrainingSampleSettingsFixture
from trader.download.infra.history_control_index import HistoryMaintenanceLock
from trader.infra.atomic_files.json import AtomicReadJson, AtomicWriteJson
from trader.infra.sqlite_connection import OpenSQLiteConnection, SQLiteSession
from trader.training.domain.training_dates import BuildTrainingDateSplit, TrainingDateSplit
from trader.training.infra.d25.v3.contracts import V3_D25_PROFILE
from trader.training.infra.sample_cache import PruneEmptySampleDirectories, TrainingSampleCache
from trader.training.infra.sample_index import SQLiteTrainingSampleIndex, TrainingSample
from trader.training.infra.sample_schema import TrainingFeatureNames


def test_read_only_samples_check_structure_and_split_without_a_format_number(tmp_path):
    split = BuildTrainingDateSplit(
        tuple(date(2020, 1, 1) + timedelta(days=i) for i in range(2000)), parent_manifest_hash="a" * 64
    )
    path = tmp_path / "samples.sqlite3"
    with SQLiteTrainingSampleIndex(path, ("first", "second"), sqlite_policy=SQLitePolicyFixture(), sample_settings=TrainingSampleSettingsFixture()) as samples:
        samples.prepare_for_model_fitting(split)
    original = path.read_bytes()
    for names, identity, error, reason in (
        (("second", "first"), split.content_hash, sqlite3.DatabaseError, "schema_unsupported"),
        (("first", "second"), "b" * 64, ValueError, "contract"),
    ):
        with pytest.raises(error, match=reason):
            SQLiteTrainingSampleIndex(path, names, prepared_split_hash=identity, sqlite_policy=SQLitePolicyFixture(), sample_settings=TrainingSampleSettingsFixture())
        assert path.read_bytes() == original
    with SQLiteSession(path) as connection:
        connection.run("PRAGMA user_version=1")
    original = path.read_bytes()
    with pytest.raises(sqlite3.DatabaseError, match="schema_unsupported"):
        SQLiteTrainingSampleIndex(path, ("first", "second"), prepared_split_hash=split.content_hash, sqlite_policy=SQLitePolicyFixture(), sample_settings=TrainingSampleSettingsFixture())
    assert path.read_bytes() == original
    with SQLiteSession(path) as connection:
        connection.run("PRAGMA user_version=0")
        connection.run("DROP TABLE sample_statistics")
    original = path.read_bytes()
    with pytest.raises(sqlite3.DatabaseError, match="schema_unsupported"):
        SQLiteTrainingSampleIndex(path, ("first", "second"), prepared_split_hash=split.content_hash, sqlite_policy=SQLitePolicyFixture(), sample_settings=TrainingSampleSettingsFixture())
    assert path.read_bytes() == original


def test_complete_cache_reopens_read_only_and_input_change_rebuilds(tmp_path):
    dates = tuple(date(2020, 1, 1) + timedelta(days=index) for index in range(2000))
    split = BuildTrainingDateSplit(dates, parent_manifest_hash="a" * 64)
    cache = TrainingSampleCache(tmp_path, "first-input", ("signal",), split.content_hash, sqlite_policy=SQLitePolicyFixture(), sample_settings=TrainingSampleSettingsFixture())
    with cache.open() as samples:
        samples.add_final(
            (
                TrainingSample(
                    "600001", split.model_fit_dates[0], "main", "bank", 1.0, (1.0,), 1
                ),
            )
        )
        samples.prepare_for_model_fitting(split)
        cache.seal(samples)
    with cache.open() as samples:
        assert cache.reused and samples.count() == 1
        samples.require_split(split)
        assert tuple(samples._connection.run("PRAGMA mmap_size").fetchone()) == (0,)
        assert tuple(samples._connection.run("PRAGMA temp_store").fetchone()) == (1,)
    for name, filename in (
        ("sample-fit-abcdefgh", "training-features.bin"),
        ("sample-fit-12345678", "validation-features.bin"),
        ("sample-fit-87654321", "validation-labels.bin"),
    ):
        workspace = tmp_path / name
        workspace.mkdir()
        (workspace / filename).write_bytes(b"scratch")
    unrelated = tmp_path / "preserved"
    unrelated.mkdir()
    with cache.open() as samples:
        assert cache.reused and samples.count() == 1
    assert not tuple(tmp_path.glob("sample-fit-*"))
    assert unrelated.is_dir()
    with cache.path.open("ab") as handle:
        handle.write(b"corrupted-tail")
    with cache.open() as samples:
        assert not cache.reused and samples.count() == 0
    changed = TrainingSampleCache(tmp_path, "changed-input", ("signal",), split.content_hash, sqlite_policy=SQLitePolicyFixture(), sample_settings=TrainingSampleSettingsFixture())
    with changed.open() as samples:
        assert not changed.reused and samples.count() == 0
    changed.clear()
    assert not changed.path.exists()


def test_normal_reuse_skips_digest_but_explicit_audit_reads_content(tmp_path, monkeypatch):
    split = BuildTrainingDateSplit(tuple(date(2020, 1, 1) + timedelta(days=i) for i in range(2000)), parent_manifest_hash="a" * 64)
    cache = TrainingSampleCache(tmp_path, "input", ("signal",), split.content_hash, sqlite_policy=SQLitePolicyFixture(), sample_settings=TrainingSampleSettingsFixture())
    with cache.open() as samples:
        samples.prepare_for_model_fitting(split)
        with pytest.raises(RuntimeError, match="sealed"):
            samples.add_final(())
        cache.seal(samples)
    calls = []
    monkeypatch.setattr("trader.training.infra.sample_cache._digest", lambda *args: calls.append(args) or "0" * 64)
    reused = TrainingSampleCache(tmp_path, "input", ("signal",), split.content_hash, sqlite_policy=SQLitePolicyFixture(), sample_settings=TrainingSampleSettingsFixture())
    assert reused.inspect() and reused.inspect()
    assert calls == []
    assert not reused.audit()
    assert len(calls) == 1


def test_partial_cache_is_never_reused(tmp_path):
    cache = TrainingSampleCache(tmp_path, "same-input", ("signal",), "split", sqlite_policy=SQLitePolicyFixture(), sample_settings=TrainingSampleSettingsFixture())
    with cache.open():
        pass
    with cache.open() as samples:
        assert not cache.reused and samples.count() == 0


def test_failed_sample_initialization_closes_sqlite_connection(tmp_path, monkeypatch):
    connections = []

    def failing_connect(*args, **kwargs):
        connection = OpenSQLiteConnection(*args, **kwargs)
        connections.append(connection)
        return connection

    def fail_schema(*args, **kwargs):
        raise sqlite3.OperationalError("fixture cannot initialize database")

    monkeypatch.setattr("trader.training.infra.sample_index.OpenSQLiteConnection", failing_connect)
    monkeypatch.setattr("trader.training.infra.sample_index.EnsureSQLiteSchema", fail_schema)
    cache = TrainingSampleCache(tmp_path, "input", ("signal",), "split", sqlite_policy=SQLitePolicyFixture(), sample_settings=TrainingSampleSettingsFixture())
    with pytest.raises(sqlite3.OperationalError, match="cannot initialize"):
        cache.open()
    assert not cache.manifest.exists()
    assert len(connections) == 1
    with pytest.raises(sqlite3.ProgrammingError, match="closed"):
        connections[0].run("SELECT 1")


def test_empty_sample_directories_are_pruned_without_deleting_retained_cache(tmp_path):
    samples_root = tmp_path / "samples"
    v2_root = samples_root / "v2"
    v3_root = samples_root / "v3"
    v2_root.mkdir(parents=True)
    v3_root.mkdir()
    retained = v3_root / "samples.sqlite3"
    retained.write_bytes(b"retained")

    PruneEmptySampleDirectories(v2_root, samples_root)
    PruneEmptySampleDirectories(v3_root, samples_root)
    assert not v2_root.exists()
    assert retained.read_bytes() == b"retained"

    retained.unlink()
    PruneEmptySampleDirectories(v3_root, samples_root)
    assert not samples_root.exists()


def test_cache_reports_separate_byte_progress_and_cancelled_seal_is_not_reusable(tmp_path):
    split = BuildTrainingDateSplit(
        tuple(date(2020, 1, 1) + timedelta(days=i) for i in range(2000)), parent_manifest_hash="a" * 64
    )
    events = []
    cache = TrainingSampleCache(tmp_path, "input", ("signal",), split.content_hash, progress=lambda *event: events.append(event), sqlite_policy=SQLitePolicyFixture(), sample_settings=TrainingSampleSettingsFixture())
    with cache.open() as samples:
        samples.add_final(
            (
                TrainingSample(
                    "600001", split.model_fit_dates[0], "main", "bank", 1.0, (1.0,), 1
                ),
            )
        )
        samples.prepare_for_model_fitting(split)
        cache.seal(samples)
    assert cache.inspect()
    for phase in ("checking", "sealing"):
        selected = [item for item in events if item[0] == phase]
        size = cache.path.stat().st_size if phase == "sealing" else 1
        assert selected[0] == (phase, "started", 0, size)
        assert selected[-1] == (phase, "completed", size, size)
        assert all(0 <= done <= total == size for _, _, done, total in selected)

    def cancel(phase, state, done, total):
        if phase == "sealing" and state == "running":
            raise InterruptedError("cancelled")

    interrupted = TrainingSampleCache(tmp_path, "new-input", ("signal",), split.content_hash, progress=cancel, sqlite_policy=SQLitePolicyFixture(), sample_settings=TrainingSampleSettingsFixture())
    with interrupted.open() as samples:
        samples.prepare_for_model_fitting(split)
        with pytest.raises(InterruptedError):
            interrupted.seal(samples)
    assert not interrupted.manifest.exists()
    assert not interrupted.inspect()


def _matrix_cache(root: Path) -> tuple[TrainingSampleCache, TrainingDateSplit]:
    split = BuildTrainingDateSplit(
        tuple(date(2020, 1, 1) + timedelta(days=index) for index in range(2000)), parent_manifest_hash="a" * 64,
    )
    return (
        TrainingSampleCache(
            root,
            "matrix-fixture",
            TrainingFeatureNames(V3_D25_PROFILE.heads),
            split.content_hash,
            sqlite_policy=SQLitePolicyFixture(),
            sample_settings=TrainingSampleSettingsFixture(matrix_memory_bytes=0),
        ),
        split,
    )


def _sealed_matrix_cache(root: Path) -> TrainingSampleCache:
    cache, split = _matrix_cache(root)
    features = TrainingFeatureNames(V3_D25_PROFILE.heads)
    with cache.open() as samples:
        samples.add_final(
            TrainingSample(
                "600001",
                day,
                "main",
                "bank",
                1e8,
                tuple(float(index) for index in range(len(features))),
                1,
            )
            for day in (split.model_fit_dates[0], split.early_stopping_dates[0], split.calibration_dates[0])
        )
        samples.prepare_for_model_fitting(split)
        cache.seal(samples)
    assert cache.inspect()
    return cache


@pytest.mark.parametrize("open_for_fit", [False, True])
@pytest.mark.parametrize("changed", ["labels", "manifest"])
def test_preflight_change_aborts_without_rebuilding_or_reading_changed_labels(tmp_path, changed, open_for_fit):
    cache = _sealed_matrix_cache(tmp_path)
    with cache.open(inspected=True) as samples:
        assert samples.count() == 3
    if changed == "labels":
        with SQLiteSession(cache.path) as connection:
            connection.run("UPDATE samples SET target_d25_class=0")
        stamp = cache.path.stat()
        os.utime(cache.path, ns=(stamp.st_atime_ns, stamp.st_mtime_ns + 1_000_000_000))
    else:
        AtomicWriteJson(cache.manifest, {**AtomicReadJson(cache.manifest), "identity": "other"})
    with pytest.raises(ValueError, match="changed_after_inspection"):
        if open_for_fit:
            cache.open_prepared(cache.split_hash)
        else:
            cache.open(inspected=True)
    assert cache.path.exists() and cache.manifest.exists()
    assert not cache.inspect()
    with cache.open(inspected=True) as samples:
        assert not cache.reused and samples.count() == 0


def test_sealed_sample_pins_the_generation_before_the_fitting_reopen(tmp_path):
    cache, split = _matrix_cache(tmp_path)
    with cache.open() as samples:
        samples.prepare_for_model_fitting(split)
        cache.seal(samples)
    with cache.open_prepared(split.content_hash) as prepared:
        assert prepared.count() == 0
    cache.manifest.unlink()
    with pytest.raises(ValueError, match="changed_after_inspection"):
        cache.open_prepared(split.content_hash)


def test_preflight_rejects_replacement_even_if_size_and_modification_date_match(tmp_path):
    cache = _sealed_matrix_cache(tmp_path)
    before = cache.path.stat()
    replacement = tmp_path / "replacement.sqlite3"
    replacement.write_bytes(cache.path.read_bytes())
    os.utime(replacement, ns=(before.st_atime_ns, before.st_mtime_ns))
    replacement.replace(cache.path)
    with pytest.raises(ValueError, match="changed_after_inspection"):
        cache.open(inspected=True)


@pytest.mark.parametrize("digest", ("g" * 64, "A" * 64))
def test_sample_cache_rejects_noncanonical_digest_without_a_content_scan(tmp_path, monkeypatch, digest):
    cache = _sealed_matrix_cache(tmp_path)
    assert cache.inspect() and cache.audit()
    AtomicWriteJson(cache.manifest, {**AtomicReadJson(cache.manifest), "sha256": digest})
    monkeypatch.setattr("trader.training.infra.sample_cache._digest", lambda *_args: pytest.fail("invalid digest"))
    assert not cache.inspect() and not cache.audit()


def _crash_fitting_mapping(root: Path) -> None:
    cache, _split = _matrix_cache(root)
    contract = V3_D25_PROFILE.heads[0]
    with HistoryMaintenanceLock(root.parent.parent / "models/.v3.training.lock"):
        with cache.open() as samples:
            context = samples.d25_probability_training_data(
                samples.industry_counts(contract)[0], contract, lambda: None,
            )
            with context:
                os._exit(86)


def test_hard_exit_fitting_mappings_release_lock_and_preserve_sealed_samples(tmp_path):
    root = tmp_path / "samples/v3"
    cache = _sealed_matrix_cache(root)
    before = cache.path.read_bytes(), cache.manifest.read_bytes()
    process = get_context("spawn").Process(target=_crash_fitting_mapping, args=(root,))
    process.start()
    try:
        process.join(30)
        assert process.exitcode == 86
    finally:
        if process.is_alive():
            process.kill()
            process.join(5)
        process.close()
    residue = tuple(root.glob("sample-fit-*"))
    assert len(residue) == 1 and tuple(residue[0].glob("*.bin"))
    with HistoryMaintenanceLock(tmp_path / "models/.v3.training.lock"):
        with cache.open() as samples:
            assert cache.reused and samples.count() == 3
    assert not tuple(root.glob("sample-fit-*"))
    assert (cache.path.read_bytes(), cache.manifest.read_bytes()) == before


@pytest.mark.parametrize("partial", (False, True))
def test_recovery_accepts_empty_and_partially_created_matrix_workspaces(tmp_path, partial):
    cache = _sealed_matrix_cache(tmp_path / "samples/v3")
    before = cache.path.read_bytes(), cache.manifest.read_bytes()
    workspace = cache.root / "sample-fit-abcdefgh"
    workspace.mkdir()
    if partial:
        filename = "training-features.bin"
        (workspace / filename).write_bytes(b"partial mapping")
    with cache.open() as samples:
        assert cache.reused and samples.count() == 3
    assert not workspace.exists()
    assert (cache.path.read_bytes(), cache.manifest.read_bytes()) == before


@pytest.mark.parametrize("foreign", ("file", "directory", "symlink", "workspace_file", "workspace_symlink", "name"))
def test_matrix_recovery_rejects_unowned_objects_without_changing_the_sealed_cache(tmp_path, foreign):
    cache = _sealed_matrix_cache(tmp_path / "samples/v3")
    before = cache.path.read_bytes(), cache.manifest.read_bytes()
    workspace = cache.root / "sample-fit-abcdefgh"
    protected = tmp_path / "protected"
    protected.write_bytes(b"keep")
    if foreign == "workspace_file":
        workspace.write_bytes(b"unowned workspace")
    elif foreign == "workspace_symlink":
        workspace.symlink_to(protected)
    else:
        if foreign == "name":
            workspace = cache.root / "sample-fit-user-notes"
        workspace.mkdir()
        filename = "training-features.bin"
        if foreign == "name":
            (workspace / filename).write_bytes(b"keep")
        elif foreign == "file":
            (workspace / "notes").write_bytes(b"keep")
        elif foreign == "directory":
            (workspace / filename).mkdir()
            (workspace / filename / "notes").write_bytes(b"keep")
        else:
            (workspace / filename).symlink_to(protected)
    with pytest.raises(ValueError, match="unknown_matrix_workspace"):
        cache.open()
    assert workspace.exists() and protected.read_bytes() == b"keep"
    assert (cache.path.read_bytes(), cache.manifest.read_bytes()) == before


@pytest.mark.parametrize("invalid", ("first", "second"))
def test_all_fitting_namespaces_are_checked_before_any_mapping_is_removed(tmp_path, invalid):
    cache = _sealed_matrix_cache(tmp_path / "samples/v3")
    before = cache.path.read_bytes(), cache.manifest.read_bytes()
    paths = (
        ("first", "sample-fit-abcdefgh", "training-features.bin"),
        ("second", "sample-fit-12345678", "training-labels.bin"),
    )
    for kind, name, filename in paths:
        workspace = cache.root / name
        workspace.mkdir()
        (workspace / filename).write_bytes(b"owned scratch")
        if kind == invalid:
            (workspace / "notes").write_bytes(b"keep")
    with pytest.raises(ValueError, match="unknown_.*workspace"):
        cache.open()
    assert all((cache.root / name / filename).read_bytes() == b"owned scratch" for _kind, name, filename in paths)
    assert (cache.path.read_bytes(), cache.manifest.read_bytes()) == before


@pytest.mark.parametrize("filename", ("samples.sqlite3", "samples.sqlite3-journal"))
@pytest.mark.parametrize("foreign", ("symlink", "directory"))
def test_clear_validates_every_fixed_file_before_removing_the_manifest(tmp_path, filename, foreign):
    cache = _sealed_matrix_cache(tmp_path / "samples/v3")
    manifest = cache.manifest.read_bytes()
    path = cache.root / filename
    outside = tmp_path / "outside"
    if path.exists():
        original = path.read_bytes()
        path.rename(outside)
    else:
        original = b"keep"
        outside.write_bytes(original)
    if foreign == "symlink":
        path.symlink_to(outside)
    else:
        path.mkdir()
        (path / "notes").write_bytes(b"keep")
    with pytest.raises(ValueError, match="training_sample_cache_(symlink|unknown_file)"):
        cache.clear()
    assert cache.manifest.read_bytes() == manifest and cache.reused
    assert path.exists() and outside.read_bytes() == original


@pytest.mark.parametrize("foreign", ("symlink", "directory"))
def test_open_rejects_an_invalid_journal_before_removing_fitting_residue(tmp_path, foreign):
    cache = _sealed_matrix_cache(tmp_path / "samples/v3")
    before = cache.path.read_bytes(), cache.manifest.read_bytes()
    scratch = cache.root / "sample-fit-abcdefgh"
    scratch.mkdir()
    (scratch / "training-features.bin").write_bytes(b"owned scratch")
    journal = cache.root / "samples.sqlite3-journal"
    protected = tmp_path / "protected"
    protected.write_bytes(b"keep")
    if foreign == "symlink":
        journal.symlink_to(protected)
    else:
        journal.mkdir()
    with pytest.raises(ValueError, match="training_sample_cache_(symlink|unknown_file)"):
        cache.open()
    assert (scratch / "training-features.bin").read_bytes() == b"owned scratch"
    assert protected.read_bytes() == b"keep"
    assert (cache.path.read_bytes(), cache.manifest.read_bytes()) == before
