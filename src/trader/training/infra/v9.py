"""Fit and publish independent local V9 return, ranking and adverse-excursion heads."""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime, time
from hashlib import sha256
from math import isfinite
from pathlib import Path

import lightgbm as lgb
import numpy as np
from numpy.typing import NDArray

from trader.infra.atomic_files.json import AtomicWriteJson
from trader.infra.clock.shanghai import InShanghaiTime
from trader.infra.regular_file import ReadRegularFile
from trader.infra.serialization.canonical_codec import CanonicalDigest, CanonicalText, EncodeCanonicalValue
from trader.infra.sqlite_policy import SQLiteIoPolicy
from trader.recommendation.domain.market.models import MarketQuote
from trader.recommendation.domain.publication.models import Strategy
from trader.training.domain.probability_calibration import ProbabilityCalibration
from trader.training.domain.v9 import V9_FEATURES, V9Horizon, V9Prediction
from trader.training.infra.probability_calibration import (
    DecodeProbabilityCalibration,
    EncodeProbabilityCalibration,
    FitProbabilityCalibration,
)
from trader.training.infra.v9_history import ReadV9Samples, V9History, V9OnlineFeatures, V9Samples

_MAX_BYTES = 16 * 1024 * 1024
_ROUNDS = 80
_OBJECTIVES = ("regression", "lambdarank", "binary")
_Float = NDArray[np.float64]


@dataclass(frozen=True, slots=True)
class V9Receipt:
    strategy: Strategy
    trained_at: datetime
    source_cutoff: date
    source_hash: str
    model_hash: str
    fit_dates: int
    fitting_rows: int
    calibration_rows: int
    validation_rows: int
    validation_rmse: float
    validation_brier: float
    validation_rank_ic: float | None


@dataclass(frozen=True, slots=True)
class _Heads:
    regression: lgb.Booster
    ranking: lgb.Booster
    risk: lgb.Booster

    def predict(self, features: NDArray[np.float32]) -> tuple[_Float, _Float, _Float]:
        try:
            return (
                _predict(self.regression, features),
                _predict(self.ranking, features),
                _predict(self.risk, features),
            )
        except lgb.basic.LightGBMError as exc:
            raise ValueError("v9_prediction_failed") from exc


@dataclass(frozen=True, slots=True)
class V9Model:
    strategy: Strategy
    trained_at: datetime
    source_cutoff: date
    model_hash: str
    fit_dates: int
    _heads: _Heads
    _bias: float
    _calibration: ProbabilityCalibration

    def predict(self, history: V9History, quotes: tuple[MarketQuote, ...]) -> tuple[V9Prediction, ...]:
        if self.trained_at > history.as_of or self.source_cutoff > history.dates[-1]:
            raise ValueError("v9_model_not_visible")
        codes, features = V9OnlineFeatures(history, quotes)
        if not codes:
            return ()
        expected, rank, logits = self._heads.predict(features)
        risk = _calibrated(logits, self._calibration)
        return tuple(
            V9Prediction(code, float(value + self._bias), float(score), float(loss))
            for code, value, score, loss in zip(codes, expected, rank, risk, strict=True)
        )


def _implementation() -> str:
    root = Path(__file__).resolve().parents[1]
    digest = sha256()
    for name in (
        "domain/v9.py", "infra/v9_history.py", "infra/v9.py",
        "infra/probability_calibration.py", "infra/logistic_fitting.py",
    ):
        digest.update(name.encode())
        digest.update(sha256(ReadRegularFile(root / name, maximum_bytes=1024 * 1024)).digest())
    return digest.hexdigest()


def _predict(model: lgb.Booster, features: NDArray[np.float32]) -> _Float:
    scores = np.asarray(model.predict(features, raw_score=True, num_threads=1), dtype=np.float64)
    if scores.shape != (len(features),) or not np.isfinite(scores).all():
        raise ValueError("v9_prediction_invalid")
    return scores


def _calibrated(logits: _Float, calibration: ProbabilityCalibration) -> _Float:
    scores = calibration.intercept + calibration.slope * logits
    if not np.isfinite(scores).all():
        raise ValueError("v9_calibration_invalid")
    return np.exp(-np.logaddexp(0.0, -scores))


def _ranks(values: _Float) -> _Float:
    _, indices, counts = np.unique(values, return_inverse=True, return_counts=True)
    return np.asarray((counts.cumsum() - (counts + 1) / 2)[indices.ravel()], dtype=np.float64)


def _grades(returns: _Float, groups: tuple[int, ...]) -> NDArray[np.int32]:
    """Map each day's excess return midranks to ten ordered grades, including ties."""
    grades = np.empty(len(returns), dtype=np.int32)
    start = 0
    for count in groups:
        day = slice(start, start + count)
        grades[day] = np.floor(10 * _ranks(returns[day]) / count)
        start += count
    return grades


def _rank_ic(scores: _Float, returns: _Float, groups: tuple[int, ...]) -> float | None:
    start = 0
    values: list[float] = []
    for count in groups:
        day = slice(start, start + count)
        first, second = _ranks(scores[day]), _ranks(returns[day])
        if np.ptp(first) == 0 or np.ptp(second) == 0:
            return None
        values.append(float(np.corrcoef(first, second)[0, 1]))
        start += count
    return float(np.mean(values))


def _fit(samples: V9Samples, fit_dates: int, check: Callable[[], None]) -> _Heads:
    groups = samples.groups[:fit_dates]
    size = sum(groups)
    if not np.any(samples.severe[:size]) or np.all(samples.severe[:size]):
        raise ValueError("v9_fitting_requires_both_risk_labels")
    weights = np.repeat(size / (len(groups) * np.asarray(groups)), groups).astype(np.float32)

    def fit(objective: str, labels: NDArray[np.generic]) -> lgb.Booster:
        check()
        dataset = lgb.Dataset(
            samples.features[:size],
            label=labels,
            group=np.asarray(groups, dtype=np.int32) if objective == "lambdarank" else None,
            weight=weights,
            feature_name=list(V9_FEATURES),
        )
        params = {
            "objective": objective, "max_depth": 4, "num_leaves": 15, "max_bin": 63,
            "learning_rate": 0.05, "min_data_in_leaf": 40, "histogram_pool_size": 64,
            "num_threads": 1, "seed": 0, "deterministic": True, "force_col_wise": True,
            "verbosity": -1,
        }
        if objective == "lambdarank":
            params["lambdarank_truncation_level"] = 10
        return lgb.train(params, dataset, num_boost_round=_ROUNDS, callbacks=[lambda _environment: check()])

    return _Heads(
        fit("regression", samples.excess[:size]),
        fit("lambdarank", _grades(samples.excess[:size], groups)),
        fit("binary", samples.severe[:size].astype(np.int8)),
    )


def TrainV9(
    history_root: Path,
    model_root: Path,
    strategy: Strategy,
    *,
    sqlite_policy: SQLiteIoPolicy,
    now: Callable[[], datetime],
    check: Callable[[], None],
    fit_dates: int = 250,
) -> V9Receipt:
    """Fit once, calibrate separately, then measure the fixed heads without optimizing on validation."""
    check()
    implementation = _implementation()
    started = InShanghaiTime(now())
    samples = ReadV9Samples(history_root, strategy, fit_dates, started, sqlite_policy, check)
    size = sum(samples.groups[:fit_dates])
    calibration_rows = sum(samples.groups[fit_dates:-20])
    split = size + calibration_rows
    try:
        heads = _fit(samples, fit_dates, check)
    except lgb.basic.LightGBMError as exc:
        raise ValueError("v9_fitting_failed") from exc
    check()
    calibration = slice(size, split)
    expected, _, logits = heads.predict(samples.features[calibration])
    bias = float(np.mean(samples.excess[calibration] - expected))
    risk = FitProbabilityCalibration(logits, samples.severe[calibration].astype(np.float64), check)
    check()
    expected, rank, logits = heads.predict(samples.features[split:])
    rmse = float(np.sqrt(np.mean(np.square(expected + bias - samples.excess[split:]))))
    brier = float(np.mean(np.square(_calibrated(logits, risk) - samples.severe[split:])))
    ic = _rank_ic(rank, samples.excess[split:], samples.groups[-20:])
    trained_at = InShanghaiTime(now())
    if trained_at < started:
        raise ValueError("v9_clock_regression")
    payload = {
        "strategy": strategy.value, "source_hash": samples.source_hash, "source_cutoff": samples.source_cutoff.isoformat(),
        "trained_at": trained_at.isoformat(), "implementation": implementation, "fit_dates": fit_dates,
        "dates": [day.isoformat() for day in samples.dates], "groups": list(samples.groups),
        "bias": bias, "risk": EncodeProbabilityCalibration(risk),
        "validation_rmse": rmse, "validation_brier": brier, "validation_rank_ic": ic,
        "regression": heads.regression.model_to_string(),
        "lambdarank": heads.ranking.model_to_string(),
        "binary": heads.risk.model_to_string(),
    }
    digest = CanonicalDigest(payload)
    document = {"model_hash": digest, "payload": payload}
    encoded = CanonicalText(document).encode()
    if len(encoded) > _MAX_BYTES:
        raise ValueError("v9_model_size_limit")
    _decode(encoded, strategy, fit_dates)
    check()
    AtomicWriteJson(model_root / strategy.value / "model.json", EncodeCanonicalValue(document))
    return V9Receipt(
        strategy, trained_at, samples.source_cutoff, samples.source_hash, digest, fit_dates,
        size, calibration_rows, len(expected), rmse, brier, ic,
    )


def _booster(text: object, objective: str) -> lgb.Booster:
    if not isinstance(text, str) or not text.startswith("tree\n"):
        raise ValueError("v9_model_invalid")
    try:
        model = lgb.Booster(model_str=text)
    except lgb.basic.LightGBMError as exc:
        raise ValueError("v9_model_invalid") from exc
    if (
        tuple(model.feature_name()) != V9_FEATURES or not 1 <= model.num_trees() <= _ROUNDS
        or model.dump_model()["objective"].split()[0] != objective
    ):
        raise ValueError("v9_model_identity_mismatch")
    return model


def _number(value: object) -> float:
    if isinstance(value, bool) or not isinstance(value, (float, int)) or not isfinite(value):
        raise ValueError("v9_model_number_invalid")
    return float(value)


def _decode(encoded: bytes, strategy: Strategy, fit_dates: int | None) -> V9Model:
    document = json.loads(encoded)
    if not isinstance(document, dict) or set(document) != {"model_hash", "payload"}:
        raise ValueError("v9_model_invalid")
    payload = document["payload"]
    if not isinstance(payload, dict) or set(payload) != {
        "strategy", "trained_at", "source_cutoff", "source_hash", "implementation", "fit_dates",
        "dates", "groups", "bias", "risk", "validation_rmse", "validation_brier", "validation_rank_ic", *_OBJECTIVES,
    }:
        raise ValueError("v9_model_invalid")
    if document["model_hash"] != CanonicalDigest(payload):
        raise ValueError("v9_model_hash_mismatch")
    count = payload["fit_dates"]
    source = payload["source_hash"]
    if (
        payload["strategy"] != strategy.value or payload["implementation"] != _implementation()
        or type(count) is not int or count not in (250, 500) or (fit_dates is not None and count != fit_dates)
        or not isinstance(source, str) or len(source) != 64 or any(c not in "0123456789abcdef" for c in source)
    ):
        raise ValueError("v9_model_identity_mismatch")
    groups = payload["groups"]
    days = payload["dates"]
    if (
        not isinstance(days, list) or not isinstance(groups, list)
        or len(groups) != count + 40 or len(days) != len(groups)
        or any(type(n) is not int or n < 2 for n in groups)
        or not all(isinstance(day, str) for day in (*days, payload["trained_at"], payload["source_cutoff"]))
    ):
        raise ValueError("v9_model_dates_invalid")
    dates = tuple(date.fromisoformat(day) for day in days)
    cutoff = date.fromisoformat(payload["source_cutoff"])
    trained = InShanghaiTime(datetime.fromisoformat(payload["trained_at"]))
    if (
        dates != tuple(sorted(set(dates))) or (cutoff - dates[-1]).days < V9Horizon(strategy)
        or (dates[count] - dates[count - 1]).days < 6 or (dates[-20] - dates[-21]).days < 6
        or trained < datetime.combine(cutoff, time(15), tzinfo=trained.tzinfo)
    ):
        raise ValueError("v9_model_dates_invalid")
    risk = DecodeProbabilityCalibration(payload["risk"])
    ic = payload["validation_rank_ic"]
    if (
        risk.downside is not None or risk.rows != sum(groups[-40:-20])
        or not 0 <= _number(payload["validation_brier"]) <= 1 or _number(payload["validation_rmse"]) < 0
        or (ic is not None and not -1 <= _number(ic) <= 1)
    ):
        raise ValueError("v9_model_evaluation_invalid")
    heads = _Heads(*(_booster(payload[key], key) for key in _OBJECTIVES))
    return V9Model(strategy, trained, cutoff, document["model_hash"], count, heads, _number(payload["bias"]), risk)


def LoadV9(model_root: Path, strategy: Strategy, *, fit_dates: int | None = None) -> V9Model:
    V9Horizon(strategy)
    path = model_root / strategy.value / "model.json"
    try:
        return _decode(ReadRegularFile(path, maximum_bytes=_MAX_BYTES), strategy, fit_dates)
    except (OverflowError, RecursionError, TypeError) as exc:
        raise ValueError("v9_model_invalid") from exc


__all__ = [
    "V9Model",
    "V9Receipt",
    "LoadV9",
    "TrainV9",
]
