"""Optional CPU-only RankGLU and causal sequence candidates. No model or vector persistence."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from itertools import chain
from typing import Protocol, cast

import numpy as np
import torch
from numpy.typing import NDArray
from torch import nn
from torch.nn import functional as functional

from trader.training.domain.evaluation.study_schedule import KRONOS_FEATURE_LIMIT, TCN_BATCH_ROWS
from trader.training.infra.research.study_algorithms import (
    SEQUENCE_WIDTH,
    Check,
    DailyGroups,
    Features,
    FrozenKronosMini,
    HeadPairs,
    IndustryFitCollector,
    Scores,
    StudyAlgorithmUnavailableError,
    StudyIndustryGroups,
    StudyMatrix,
    StudySequenceWindows,
    TomorrowAuxiliaryTargets,
)
from trader.training.infra.tcn.multiclass_fitting import FitMulticlassTcn, FittedMulticlassTcn
from trader.training.infra.tcn.network import ConfigureTcnRuntime, PreserveTcnRuntime, TcnNetwork
from trader.training.infra.tcn.settings import TcnFittingParameters
from trader.training.infra.tcn.transforms import FitTcnBatchTransforms

_TCN = TcnFittingParameters(1250, 0.001, 0.0001, 0.1, TCN_BATCH_ROWS, 18, 0, 8, "float32", 1)


@dataclass(frozen=True, slots=True)
class _SequenceRows:
    """Keep the sampled order as positions. Only gather dense features for the current batch."""

    features: Features
    regimes: NDArray[np.int8]
    dates: NDArray[np.int32]
    indices: NDArray[np.intp] | None
    sequences: StudySequenceWindows | None = None

    def __len__(self) -> int:
        return len(self.features) if self.indices is None else len(self.indices)

    @property
    def shape(self) -> tuple[int, int]:
        return len(self), self.features.shape[1] + (SEQUENCE_WIDTH if self.sequences is not None else 0)

    def __getitem__(self, rows: slice | NDArray[np.intp]) -> Features:
        if self.sequences is None:
            return self.features[rows]
        return self.sequences.batch(self.features, rows)

    def positions(self, start: int) -> slice | NDArray[np.intp]:
        batch = slice(start, min(start + _TCN.batch_size, len(self)))
        return batch if self.indices is None else self.indices[batch]

    def context(
        self,
        start: int,
        algorithm: str,
        kronos: FrozenKronosMini | None,
        check: Check,
    ) -> Features:
        positions = self.positions(start)
        features, regimes = self[positions], self.regimes[positions]
        if algorithm != "kronos_mini":
            return _context(algorithm, features, regimes, kronos, check)
        # Only the external encoder is split by signal day. Keep the original optimizer batch and row order.
        dates = self.dates[positions]
        if dates[0] == dates[-1]:
            return _context(algorithm, features, regimes, kronos, check)
        parts = []
        offset = 0
        for count in DailyGroups(dates):
            day = slice(offset, offset + count)
            parts.append(_context(algorithm, features[day], regimes[day], kronos, check))
            offset += count
        return np.vstack(parts)


@dataclass(frozen=True, slots=True)
class _ClassRows:
    features: Features | _SequenceRows
    labels: NDArray[np.int8]


class _ClassFit(Protocol):
    def __call__(
        self, training: _ClassRows, parameters: TcnFittingParameters, threads: int, check: Check,
    ) -> FittedMulticlassTcn: ...


class RankGLU(nn.Module):
    """A linear rank score plus a small gated residual on the same cross-section."""

    def __init__(self, width: int) -> None:
        super().__init__()
        self.linear = nn.Linear(width, 1)
        self.residual = nn.Sequential(nn.Linear(width, 32), nn.GLU(dim=1), nn.Linear(16, 1, bias=False))

    def forward(self, features: torch.Tensor) -> torch.Tensor:
        return cast(torch.Tensor, (self.linear(features) + self.residual(features)).flatten())


class MultiScaleTcn(nn.Module):
    """Reuse the native causal blocks for 5, 20 and 60 step views, with optional channel attention."""

    def __init__(self, auxiliary: int, attention: bool, heads: int) -> None:
        super().__init__()
        self.auxiliary = auxiliary
        self.blocks = TcnNetwork(0, _TCN.dropout, _TCN.architecture).blocks
        width = _TCN.hidden_channels * 3 + auxiliary
        self.attention = (
            nn.Sequential(nn.Linear(width, 8), nn.ReLU(), nn.Linear(8, width), nn.Sigmoid()) if attention else None
        )
        self.output = nn.Linear(width, heads)

    def forward(self, values: torch.Tensor) -> torch.Tensor:
        history = values[:, self.auxiliary:].reshape(-1, 60, 6).transpose(1, 2)
        outputs = [values[:, :self.auxiliary]]
        for steps in (5, 20, 60):
            hidden = history[:, :, -steps:]
            for block in self.blocks:
                hidden = block(hidden)
            outputs.append(hidden[:, :, -1])
        fused = torch.cat(outputs, dim=1)
        if self.attention is not None:
            fused = fused * self.attention(fused)
        return cast(torch.Tensor, self.output(fused))


def NetworkScores(
    algorithm: str,
    fitting: StudyMatrix,
    prediction: Features,
    regimes: NDArray[np.int8],
    dates: NDArray[np.int32],
    check: Check,
    kronos: FrozenKronosMini | None,
    industries: NDArray[np.int32] | None,
    collect_industry: IndustryFitCollector | None,
    sequences: StudySequenceWindows | None,
) -> Scores:
    with PreserveTcnRuntime(), torch.random.fork_rng(devices=[]), torch.device("cpu"):
        ConfigureTcnRuntime(training=True, compute_threads=1)
        torch.random.default_generator.manual_seed(_TCN.seed)
        if algorithm == "rankglu":
            return _rank_glu(fitting, prediction, check)
        if industries is None:
            return _sequence_scores(
                algorithm, fitting, _SequenceRows(fitting.features, fitting.regimes, fitting.dates, None, fitting.sequences),
                _SequenceRows(prediction, regimes, dates, None, sequences), check, kronos,
            )
        output = np.full(len(prediction), np.nan, dtype=np.float64)
        for key, selected in StudyIndustryGroups(
            fitting, _TCN.minimum_industry_training_rows, check, collect_industry,
        ):
            focus = np.flatnonzero(industries == key)
            torch.random.default_generator.manual_seed(_TCN.seed)
            part = _sequence_scores(
                algorithm, fitting,
                _SequenceRows(fitting.features, fitting.regimes, fitting.dates, selected, fitting.sequences),
                _SequenceRows(prediction, regimes, dates, focus, sequences), check, kronos,
            )
            if not np.isfinite(part).all():
                raise StudyAlgorithmUnavailableError("study_scores_invalid")
            output[focus] = part
        return output


def _step(loss: torch.Tensor, optimizer: torch.optim.Optimizer) -> None:
    if not torch.isfinite(loss):
        raise StudyAlgorithmUnavailableError("study_network_nonfinite")
    optimizer.zero_grad(set_to_none=True)
    loss.backward()
    optimizer.step()


def _rank_glu(fitting: StudyMatrix, prediction: Features, check: Check) -> Scores:
    groups = DailyGroups(fitting.dates)
    mean = fitting.features.mean(axis=0, dtype=np.float64)
    scale = fitting.features.std(axis=0, dtype=np.float64)
    scale[scale < 1e-9] = 1

    def inputs(rows: Features) -> torch.Tensor:
        return torch.from_numpy(((rows - mean) / scale).astype(np.float32))

    model = RankGLU(fitting.features.shape[1])
    optimizer = torch.optim.AdamW(model.parameters(), lr=0.001, weight_decay=0.0001)
    for _ in range(10):
        start = 0
        updates = 0
        for count in groups:
            check()
            day = slice(start, start + count)
            start += count
            labels = fitting.labels[day]
            if not np.any(labels == 0) or not np.any(labels == 1):
                continue
            scores = model(inputs(fitting.features[day]))
            good, bad = HeadPairs(labels, scores.detach().numpy().astype(np.float64))
            loss = functional.softplus(scores[bad] - scores[good]).mean()
            _step(loss, optimizer)
            updates += 1
        if not updates:
            raise StudyAlgorithmUnavailableError("study_rank_pairs_missing")
    output = np.empty(len(prediction), dtype=np.float64)
    model.eval()
    with torch.inference_mode():
        for start in range(0, len(output), 4096):
            check()
            batch = slice(start, start + 4096)
            output[batch] = model(inputs(prediction[batch])).numpy()
    return output


def _context(
    algorithm: str, x: Features, regimes: NDArray[np.int8], kronos: FrozenKronosMini | None, check: Check,
) -> Features:
    check()
    if len(x) > _TCN.batch_size:
        raise StudyAlgorithmUnavailableError("study_sequence_batch_too_large")
    if algorithm == "tcn_no_sequence":
        # Mask before fitting transforms and on every training and prediction batch.
        masked: Features = x.copy()
        masked[:, -SEQUENCE_WIDTH:] = 0
        return masked
    if algorithm == "kronos_mini":
        if kronos is None:
            raise StudyAlgorithmUnavailableError("kronos_artifact_missing")
        history = x[:, -SEQUENCE_WIDTH:].reshape(-1, 60, 6)
        with torch.inference_mode():
            encoded = kronos.encoder(history.copy())
        if (
            encoded.ndim != 2 or encoded.shape[0] != len(x) or not 1 <= encoded.shape[1] <= KRONOS_FEATURE_LIMIT
            or encoded.dtype != np.float32 or not np.isfinite(encoded).all()
        ):
            raise StudyAlgorithmUnavailableError("kronos_features_invalid")
        return np.column_stack((encoded, x))
    if algorithm == "tcn_regime":
        return np.column_stack((np.eye(3, dtype=np.float32)[regimes + 1], x))
    return x


def _sequence_scores(
    algorithm: str, fitting: StudyMatrix, training: _SequenceRows, prediction: _SequenceRows,
    check: Check, kronos: FrozenKronosMini | None,
) -> Scores:
    batch_size = _TCN.batch_size
    if algorithm == "tcn" and training.indices is None:
        # The native trainer and transform pass only read labels, features.shape and bounded row slices.
        # Narrow this call to those operations without changing the production training contract.
        classes = np.where(fitting.labels == 1, 2, fitting.returns_pct >= 0).astype(np.int8)
        rows_in = _ClassRows(training if training.sequences is not None else training.features, classes)
        fitted = cast(_ClassFit, FitMulticlassTcn)(rows_in, _TCN, 1, check)
        output = np.empty(len(prediction), dtype=np.float64)
        for start in range(0, len(output), batch_size):
            check()
            rows = slice(start, start + batch_size)
            logits = fitted.logits(prediction[rows])
            output[rows] = logits[:, 2] - np.logaddexp(logits[:, 0], logits[:, 1])
        return output

    first = training.context(0, algorithm, kronos, check)
    width = first.shape[1]
    auxiliary = width - SEQUENCE_WIDTH

    def batches(rows: _SequenceRows, start: int = 0) -> Iterator[Features]:
        for offset in range(start, len(rows), batch_size):
            values = rows.context(offset, algorithm, kronos, check)
            if values.shape[1] != width:
                raise StudyAlgorithmUnavailableError("kronos_width_changed")
            yield values

    means, scales = FitTcnBatchTransforms(chain((first,), batches(training, batch_size)), auxiliary, check)
    del first
    multiple = algorithm == "tcn_auxiliary"
    network: nn.Module
    if algorithm in ("tcn", "tcn_no_sequence", "kronos_mini"):
        network = TcnNetwork(auxiliary, _TCN.dropout, _TCN.architecture)
    else:
        network = MultiScaleTcn(auxiliary, attention=algorithm != "tcn_multiscale", heads=3 if multiple else 1)
    optimizer = torch.optim.AdamW(network.parameters(), lr=_TCN.learning_rate, weight_decay=_TCN.weight_decay)
    if multiple:
        _, _, downside, excess = TomorrowAuxiliaryTargets(fitting)

    def inputs(rows: Features) -> torch.Tensor:
        return torch.from_numpy(((rows - means) / scales).astype(np.float32))

    network.train()
    for _ in range(_TCN.epochs):
        for index, values in enumerate(batches(training)):
            positions = training.positions(index * batch_size)
            prediction_heads = network(inputs(values)).reshape(len(values), -1)
            observed = torch.from_numpy(fitting.labels[positions].astype(np.float32))
            if isinstance(network, TcnNetwork):
                classes = np.where(fitting.labels[positions] == 1, 2, fitting.returns_pct[positions] >= 0)
                loss = functional.cross_entropy(prediction_heads, torch.from_numpy(classes.astype(np.int64)))
            else:
                loss = functional.binary_cross_entropy_with_logits(prediction_heads[:, 0], observed)
            if multiple:
                downside_batch = torch.from_numpy(downside[positions].astype(np.float32))
                excess_batch = torch.from_numpy((excess[positions] / 100).astype(np.float32))
                loss += 0.1 * functional.binary_cross_entropy_with_logits(prediction_heads[:, 1], downside_batch)
                loss += 0.1 * functional.smooth_l1_loss(prediction_heads[:, 2], excess_batch)
            _step(loss, optimizer)
    network.eval()
    output = np.empty(len(prediction), dtype=np.float64)
    with torch.inference_mode():
        for index, values in enumerate(batches(prediction)):
            start = index * batch_size
            scores = network(inputs(values)).reshape(len(values), -1).numpy()
            output[start:start + batch_size] = (
                scores[:, 2] - np.logaddexp(scores[:, 0], scores[:, 1]) if isinstance(network, TcnNetwork)
                else scores[:, 0]
            )
    return output
