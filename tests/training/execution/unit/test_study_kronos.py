"""Isolated synthetic TorchScript, no model fitting and no permanent research inputs."""

from __future__ import annotations

import hashlib
import json
from dataclasses import replace
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import Mock

import numpy as np
import pytest

from trader import bootstrap
from trader.entrypoints.cli import Main
from trader.recommendation.domain.publication.models import Strategy
from trader.training.application.research_commands import KronosRequest
from trader.training.domain.evaluation.history_qualification import HistoryCoverage, HistoryDayQualification
from trader.training.domain.evaluation.study_inputs import StudyDay
from trader.training.domain.evaluation.study_run import CalibrationReceipt
from trader.training.domain.evaluation.study_selection import StudyForecast
from trader.training.infra import memory_admission
from trader.training.infra.research import study_history, study_kronos
from trader.training.infra.research.study_algorithms import (
    FrozenKronosMini,
    StudyAlgorithmUnavailableError,
    StudyMatrix,
)
from trader.training.infra.research.study_scoring import FitStudyScores
from trader.training.infra.research.study_fit import StudyFitRunner
from trader.training.infra.research.study_kronos import LocalKronosMini

_CALENDAR = tuple(date(2022, 1, 1) + timedelta(days=i) for i in range(500))
_CLI = ["--config", str(Path(__file__).resolve().parents[4] / "config/runtime.json"), "research-models"]
_TRIAL = ["--fit", "--profiles", "v5", "--trials", "kronos_mini", "--evaluation-days", "1"]


def _request(tmp_path: Path, **changes: object) -> KronosRequest:
    encoder = tmp_path / "encoder.pt"
    if not encoder.exists():
        encoder.write_bytes(b"invalid fixture")
    digest = hashlib.sha256(encoder.read_bytes()).hexdigest()
    probe = tmp_path / "probe.json"
    probe.write_text(json.dumps({
        "encoder_sha256": digest, "cutoff": _CALENDAR[1].isoformat(), "device": "cpu",
        "threads": 1, "batch_rows": 256, "cpu_seconds": 0.1, "peak_rss_bytes": 10**6,
        "disk_bytes": encoder.stat().st_size, **changes,
    }), encoding="utf-8")
    return KronosRequest(encoder, digest, _CALENDAR[1], probe, hashlib.sha256(probe.read_bytes()).hexdigest())


def _options(request: KronosRequest) -> list[str]:
    return [
        "--kronos-encoder", str(request.encoder), "--kronos-sha256", request.encoder_sha256,
        "--kronos-cutoff", request.cutoff.isoformat(), "--kronos-probe", str(request.probe),
        "--kronos-probe-sha256", request.probe_sha256,
    ]


@pytest.mark.parametrize("changes", [
    {"encoder_sha256": "a" * 64}, {"cutoff": "2024-01-01"}, {"device": "cuda"}, {"threads": True},
    {"batch_rows": 1}, {"cpu_seconds": float("inf")}, {"cpu_seconds": False}, {"peak_rss_bytes": 0},
    {"disk_bytes": 129 * 1024**2}, {"resource_check_passed": True},
])
def test_probe_binds_pinned_inputs_and_requires_measured_cpu_memory_and_disk(tmp_path, changes):
    with pytest.raises(StudyAlgorithmUnavailableError, match="resources_unverified"):
        LocalKronosMini(_request(tmp_path, **changes))


def test_independent_pins_cutoff_and_file_limits_precede_deserialization(tmp_path, monkeypatch):
    torch = pytest.importorskip("torch")
    monkeypatch.setattr(torch.jit, "load", lambda *a, **kw: pytest.fail("unverified TorchScript"))
    request = _request(tmp_path)
    with pytest.raises(StudyAlgorithmUnavailableError, match="resources_unverified"):
        LocalKronosMini(replace(request, probe_sha256="0" * 64))
    local = LocalKronosMini(request)
    with pytest.raises(StudyAlgorithmUnavailableError, match="cutoff_unverified"):
        local.load(_CALENDAR, request.cutoff, Mock())
    for content in (b"x" * request.encoder.stat().st_size, b"x" * 4096):
        request.encoder.write_bytes(content)
        with pytest.raises(StudyAlgorithmUnavailableError, match="artifact_untrusted"):
            local.load(_CALENDAR, _CALENDAR[2], Mock())
    request.encoder.unlink()
    with pytest.raises(StudyAlgorithmUnavailableError, match="artifact_missing"):
        local.load(_CALENDAR, _CALENDAR[2], Mock())


def test_even_a_pinned_probe_rejects_duplicate_fields_and_oversize_content(tmp_path):
    request = _request(tmp_path)
    raw = request.probe.read_bytes()
    for content in (b'{"threads": 2, ' + raw[1:], raw + b" " * 4096):
        request.probe.write_bytes(content)
        with pytest.raises(StudyAlgorithmUnavailableError, match="resources_unverified"):
            LocalKronosMini(replace(request, probe_sha256=hashlib.sha256(content).hexdigest()))


def test_bad_torchscript_is_unavailable_even_when_both_pins_match(tmp_path):
    pytest.importorskip("torch")
    with pytest.raises(StudyAlgorithmUnavailableError, match="encoder_invalid"):
        LocalKronosMini(_request(tmp_path)).load(_CALENDAR, _CALENDAR[2], Mock())


def test_encoder_rejects_sparse_outputs_and_width_changes_across_calls_and_loads(tmp_path):
    torch = pytest.importorskip("torch")

    class Encoder(torch.nn.Module):
        def forward(self, history):
            if history.size(0) == 3:
                return history[:, -1, :1].to_sparse()
            return history[:, -1, :history.size(0)]

    torch.jit.script(Encoder()).save(str(tmp_path / "encoder.pt"))
    local = LocalKronosMini(_request(tmp_path))
    encoder = local.load(_CALENDAR, _CALENDAR[2], Mock()).encoder
    rows = np.ones((3, 60, 6), dtype=np.float32)
    with pytest.raises(StudyAlgorithmUnavailableError, match="kronos_features_invalid"):
        encoder(rows)
    assert encoder(rows[:1]).shape == (1, 1)
    for encode in (encoder, local.load(_CALENDAR, _CALENDAR[3], Mock()).encoder):
        with pytest.raises(StudyAlgorithmUnavailableError, match="kronos_width_changed"):
            encode(rows[:2])


@pytest.mark.parametrize("strategy", (Strategy.TOMORROW, Strategy.D25))
def test_encoder_never_sees_two_dates_in_a_training_or_prediction_batch(tmp_path, monkeypatch, strategy):
    pytest.importorskip("torch")
    from trader.training.infra.research import study_networks

    def matrix(day):
        dates = day + np.array([0, 0, 1, 1, 1, 1], dtype=np.int32)
        return StudyMatrix(
            np.repeat(dates[:, None], 360, axis=1).astype(np.float32),
            np.array([0, 0, 1, 1, 1, 1], dtype=np.int8),
            np.zeros(6, dtype=np.float32),
            dates,
            np.array([1, 2, 1, 2, 1, 2], dtype=np.int32),
            np.zeros(6, dtype=np.int8),
        )

    def encode(history):
        assert len(np.unique(history[:, 0, 0])) == 1
        return history[:, -1, :1]

    def inspect(algorithm, fitting, training, prediction, check, kronos):
        for rows in (training, prediction):
            features = rows.context(0, algorithm, kronos, check)
            np.testing.assert_array_equal(features[:, 0], rows.dates[rows.positions(0)])
        return np.zeros(len(prediction), dtype=np.float64)

    monkeypatch.setattr(study_networks, "_TCN", replace(study_networks._TCN, minimum_industry_training_rows=2))
    monkeypatch.setattr(study_networks, "_sequence_scores", inspect)
    evidence = LocalKronosMini(_request(tmp_path)).evidence
    scores = FitStudyScores(
        "v5",
        strategy,
        "kronos_mini",
        matrix(10),
        matrix(20),
        matrix(30),
        check=Mock(),
        kronos=FrozenKronosMini(encode, evidence.encoder_sha256, evidence, 1),
    )
    np.testing.assert_array_equal(scores, np.zeros(6))


def test_unrequested_or_incomplete_encoder_options_never_open_files(tmp_path, monkeypatch, capsys):
    options = _options(_request(tmp_path))
    monkeypatch.setattr(study_kronos, "LocalKronosMini", lambda *_: pytest.fail("unexpected probe"))
    for args in (
        [*_TRIAL[1:], *options], ["--fit", *options], ["--fit", "--profiles", "v2", *options],
        _TRIAL, [*_TRIAL, *options[:-2]], [*_TRIAL, *options, "--output", options[1]],
    ):
        assert Main([*_CLI, *args]) == 2
        assert json.loads(capsys.readouterr().out)["error_code"] == "invalid_study_evidence"


def test_cli_loads_frozen_cpu_encoder_only_in_admitted_v5_trials_and_registers_evidence(tmp_path, monkeypatch, capsys):
    torch = pytest.importorskip("torch")

    class Encoder(torch.nn.Module):
        def __init__(self):
            super().__init__()
            self.gain = torch.nn.Parameter(torch.ones(2))

        def forward(self, history):
            return torch.round(history[:, -1, :2]) * self.gain

    torch.jit.trace(Encoder(), torch.ones(1, 60, 6)).save(str(tmp_path / "encoder.pt"))
    history = Mock(calendar=_CALENDAR, universe_size=1, snapshot_hash="a" * 64, industry_receipt=None)
    history.days.side_effect = lambda dates, **kw: (
        StudyDay(day, (), HistoryDayQualification(day, HistoryCoverage(0, 0, 0))) for day in dates
    )
    monkeypatch.setattr(study_history, "StudyHistory", lambda *args, **kwargs: history)
    monkeypatch.setattr(memory_admission, "FittingMemoryCapacity", lambda _: 1024**3)
    monkeypatch.setattr(bootstrap, "OpenExternalHttp", lambda: pytest.fail("unexpected HTTP"))
    encoded = []

    def synthetic_fold(self, candidate, split, check, kronos):
        if candidate.algorithm == "kronos_mini":
            encoded.append(candidate.target.strategy.value)
            values = kronos.encoder(np.full((3, 60, 6), 1.6, dtype=np.float32))
            np.testing.assert_array_equal(values, np.full((3, 2), 2.0, dtype=np.float32))
        else:
            assert kronos is None
        receipt = CalibrationReceipt("production", 1, 1, False, 8, 400, 10, 0.5)
        return receipt, tuple(StudyForecast(day, 0, (), (), (), (), (), ()) for day in split.evaluation)

    monkeypatch.setattr(StudyFitRunner, "_fold", synthetic_fold)
    request = _request(tmp_path)
    assert Main([*_CLI, *_TRIAL, *_options(request)]) == 0
    raw = capsys.readouterr().out
    report = json.loads(raw)
    assert str(tmp_path) not in raw and encoded == ["tomorrow", "d25"]
    assert report["kronos_evidence"]["probe_sha256"] == request.probe_sha256
    assert report["kronos_evidence"]["encoder_sha256"] == request.encoder_sha256
    assert not report["production_authority"] and not report["performance_validated"]
    over = _request(tmp_path, peak_rss_bytes=1024**3)
    assert Main([*_CLI, *_TRIAL, *_options(over)]) == 1
    refused = json.loads(capsys.readouterr().out)
    assert refused["registration_hash"] != report["registration_hash"] and encoded == ["tomorrow", "d25"]
    assert [row["unavailable"] for row in refused["results"] if row["algorithm"] == "kronos_mini"] == [
        "study_memory_budget_insufficient", "study_memory_budget_insufficient",
    ]
    monkeypatch.setattr(study_kronos, "LocalKronosMini", lambda *_: pytest.fail("unexpected probe"))
    assert Main([*_CLI, *_TRIAL[1:]]) == 1
    audit = json.loads(capsys.readouterr().out)
    assert audit["kronos_evidence"] is None and all(row["unavailable"] == "fit_not_requested" for row in audit["results"])
