"""Bounded synthetic comparisons for V5 kernels and Tomorrow fitting."""

from __future__ import annotations

import copy
import hashlib
import statistics
import sys
import time
from pathlib import Path
from typing import Literal, Protocol, cast

import numpy as np
import torch
from torch import nn
from torch.nn import functional

from trader.training.infra.tcn.network import ConfigureTcnRuntime, PreserveTcnRuntime, TcnNetwork
from trader.training.infra.tcn.settings import TcnArchitecture, TcnFittingParameters
from scripts.training.samples.v5_samples import V5_SAMPLE_LAYOUT
from trader.training.infra.d25.v5.contracts import V5_D25_HEAD


class _ReferenceBlock(Protocol):
    first: nn.Module
    second: nn.Module
    shortcut: nn.Module
    dropout: nn.Module
    padding: int


class ReferenceTcnNetwork(TcnNetwork):
    """Original Conv1d execution, only for diagnostics and parity tests."""

    def forward(self, values: torch.Tensor) -> torch.Tensor:
        auxiliary = values[:, : self.auxiliary_width]
        hidden = values[:, self.auxiliary_width :].reshape(-1, 60, 6).transpose(1, 2)
        for module in self.blocks:
            block = cast(_ReferenceBlock, module)
            before = hidden
            hidden = block.dropout(functional.relu(block.first(functional.pad(hidden, (block.padding, 0)))))
            hidden = block.dropout(functional.relu(block.second(functional.pad(hidden, (block.padding, 0)))))
            hidden = functional.relu(hidden + block.shortcut(before))
        return cast(torch.Tensor, self.output(torch.cat((hidden[:, :, -1], auxiliary), dim=1)).flatten())


def _step(network: TcnNetwork, optimizer: torch.optim.Optimizer, values: torch.Tensor, labels: torch.Tensor) -> None:
    optimizer.zero_grad(set_to_none=True)
    functional.binary_cross_entropy_with_logits(network(values), labels).backward()
    optimizer.step()


def _profile(network: TcnNetwork, values: torch.Tensor, labels: torch.Tensor) -> list[dict[str, object]]:
    optimizer = torch.optim.AdamW(network.parameters(), lr=0.001, weight_decay=0.0001)
    with torch.profiler.profile(activities=[torch.profiler.ProfilerActivity.CPU]) as observed:
        _step(network, optimizer, values, labels)
    events = sorted(observed.key_averages(), key=lambda event: event.self_cpu_time_total, reverse=True)
    return [
        {"operator": event.key, "self_cpu_ms": round(event.self_cpu_time_total / 1000, 3), "calls": event.count}
        for event in events[:10]
    ]


def _peak_rss_mib() -> float | None:
    try:
        import resource
    except ImportError:
        return None
    value = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return value / (1024**2 if sys.platform == "darwin" else 1024)


def ProbeTomorrowFitting(checkout: Path) -> dict[str, object]:
    """Exercise both fits on overlapping read-only samples, including partial batches."""
    from trader.recommendation.domain.market.tomorrow_probability import TOMORROW_SEQUENCE_FEATURE_NAMES
    from trader.training.infra.tcn import binary_fitting
    from trader.training.infra.tomorrow import training
    from trader.training.infra.tomorrow.dates import PRODUCTION_CALIBRATION_DAYS, TomorrowWindows
    from trader.training.infra.tomorrow.settings import LoadTomorrowFitSettings
    from trader.training.infra.tomorrow.v5 import model

    source = checkout / "src/trader/training/infra"
    if (
        Path(training.__file__).resolve() != (source / "tomorrow/training.py").resolve()
        or Path(model.__file__).resolve() != (source / "tomorrow/v5/model.py").resolve()
        or Path(binary_fitting.__file__).resolve() != (source / "tcn/binary_fitting.py").resolve()
    ):
        raise ValueError("tomorrow_fit_worker_wrong_checkout")
    settings = LoadTomorrowFitSettings(checkout, "v5")
    parameters = settings.parameters
    if not isinstance(parameters, TcnFittingParameters) or parameters.epochs != 10 or not 1 <= settings.fit_dates <= 128:
        raise ValueError("tomorrow_fit_probe_settings_invalid")
    windows = TomorrowWindows(settings)
    stocks = 12
    days = windows.fitting + windows.reserve
    rows = days * stocks
    rng = np.random.default_rng(344)
    features = rng.normal(size=(rows, len(TOMORROW_SEQUENCE_FEATURE_NAMES))).astype(np.float32)
    labels = (np.arange(rows) % 3 == 0).astype(np.float64)
    labels[::stocks] = np.nan
    features.flags.writeable = labels.flags.writeable = False
    offsets = tuple(range(0, rows + 1, stocks))
    samples = training._Samples(
        features, labels, np.arange(rows, dtype=np.int64) % stocks, np.zeros(rows, dtype=np.int64),
        offsets, tuple(range(days + 1)), (0,) * (days + 1),
    )
    inputs = hashlib.sha256(features.tobytes() + labels.tobytes()).hexdigest()

    def measure(stage: Literal["model_fit", "final_model_refit"], span: training._FitPartitions) -> dict[str, object]:
        wall, cpu = time.perf_counter(), time.process_time()
        head = training._fit_head(
            samples, span.fitting, span.early, settings, lambda: None,
            parameters.compute_threads, training._Progress(None), stage,
        )
        seconds, cpu_seconds = time.perf_counter() - wall, time.process_time() - cpu
        if head.tcn is None:
            raise RuntimeError("tomorrow_fit_probe_missing_network")
        digest = hashlib.sha256()
        for values in (head.tcn.means, head.tcn.scales):
            digest.update(np.asarray(values, dtype="<f8").tobytes())
        for tensor in head.tcn.tensors:
            digest.update(tensor.name.encode())
            digest.update(np.asarray(tensor.shape, dtype="<i8").tobytes())
            digest.update(np.asarray(tensor.values, dtype="<f8").tobytes())
        scores = head.scores(features)
        if scores.shape != (rows,) or not np.isfinite(scores).all():
            raise RuntimeError("tomorrow_fit_probe_invalid_scores")
        if hashlib.sha256(features.tobytes() + labels.tobytes()).hexdigest() != inputs:
            raise RuntimeError("tomorrow_fit_probe_mutated_input")
        return {
            "seconds": seconds, "cpu_seconds": cpu_seconds, "model_sha256": digest.hexdigest(),
            "scores_sha256": hashlib.sha256(scores.tobytes()).hexdigest(),
        }

    with PreserveTcnRuntime(), torch.random.fork_rng(devices=[]):
        diagnostic = measure("model_fit", training._partitions(
            samples, windows, days - windows.assessment - windows.embargo, windows.calibration,
        ))
        production = measure("final_model_refit", training._partitions(samples, windows, days, PRODUCTION_CALIBRATION_DAYS))
    return {
        "status": "passed",
        "summary": {
            "fixture": True, "history_reads": 0, "production_authority": False,
            "implementation_and_settings": settings.identity, "fitting_hash": settings.fitting_identity,
            "inputs_sha256": inputs, "observed_rows_per_fit": settings.fit_dates * (stocks - 1),
            "epochs": parameters.epochs, "batch_size": parameters.batch_size, "threads": parameters.compute_threads,
            "model_fit": diagnostic, "final_model_refit": production, "peak_rss_mib": _peak_rss_mib(),
        },
    }


def ProbeV5Kernels() -> dict[str, object]:
    """Measure paired whole-network updates without loading any history or model files."""
    ConfigureTcnRuntime(training=True)
    torch.manual_seed(0)
    values = torch.randn(256, len(V5_D25_HEAD.feature_manifest.names), dtype=torch.float64)
    labels = torch.randint(2, (256,), dtype=torch.float64)
    candidate = TcnNetwork(V5_SAMPLE_LAYOUT.auxiliary, 0.1, TcnArchitecture(16, "float64"))
    reference = ReferenceTcnNetwork(V5_SAMPLE_LAYOUT.auxiliary, 0.1, TcnArchitecture(16, "float64"))
    reference.load_state_dict(candidate.state_dict())
    left = copy.deepcopy(reference)
    right = copy.deepcopy(candidate)
    left_optimizer = torch.optim.AdamW(left.parameters(), lr=0.001, weight_decay=0.0001)
    right_optimizer = torch.optim.AdamW(right.parameters(), lr=0.001, weight_decay=0.0001)
    for step in range(3):
        torch.manual_seed(step)
        _step(left, left_optimizer, values, labels)
        torch.manual_seed(step)
        _step(right, right_optimizer, values, labels)
    weight_error = max(
        float((a - b).abs().max().detach()) for a, b in zip(left.parameters(), right.parameters(), strict=True)
    )
    for a, b in zip(left.parameters(), right.parameters(), strict=True):
        torch.testing.assert_close(a, b, rtol=1e-9, atol=1e-11)
    left.eval()
    right.eval()
    with torch.no_grad():
        left_prediction, right_prediction = left(values), right(values)
        torch.testing.assert_close(left_prediction, right_prediction, rtol=1e-9, atol=1e-11)
        prediction_error = float((left_prediction - right_prediction).abs().max())
    profiles = {
        "reference": _profile(copy.deepcopy(reference), values, labels),
        "candidate": _profile(copy.deepcopy(candidate), values, labels),
    }
    comparisons = []
    speedups = []
    for threads in (1, 2):
        torch.set_num_threads(threads)
        times: dict[str, list[float]] = {"reference": [], "candidate": []}
        for round_number in range(5):
            order = ("reference", "candidate") if round_number % 2 == 0 else ("candidate", "reference")
            for name in order:
                model = copy.deepcopy(reference if name == "reference" else candidate)
                optimizer = torch.optim.AdamW(model.parameters(), lr=0.001, weight_decay=0.0001)
                torch.manual_seed(100)
                _step(model, optimizer, values, labels)
                started = time.perf_counter()
                for _ in range(3):
                    _step(model, optimizer, values, labels)
                times[name].append((time.perf_counter() - started) / 3)
        speedup = statistics.median(a / b for a, b in zip(times["reference"], times["candidate"], strict=True))
        speedups.append(speedup)
        comparisons.append(
            {
                "threads": threads,
                "reference_seconds_per_batch": times["reference"],
                "candidate_seconds_per_batch": times["candidate"],
                "median_paired_speedup": speedup,
            }
        )
    return {
        "status": "passed" if all(speedup >= 1 for speedup in speedups) else "degraded",
        "summary": {
            "torch_version": torch.__version__,
            "dtype": "float64",
            "batch_size": 256,
            "sequence_steps": 60,
            "auxiliary_features": V5_SAMPLE_LAYOUT.auxiliary,
            "measured_rounds": 5,
            "numerical_parity_passed": True,
            "performance_gate": "median_paired_speedup_at_least_one_for_each_thread_count",
            "batches_per_round": 3,
            "maximum_parameter_error_after_three_updates": weight_error,
            "maximum_prediction_error_after_three_updates": prediction_error,
            "operators_two_threads": profiles,
            "comparisons": comparisons,
            "peak_rss_mib": _peak_rss_mib(),
            "history_reads": 0,
            "production_authority": False,
        },
    }


__all__ = ["ProbeTomorrowFitting", "ProbeV5Kernels", "ReferenceTcnNetwork"]
