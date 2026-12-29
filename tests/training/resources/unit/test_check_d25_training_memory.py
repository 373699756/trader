import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from scripts.training.resources import memory as check_d25_training_memory
from tests.helpers.training.current_industry import CurrentIndustrySnapshotFixture
from trader.infra.settings import LoadRuntimeSettings
from trader.training.infra.history.repack_training_evidence import ReadD25TrainingMemoryEvidence
from trader.training.infra.resource_settings import LoadTrainingResourceSettings


@pytest.mark.parametrize("change", ("timestamp", "model_values", "readback", "report"))
def test_d25_training_memory_gate_requires_matching_rebuilds_and_reports_peak_rss(
    tmp_path: Path, monkeypatch, capsys, change: str
) -> None:
    observed: list[tuple[Path, Path]] = []
    generations = []
    project = Path(__file__).resolve().parents[4]
    runtime = LoadRuntimeSettings(project / "config/runtime.json")
    expected = LoadTrainingResourceSettings(project, runtime.disk_medium or "unknown").samples

    def train(request, *, sqlite_policy):
        assert request.sample_settings == expected
        assert request.sample_root == tmp_path / "samples"
        assert request.expected_history_snapshot_hash == "a" * 64
        assert request.d25_target.strategy.value == "d25"
        observed.append((request.history_root, request.train_root))
        head = SimpleNamespace(
            strategy=request.d25_target.strategy,
            status="engineering_ready",
            model_hash=("b" if len(observed) == 1 else "d") * 64,
            report_hash=("f" if change == "report" and len(observed) == 2 else "c") * 64,
            failure_reasons=(),
        )
        generations.append((request.d25_target, head))
        return SimpleNamespace(
            status=head.status,
            training_input_hash="a" * 64,
            heads=(head,),
            sample_database_peak_bytes=1234,
        )

    def load(_runtime, root, profiles, *, d25_only):
        assert root == output and profiles == ("v3",) and d25_only
        target, head = generations[-1]
        second = len(generations) == 2
        identity = {
            "profile": "v3", "strategy": "d25", "target": target.identity, "input_hash": "a" * 64,
            "model_hash": "a" * 64 if second and change == "readback" else head.model_hash,
            "probability_model_hash": head.model_hash, "report_hash": head.report_hash,
        }
        return [identity], {("v3", "d25"): (1.0, 0.2 if second and change == "model_values" else 0.1)}

    monkeypatch.setattr("scripts.training.models.model_fingerprints.LoadModelEvidence", load)
    monkeypatch.setattr("trader.training.infra.engine.RunRepackProfileTraining", train)
    monkeypatch.setattr(check_d25_training_memory, "_peak_rss_bytes", lambda: 100)
    monkeypatch.setattr(check_d25_training_memory.os, "nice", lambda _increment: None)
    monkeypatch.setattr("trader.bootstrap.ReadIndustrySnapshot", lambda *_args: CurrentIndustrySnapshotFixture(("600001",)))
    history = tmp_path / "history"
    output = tmp_path / "train"
    evidence = tmp_path / "historyless/training-memory-result.json"

    assert check_d25_training_memory.Main(
        [
            "--history-root",
            str(history),
            "--sample-root",
            str(tmp_path / "samples"),
            "--train-root",
            str(output),
            "--expected-history-snapshot-hash",
            "a" * 64,
            "--max-rss-mib",
            "1",
            "--output",
            str(evidence),
        ]
    ) == (0 if change == "timestamp" else 1)
    assert observed == [
        (history.resolve(), output.resolve()),
        (history.resolve(), output.resolve()),
    ]
    reported = json.loads(capsys.readouterr().out)
    assert reported == json.loads(evidence.read_text(encoding="utf-8"))
    assert reported["peak_rss_bytes"] == 100
    assert reported["strategy"] == "d25"
    assert reported["target"] == generations[-1][0].identity
    assert reported["model_hash"] == "d" * 64
    assert reported["repeat_training_status"] == "engineering_ready"
    assert reported["sample_database_peak_bytes"] == 1234
    assert reported["stage_durations_ms"] == {}
    assert len(reported["content_hash"]) == 64
    if change == "timestamp":
        verified = ReadD25TrainingMemoryEvidence(evidence, generations[-1][0])
        assert verified.model_hash == "d" * 64 and verified.report_hash == "c" * 64


def test_d25_training_memory_gate_applies_the_shared_two_thread_policy(monkeypatch) -> None:
    for name in ("OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS", "NUMEXPR_NUM_THREADS"):
        monkeypatch.delenv(name, raising=False)

    check_d25_training_memory._configure_resources()

    assert check_d25_training_memory._DEFAULT_MAX_RSS_MIB == 2_048
    assert {
        name: check_d25_training_memory.os.environ[name]
        for name in ("OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS", "NUMEXPR_NUM_THREADS")
    } == {
        "OMP_NUM_THREADS": "2",
        "OPENBLAS_NUM_THREADS": "2",
        "MKL_NUM_THREADS": "2",
        "NUMEXPR_NUM_THREADS": "2",
    }


@pytest.mark.parametrize("option,relative", (
    ("--output", "history/result.json"),
    ("--output", "metadata/result.json"),
    ("--output", ".history.lock"),
    ("--output", "train/result.json"),
    ("--output", "samples/result.json"),
    ("--output", "history-link/result.json"),
    ("--output", "dangling-link"),
    ("--output", "existing.json"),
    ("--output", "existing.json/result.json"),
    ("--train-root", "history"),
    ("--train-root", "samples/nested"),
    ("--sample-root", "train/nested"),
    ("--sample-root", "metadata"),
))
def test_d25_memory_rejects_overlaps_and_occupied_outputs_before_training(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, option: str, relative: str,
) -> None:
    monkeypatch.setattr(check_d25_training_memory, "_configure_resources", lambda: pytest.fail("unexpected training"))
    history = tmp_path / "history"
    history.mkdir()
    (tmp_path / "history-link").symlink_to(history, target_is_directory=True)
    (tmp_path / "dangling-link").symlink_to(tmp_path / "missing.json")
    sentinel = tmp_path / "existing.json"
    sentinel.write_bytes(b"prior evidence")
    arguments = {
        "--history-root": history, "--train-root": tmp_path / "train",
        "--sample-root": tmp_path / "samples", "--output": tmp_path / "result.json",
    }
    arguments[option] = tmp_path / relative
    with pytest.raises(SystemExit) as error:
        check_d25_training_memory.Main([
            *(f"{name}={path}" for name, path in arguments.items()),
            "--expected-history-snapshot-hash", "a" * 64,
        ])
    assert error.value.code == 2
    assert sentinel.read_bytes() == b"prior evidence"
    assert not list(history.iterdir())
    assert not (tmp_path / "missing.json").exists()


def test_d25_memory_publication_preserves_a_result_created_during_training(tmp_path: Path) -> None:
    result = tmp_path / "result.json"
    result.write_bytes(b"concurrent writer")
    with pytest.raises(FileExistsError):
        check_d25_training_memory._write_result(result, "new evidence")
    assert result.read_bytes() == b"concurrent writer"
    assert list(tmp_path.iterdir()) == [result]
