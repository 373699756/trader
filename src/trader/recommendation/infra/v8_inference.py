"""Bounded local checkpoint loading and one complete cross-sectional inference pass."""

from __future__ import annotations

from datetime import date
from hashlib import sha256
from pathlib import Path
from pickle import UnpicklingError

from trader.infra.atomic_files.json import SyncDirectory
from trader.infra.regular_file import ReadRegularFile
from trader.infra.serialization.sealing import PublishImmutable
from trader.recommendation.domain.v8 import V8_WEIGHT_SHA256, SelectV8Basket, V8Basket, V8Price, V8Score
from trader.recommendation.domain.v8_factors import BuildV8Features, PrepareV8Universe, SignalBar

_WEIGHT_BYTES = 4_061_827


def _verified_weights(path: Path) -> bytes:
    try:
        payload = ReadRegularFile(path, maximum_bytes=_WEIGHT_BYTES)
    except FileNotFoundError as error:
        raise ValueError("v8_weights_missing") from error
    except ValueError as error:
        raise ValueError("v8_weight_digest_mismatch") from error
    except OSError as error:
        raise ValueError("v8_weights_unreadable") from error
    if len(payload) != _WEIGHT_BYTES or sha256(payload).hexdigest() != V8_WEIGHT_SHA256:
        raise ValueError("v8_weight_digest_mismatch")
    return payload


def InstallV8Weights(source: Path, root: Path) -> None:
    """Install verified bytes exactly once. Never replace another checkpoint."""
    payload = _verified_weights(source)
    target = root / "v8" / "m2alpha-m2m.pt"
    if PublishImmutable(target, payload):
        SyncDirectory(target.parent)
    else:
        _verified_weights(target)


def RunV8Inference(
    weights: Path,
    bars: tuple[V8Price, ...],
    signal_date: date,
    eligible_codes: frozenset[str],
    previous_codes: tuple[str, ...],
) -> V8Basket:
    """Score one cross-section of either observed or locally estimated inputs."""
    payload = _verified_weights(weights)
    window = PrepareV8Universe(bars, signal_date, eligible_codes)
    try:
        from trader.recommendation.infra.v8_network import ScoreV8Panel
    except (ImportError, OSError) as error:
        raise ValueError("v8_torch_unavailable") from error
    try:
        values = ScoreV8Panel(payload, BuildV8Features(window))
    except (UnpicklingError, RuntimeError, OSError, ArithmeticError) as error:
        raise ValueError("v8_inference_failed") from error
    if len(values) != len(window):
        raise ValueError("v8_score_count_mismatch")
    scores = tuple(V8Score(SignalBar(series[-1]), value) for series, value in zip(window, values, strict=True))
    return SelectV8Basket(scores, eligible_codes, previous_codes)


__all__ = ["InstallV8Weights", "RunV8Inference"]
