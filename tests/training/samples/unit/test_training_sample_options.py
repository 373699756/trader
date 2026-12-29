"""Check sample comparison inputs and runtime selection across worker boundaries."""

from __future__ import annotations

import hashlib
import json
import sys
from dataclasses import replace
from pathlib import Path

import pytest

from scripts.infra.database.database_workspace import DatabaseProbeLocation
from scripts.training import cli as training_cli
from scripts.training import commands as training_commands
from scripts.training.samples import training_read_comparison, training_samples
from tests.helpers.shared.configuration import SQLitePolicyFixture
from tests.helpers.shared.tool_cli import BuildToolCommands, CommandValue, ParseBusinessOptions, ParseToolArguments
from trader.infra.settings import LoadRuntimeSettings


def test_training_read_worker_loads_explicit_runtime_and_separates_budget_digest(tmp_path, monkeypatch, capsys):
    runtime = tmp_path / "selected/runtime.json"
    runtime.parent.mkdir()
    runtime.write_text('{"fixture":"selected runtime"}', encoding="utf-8")
    performance = runtime.with_name("performance.json")
    performance.write_text('{"fixture":"selected budget"}', encoding="utf-8")
    settings = object()
    policy = SQLitePolicyFixture()
    industry = object()
    selected = []
    monkeypatch.setattr("trader.infra.settings.LoadRuntimeSettings", lambda path: selected.append(path) or settings)
    monkeypatch.setattr("trader.bootstrap.BuildSQLitePolicy", lambda received: policy if received is settings else None)
    monkeypatch.setattr("trader.bootstrap.ReadIndustrySnapshot", lambda _root, _at, received: industry if received is policy else None)

    def preparation(history, output, mode, *, industry_snapshot, sqlite_policy):
        assert sqlite_policy is policy and industry_snapshot is industry and mode == "sqlite"
        return {"cases": {}, "peak_rss_bytes": 0}

    monkeypatch.setattr(training_read_comparison, "MeasurePreparation", preparation)
    monkeypatch.setattr(sys, "argv", [
        "training-read", "--history", str(tmp_path / "history"), "--output", str(tmp_path / "output"),
        "--mode", "sqlite", "--runtime-config", str(runtime),
    ])
    assert training_read_comparison.Main() == 0
    report = json.loads(capsys.readouterr().out)
    assert selected == [runtime]
    assert report["runtime_config_hash"] == hashlib.sha256(runtime.read_bytes()).hexdigest()
    assert report["performance_budget_hash"] == hashlib.sha256(performance.read_bytes()).hexdigest()
    assert report["runtime_config_hash"] != report["performance_budget_hash"]
    assert not (tmp_path / "output").exists()


def test_training_sample_probe_passes_runtime_to_every_nested_worker(tmp_path, monkeypatch):
    runtime = tmp_path / "selected/runtime.json"
    runtime.parent.mkdir()
    runtime.write_text('{"fixture":"runtime"}', encoding="utf-8")
    performance = runtime.with_name("performance.json")
    performance.write_text('{"fixture":"budget"}', encoding="utf-8")
    runtime_hash = hashlib.sha256(runtime.read_bytes()).hexdigest()
    performance_hash = hashlib.sha256(performance.read_bytes()).hexdigest()
    settings = LoadRuntimeSettings(Path(__file__).resolve().parents[4] / "config/runtime.json")
    budget = settings.performance_budgets
    settings = replace(settings, performance_budgets=replace(
        budget,
        rounds=replace(budget.rounds, measurement=1),
        database=replace(budget.database, hdd=replace(budget.database.hdd, evidence_status="validated")),
    ))
    work = tmp_path / "work"
    work.mkdir()
    baseline = tmp_path / "baseline"
    (baseline / "src/trader").mkdir(parents=True)
    monkeypatch.setattr(training_samples, "LoadRuntimeSettings", lambda selected: settings)
    monkeypatch.setattr(training_samples, "PrepareDatabaseProbeDirectory", lambda *_: DatabaseProbeLocation(
        work, "hdd", "fixture", "fixture", False,
    ))
    monkeypatch.setattr(training_samples, "PrepareTrainingHistory", lambda *_args, **_kwargs: tmp_path / "history")
    commands = []

    def run(argv, cwd, directory):
        commands.append(argv)
        assert argv[argv.index("--runtime-config") + 1] == str(runtime)
        result = {
            "cases": {
                name: {"seconds": 1.0, "numeric_hash": "fixture-identity", "rows": 4}
                for name in ("initial", "repeat", "incremental")
            },
            "peak_rss_bytes": 128,
        }
        if "scripts.training.samples.training_read_comparison" in argv:
            result.update(runtime_config_hash=runtime_hash, performance_budget_hash=performance_hash)
        return result

    monkeypatch.setattr(training_samples, "_run", run)
    report = training_samples.ProbeTrainingSamples(
        work, baseline, runtime, size=4, sessions=64, sqlite_policy=SQLitePolicyFixture(),
    )
    assert len(commands) == 4
    assert report["summary"]["runtime_config_hash"] == runtime_hash
    assert report["summary"]["performance_budget_hash"] == performance_hash
    assert "config_hash" not in report["summary"]
    assert not (tmp_path / "history").exists()


def test_training_sample_workload_controls_preserve_defaults_and_are_forwarded(tmp_path):
    base = [
        "--training-probe-directory", str(tmp_path / "probe"),
        "--baseline-checkout", str(tmp_path / "baseline"),
    ]
    default_options = training_cli.ParseOptions(training_cli.BuildParser("training-samples").parse_args(base))
    default, = training_commands.BuildCommands(default_options)
    assert CommandValue(default, "--size") == "64" and CommandValue(default, "--sessions") == "750"
    options = training_cli.ParseOptions(training_cli.BuildParser("training-samples").parse_args([
        *base, "--size", "4", "--sessions", "64",
    ]))
    selected, = training_commands.BuildCommands(options)
    assert CommandValue(selected, "--size") == "4" and CommandValue(selected, "--sessions") == "64"
    assert not (tmp_path / "probe").exists()


@pytest.mark.parametrize("arguments", (("--size", "3"), ("--size", "129"), ("--sessions", "63"), ("--sessions", "751")))
def test_training_sample_workload_rejects_out_of_range_controls(tmp_path, arguments):
    with pytest.raises(ValueError, match="sample comparison"):
        training_cli.ParseOptions(training_cli.BuildParser("training-samples").parse_args([
            "--training-probe-directory", str(tmp_path / "probe"),
            "--baseline-checkout", str(tmp_path / "baseline"), *arguments,
        ]))


def test_public_training_sample_probe_is_explicit_and_runs_only_its_worker(tmp_path):
    args = ParseToolArguments([
        "training", "samples", "comparison", "--training-probe-directory", str(tmp_path / "probe"),
        "--baseline-checkout", str(tmp_path / "baseline"),
    ])
    options = ParseBusinessOptions(args)
    commands = BuildToolCommands(options)
    assert len(commands) == 1 and commands[0].name == "training_samples"
    assert Path(commands[0].argv[1]).resolve() == Path(__file__).resolve().parents[4] / "scripts/tools.py"
    assert commands[0].argv[2] == "--internal-worker"
