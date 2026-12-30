"""Bounded synthetic checks of TRA-LR fitting, tensor reload and deterministic inference."""

from __future__ import annotations

import hashlib
import sys
import time
from pathlib import Path
from typing import Literal

import numpy as np
import torch

from scripts.training.samples.v5_samples import V5_SAMPLE_LAYOUT
from trader.training.domain.training_dates import MAX_PRODUCTION_FIT_DATES
from trader.training.infra.d25.v5.contracts import V5_D25_HEAD
from trader.training.infra.tra.network import ConfigureTraRuntime, PreserveTraRuntime, TraNetwork
from trader.training.infra.tra.settings import TraFittingParameters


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
    from trader.training.infra.tomorrow import training
    from trader.training.infra.tomorrow.dates import PRODUCTION_CALIBRATION_DAYS, TomorrowWindows
    from trader.training.infra.tomorrow.settings import LoadTomorrowFitSettings
    from trader.training.infra.tomorrow.v5 import model
    from trader.training.infra.tra import multiclass_fitting

    source = checkout / "src/trader/training/infra"
    if (
        Path(training.__file__).resolve() != (source / "tomorrow/training.py").resolve()
        or Path(model.__file__).resolve() != (source / "tomorrow/v5/model.py").resolve()
        or Path(multiclass_fitting.__file__).resolve() != (source / "tra/multiclass_fitting.py").resolve()
    ):
        raise ValueError("tomorrow_fit_worker_wrong_checkout")
    settings = LoadTomorrowFitSettings(checkout, "v5")
    parameters = settings.parameters
    if not isinstance(parameters, TraFittingParameters) or not 1 <= settings.fit_dates <= MAX_PRODUCTION_FIT_DATES:
        raise ValueError("tomorrow_fit_probe_settings_invalid")
    windows = TomorrowWindows(settings)
    stocks = 12
    days = windows.fitting + windows.reserve
    rows = days * stocks
    rng = np.random.default_rng(344)
    features = rng.normal(size=(rows, len(TOMORROW_SEQUENCE_FEATURE_NAMES))).astype(np.float32)
    labels = (np.arange(rows) % 3).astype(np.float64)
    labels[::stocks] = np.nan
    features.flags.writeable = labels.flags.writeable = False
    offsets = tuple(range(0, rows + 1, stocks))
    samples = training._Samples(
        features, labels, np.arange(rows, dtype=np.int64) % stocks, np.zeros(rows, dtype=np.int64),
        offsets, tuple(range(days + 1)), (0,) * (days + 1), None,
    )
    inputs = hashlib.sha256(features.tobytes() + labels.tobytes()).hexdigest()

    def measure(stage: Literal["model_fit", "final_model_refit"], span: training._FitPartitions) -> dict[str, object]:
        wall, cpu = time.perf_counter(), time.process_time()
        head = training._fit_head(
            samples, span.fitting, span.early, settings, lambda: None,
            parameters.compute_threads, training._Progress(None), stage,
        )
        seconds, cpu_seconds = time.perf_counter() - wall, time.process_time() - cpu
        if head.tra is None:
            raise RuntimeError("tomorrow_fit_probe_missing_network")
        digest = hashlib.sha256()
        for values in (head.tra.means, head.tra.scales):
            digest.update(np.asarray(values, dtype="<f8").tobytes())
        for tensor in head.tra.tensors:
            digest.update(tensor.name.encode())
            digest.update(np.asarray(tensor.shape, dtype="<i8").tobytes())
            digest.update(np.asarray(tensor.values, dtype="<f8").tobytes())
        scores = head.scores(features)
        if scores.shape != (rows, 3) or not np.isfinite(scores).all():
            raise RuntimeError("tomorrow_fit_probe_invalid_scores")
        if hashlib.sha256(features.tobytes() + labels.tobytes()).hexdigest() != inputs:
            raise RuntimeError("tomorrow_fit_probe_mutated_input")
        return {
            "seconds": seconds, "cpu_seconds": cpu_seconds, "model_sha256": digest.hexdigest(),
            "scores_sha256": hashlib.sha256(scores.tobytes()).hexdigest(),
        }

    with PreserveTraRuntime(), torch.random.fork_rng(devices=[]):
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


def ProbeV5Kernels(parameters: TraFittingParameters) -> dict[str, object]:
    """Exercise the configured training loss and verify label-free predictions after reloading."""
    with PreserveTraRuntime(), torch.random.fork_rng(devices=[]):
        ConfigureTraRuntime(training=True, compute_threads=parameters.compute_threads)
        torch.manual_seed(parameters.seed)
        model = TraNetwork(V5_SAMPLE_LAYOUT.auxiliary, parameters.dropout, parameters.architecture)
        values = torch.randn(
            parameters.batch_size, len(V5_D25_HEAD.feature_manifest.names), dtype=model.compute_dtype,
        )
        labels = torch.randint(3, (parameters.batch_size,))
        optimizer = torch.optim.AdamW(
            model.parameters(), lr=parameters.learning_rate, weight_decay=parameters.weight_decay,
        )
        timings = []
        for _ in range(3):
            started = time.perf_counter()
            optimizer.zero_grad(set_to_none=True)
            loss = model.training_loss(values, labels, parameters)
            if not torch.isfinite(loss):
                raise ValueError("tra_probe_nonfinite_loss")
            loss.backward()
            optimizer.step()
            timings.append(time.perf_counter() - started)
        restored = TraNetwork(V5_SAMPLE_LAYOUT.auxiliary, parameters.dropout, parameters.architecture)
        restored.load_tensors(model.tensors())
        model.eval()
        restored.eval()
        with torch.inference_mode():
            prediction = model(values)
            if prediction.shape != (parameters.batch_size, 3) or not torch.isfinite(prediction).all():
                raise ValueError("tra_probe_invalid_prediction")
            torch.testing.assert_close(prediction, restored(values), rtol=0, atol=0)
            torch.testing.assert_close(prediction, model(values), rtol=0, atol=0)
    return {
        "status": "passed",
        "summary": {
            "torch_version": torch.__version__,
            "dtype": parameters.compute_dtype,
            "batch_size": parameters.batch_size,
            "hidden_channels": parameters.hidden_channels,
            "experts": parameters.experts,
            "threads": parameters.compute_threads,
            "seconds_per_batch": timings,
            "deterministic_inference": True,
            "reload_predictions_exact": True,
            "peak_rss_mib": _peak_rss_mib(),
            "history_reads": 0,
            "production_authority": False,
        },
    }


__all__ = ["ProbeTomorrowFitting", "ProbeV5Kernels"]
