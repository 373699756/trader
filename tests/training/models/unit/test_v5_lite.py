import hashlib
import json
import os
import time

import pytest

from scripts.core.catalog import SelectionArguments
from scripts.training.models.v5_lite import QualityPassed, _prepare
from scripts.training.samples.v5_samples import V5_SAMPLE_LAYOUT
from tests.helpers.shared.configuration import SQLitePolicyFixture
from tests.helpers.shared.tool_cli import BuildToolCommands, ParseBusinessOptions, ParseToolArguments
from tests.helpers.training.configuration import TraFittingParametersFixture
from tests.helpers.training.training_resources import TrainingSampleSettingsFixture
from trader.infra.atomic_files.json import AtomicWriteJson
from trader.infra.sqlite_connection import SQLiteConnectionOptions, SQLiteSession, SQLiteTransaction
from trader.training.infra.d25.v5.contracts import V5_D25_HEAD
from trader.training.infra.sample_schema import SampleFormatId


def test_v5_sample_diagnostic_reads_current_training_defaults():
    from scripts.training.models.v5_lite import TOOL_ROOT, _parameters

    fit_dates, parameters = _parameters(TOOL_ROOT / "config/training.json")
    assert (fit_dates, parameters.epochs, parameters.experts) == (250, 10, 3)


@pytest.mark.parametrize("epochs", (12, 18, 30))
def test_lite_comparison_rejects_a_retired_epoch_count_before_loading_samples(tmp_path, epochs):
    from scripts.training.models.v5_lite import TOOL_ROOT, _parameters

    config = json.loads((TOOL_ROOT / "config/training.json").read_text(encoding="utf-8"))
    profile, = (item for item in config["profiles"] if item["profile"] == "v5")
    profile["tra"]["epochs"] = epochs
    path = tmp_path / "training.json"
    AtomicWriteJson(path, config)
    with pytest.raises(ValueError, match="10 epochs"):
        _parameters(path)


def test_lite_quality_limits_and_missing_values_fail_closed():
    baseline = {"root_mean_squared_error": 0.01, "mean_daily_rank_ic": 0.02}
    assert QualityPassed(baseline, {"root_mean_squared_error": 0.0104, "mean_daily_rank_ic": 0.011})
    assert not QualityPassed(baseline, {"root_mean_squared_error": 0.0106, "mean_daily_rank_ic": 0.02})
    assert not QualityPassed(baseline, {"root_mean_squared_error": 0.01, "mean_daily_rank_ic": 0.009})
    assert not QualityPassed(baseline, {"root_mean_squared_error": 0.01, "mean_daily_rank_ic": None})
    assert not QualityPassed(baseline, {"root_mean_squared_error": float("nan"), "mean_daily_rank_ic": 0.02})


def test_lite_diagnostic_requires_explicit_output_and_routes_sample_input(tmp_path):
    with pytest.raises(ValueError, match="training-probe-directory"):
        ParseBusinessOptions(ParseToolArguments([*SelectionArguments('v5-lite')]))
    options = ParseBusinessOptions(
        ParseToolArguments(
            [
                *SelectionArguments('v5-lite'),
                "--training-probe-directory",
                str(tmp_path / "new"),
                "--v5-candidate-config",
                str(tmp_path / "candidate.json"),
                "--v5-sample-root",
                str(tmp_path / "source"),
                "--prepare-samples",
                "--prepare-only",
            ]
        )
    )
    (command,) = BuildToolCommands(options)
    assert command.name == "v5_lite"
    assert command.argv[command.argv.index("--sample-root") + 1] == str(tmp_path / "source")
    assert command.argv[-2:] == ("--prepare-samples", "--prepare-only")
    assert "--candidate-config" in command.argv
    with pytest.raises(ValueError, match="v5-candidate-config"):
        ParseBusinessOptions(ParseToolArguments([
            *SelectionArguments('v5-lite'), "--training-probe-directory", str(tmp_path / "new"),
            "--v5-sample-root", str(tmp_path / "source"), "--prepare-samples", "--prepare-only",
        ]))


@pytest.mark.parametrize("source_days", (61, 250, 750))
def test_real_comparison_snapshots_keep_source_and_evaluation_dates_unchanged(tmp_path, source_days):
    source, work = tmp_path / "source", tmp_path / "work"
    source.mkdir()
    work.mkdir()
    database = source / "samples.sqlite3"
    options = SQLiteConnectionOptions(timeout_seconds=1)
    with SQLiteSession(database, options) as connection, SQLiteTransaction(connection):
        connection.run("CREATE TABLE sample_contract(singleton INTEGER PRIMARY KEY,split_hash BLOB)")
        connection.run("INSERT INTO sample_contract VALUES(1,?)", (b"a" * 32,))
        connection.run("CREATE TABLE sample_split_dates (split_name TEXT, trade_date INTEGER)")
        for index in range(source_days):
            connection.run("INSERT INTO sample_split_dates VALUES (?, ?)", ("training", index))
        connection.run("INSERT INTO sample_split_dates VALUES ('validation', 800)")
        connection.run("INSERT INTO sample_split_dates VALUES ('early_stopping', 801)")
        connection.run("INSERT INTO sample_split_dates VALUES ('calibration', 802)")
        connection.run("INSERT INTO sample_split_dates VALUES ('holdout', 803)")
    original = database.read_bytes()
    AtomicWriteJson(
        source / "complete.json",
        {
            "sample_format": SampleFormatId(V5_D25_HEAD.feature_manifest.names, V5_SAMPLE_LAYOUT),
            "sha256": hashlib.sha256(original).hexdigest(),
        },
    )
    reference, candidate = _prepare(source, work, time.monotonic() + 10, 61, sqlite_policy=SQLitePolicyFixture())
    assert database.read_bytes() == original
    assert reference.read_bytes() == candidate.read_bytes()
    with SQLiteSession(candidate, options) as connection:
        assert tuple(
            connection.run(
                "SELECT COUNT(*), MIN(trade_date), MAX(trade_date) FROM sample_split_dates WHERE split_name='training'"
            ).fetchone()
        ) == (61, source_days - 61, source_days - 1)
        assert [
            tuple(row)
            for row in connection.run(
                "SELECT split_name, trade_date FROM sample_split_dates WHERE split_name!='training' ORDER BY trade_date"
            ).fetchall()
        ] == [("validation", 800), ("early_stopping", 801), ("calibration", 802), ("holdout", 803)]
    invalid = tmp_path / "invalid"
    invalid.mkdir()
    AtomicWriteJson(
        source / "complete.json",
        {
            "sample_format": SampleFormatId(V5_D25_HEAD.feature_manifest.names, V5_SAMPLE_LAYOUT),
            "sha256": "0" * 64,
        },
    )
    with pytest.raises(ValueError, match="digest"):
        _prepare(source, invalid, time.monotonic() + 10, 61, sqlite_policy=SQLitePolicyFixture())


def test_parameter_comparison_rejects_changed_sample_scope_before_copy(tmp_path):
    from dataclasses import replace

    from scripts.training.models.v5_lite import _quality
    parameters = TraFittingParametersFixture(minimum_industry_training_rows=5000)
    for candidate in ((250, parameters), (61, replace(parameters, minimum_industry_training_rows=10000))):
        with pytest.raises(ValueError, match="identical fit dates"):
            _quality(tmp_path / "absent", tmp_path, time.monotonic() + 10, (61, parameters), candidate, sqlite_policy=SQLitePolicyFixture(), sample_settings=TrainingSampleSettingsFixture())
    assert not tuple(tmp_path.iterdir())


@pytest.mark.parametrize("interrupted", (False, True))
def test_compute_only_or_interrupted_probe_cannot_claim_quality_passed(tmp_path, monkeypatch, capsys, interrupted):
    from scripts.training.models import v5_lite

    work = tmp_path / "probe"
    monkeypatch.setattr("sys.argv", ["v5_lite", "--work-root", str(work)])

    def compute(parameters):
        assert parameters.experts == 3
        if interrupted:
            raise KeyboardInterrupt
        return {"median_seconds_per_batch": {"fixture": 0.01}}

    monkeypatch.setattr(v5_lite, "ProbeLiteKernels", compute)
    assert v5_lite.Main() == 1
    report = json.loads(capsys.readouterr().out)
    assert report["status"] == "degraded"
    summary = report["summary"]
    assert summary["full_training"] is False and summary["production_authority"] is False
    if interrupted:
        assert summary["failure"] == "interrupted"
    else:
        assert summary["reason"] == "quality_not_requested"
    assert not tuple(work.glob("*.sqlite3"))


@pytest.mark.parametrize("flags", (
    (), ("--quality-only",), ("--largest-only",), ("--prepare-samples",),
))
def test_v5_lite_routes_explicit_sample_diagnostics_without_opening_files(tmp_path, flags):
    work, samples, candidate = tmp_path / "work", tmp_path / "samples", tmp_path / "candidate.json"
    options = ParseBusinessOptions(ParseToolArguments([
        *SelectionArguments("v5-lite"), "--training-probe-directory", str(work),
        "--v5-sample-root", str(samples), "--v5-candidate-config", str(candidate), *flags,
    ]))
    command, = BuildToolCommands(options)
    assert command.argv[command.argv.index("--sample-root") + 1] == str(samples)
    assert command.argv[command.argv.index("--candidate-config") + 1] == str(candidate)
    assert all(flag in command.argv for flag in flags)
    assert not work.exists() and not samples.exists()


@pytest.mark.parametrize("flags", (
    (), ("--quality-only",), ("--largest-only",), ("--prepare-samples",),
    ("--prepare-samples", "--prepare-only", "--quality-only"),
))
def test_v5_lite_worker_rejects_unpaired_requests_before_writing(tmp_path, monkeypatch, flags):
    from scripts.training.models import v5_lite

    work, samples = tmp_path / "work", tmp_path / "samples"
    monkeypatch.setattr("sys.argv", [
        "v5_lite", "--work-root", str(work), "--sample-root", str(samples), *flags,
    ])
    with pytest.raises(ValueError, match="candidate-config|mutually exclusive"):
        v5_lite.Main()
    assert not work.exists() and not samples.exists()


@pytest.mark.parametrize("name", ("complete.json", "samples.sqlite3"))
def test_quality_snapshot_rejects_source_links_before_copying(tmp_path, name):
    source, work = tmp_path / "source", tmp_path / "work"
    source.mkdir()
    work.mkdir()
    protected = tmp_path / "protected"
    protected.write_bytes(b"keep")
    (source / name).symlink_to(protected)
    with pytest.raises(ValueError, match="symbolic links"):
        _prepare(source, work, time.monotonic() + 10, 61, sqlite_policy=SQLitePolicyFixture())
    assert protected.read_bytes() == b"keep" and not tuple(work.iterdir())


def test_quality_entry_preserves_root_link_until_snapshot_validation(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    linked = tmp_path / "linked"
    linked.symlink_to(source, target_is_directory=True)
    options = ParseBusinessOptions(ParseToolArguments([
        *SelectionArguments("v5-lite"), "--training-probe-directory", str(tmp_path / "work"),
        "--v5-candidate-config", str(tmp_path / "candidate.json"), "--v5-sample-root", str(linked),
        "--prepare-samples", "--prepare-only",
    ]))
    (command,) = BuildToolCommands(options)
    assert command.argv[command.argv.index("--sample-root") + 1] == str(linked)
    with pytest.raises(ValueError, match="symbolic links"):
        _prepare(linked, tmp_path / "work", time.monotonic() + 10, 61, sqlite_policy=SQLitePolicyFixture())
    assert linked.is_symlink() and not tuple((tmp_path / "work").glob("*.sqlite3"))


@pytest.mark.parametrize("name", ("complete.json", "samples.sqlite3"))
@pytest.mark.parametrize("kind", ("directory", "fifo"))
def test_quality_snapshot_rejects_nonregular_inputs_before_reading(tmp_path, name, kind):
    if kind == "fifo" and not hasattr(os, "mkfifo"):
        pytest.skip("named pipes are not supported")
    source, work = tmp_path / "source", tmp_path / "work"
    source.mkdir()
    work.mkdir()
    for filename in ("complete.json", "samples.sqlite3"):
        path = source / filename
        if filename != name:
            path.write_bytes(b"keep")
        elif kind == "directory":
            path.mkdir()
        else:
            os.mkfifo(path)
    with pytest.raises(ValueError, match="requires regular files"):
        _prepare(source, work, time.monotonic() + 10, 61, sqlite_policy=SQLitePolicyFixture())
    assert all((source / filename).exists() for filename in ("complete.json", "samples.sqlite3"))
    assert not tuple(work.iterdir())
