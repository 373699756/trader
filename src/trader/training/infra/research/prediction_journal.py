"""Immutable per-day receipts kept outside the active model and market data roots."""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping
from datetime import date, datetime, time
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory

from trader.infra.atomic_files.json import SyncDirectory
from trader.infra.clock.shanghai import InShanghaiTime
from trader.infra.process_lock import ProcessLock
from trader.infra.regular_file import ReadRegularFile
from trader.infra.serialization.canonical_codec import CanonicalDigest, CanonicalText
from trader.infra.serialization.fields import AsSequence, IsFiniteNumber, IsSha256Text, IsTextSequence
from trader.infra.serialization.sealing import PublishImmutable
from trader.infra.settings.parser import RequireMapping, Text
from trader.recommendation.domain.outcomes.prediction_target import (
    ParsePredictionTargetIdentity,
    PredictionTarget,
    PredictionTargets,
    ProfilePredictionTargets,
)
from trader.recommendation.domain.publication.models import Strategy
from trader.recommendation.domain.scoring.profile_identity import SCORING_PROFILE_IDS
from trader.training.application.company_replay import CompanyCaptureError, CompanyCaptureReport, FallbackVerification
from trader.training.application.daily_predictions import CapturedSession, PredictionGroup
from trader.training.domain.evaluation.company_replay import COMPANY_REPLAY_ARMS, CompanyReplaySelection
from trader.training.domain.model_publication import ModelPublicationIdentity
from trader.training.infra.research.company_replay_evidence import PredictionLockName

_MAX_BYTES = 256 * 1024


def _safe(path: Path) -> Path:
    if path.is_symlink() or path.resolve() != path:
        raise ValueError("prediction_receipt_path_invalid")
    return path


def _write(path: Path, payload: Mapping[str, object]) -> None:
    data = CanonicalText({"payload": payload, "sha256": CanonicalDigest(payload)}).encode()
    if len(data) > _MAX_BYTES:
        raise ValueError("prediction_receipt_too_large")
    if PublishImmutable(_safe(path), data):
        SyncDirectory(path.parent)
    elif ReadRegularFile(path, maximum_bytes=_MAX_BYTES) != data:
        raise ValueError("prediction_receipt_conflict")


def _read(path: Path) -> Mapping[str, object]:
    data = ReadRegularFile(_safe(path), maximum_bytes=_MAX_BYTES)
    try:
        raw = json.loads(data)
        if not isinstance(raw, dict) or CanonicalText(raw).encode() != data:
            raise ValueError("prediction_receipt_malformed")
        payload = RequireMapping(raw, "payload")
        if set(raw) != {"sha256", "payload"} or raw["sha256"] != CanonicalDigest(payload):
            raise ValueError("prediction_receipt_conflict")
        return payload
    except RecursionError as exc:
        raise ValueError("prediction_receipt_malformed") from exc


def _window(raw: object, day: date, size: int) -> tuple[date, ...]:
    if not IsTextSequence(raw) or len(raw) not in (0, size):
        raise ValueError("prediction_capture_dates_invalid")
    dates = tuple(date.fromisoformat(value) for value in raw)
    if dates and (dates[0] <= day or tuple(sorted(set(dates))) != dates):
        raise ValueError("prediction_capture_dates_invalid")
    return dates


def _target(raw: Mapping[str, object], strategy: Strategy) -> PredictionTarget:
    value = ParsePredictionTargetIdentity(Text(raw, strategy.value))
    if value is None or value.strategy is not strategy:
        raise ValueError("prediction_capture_target_invalid")
    return value


def _group_name(group: PredictionGroup) -> str:
    return f"{group.session.day.isoformat()}-{group.profile}-{group.target.strategy.value}"


def _digest(raw: Mapping[str, object], key: str) -> str:
    value = Text(raw, key)
    if not IsSha256Text(value):
        raise ValueError("prediction_capture_identity_invalid")
    return value


def _models(raw: object) -> tuple[ModelPublicationIdentity, ...]:
    rows = AsSequence(raw)
    if not rows or len(rows) != 2 * len(SCORING_PROFILE_IDS):
        raise ValueError("prediction_capture_models_invalid")
    models = []
    for profile in SCORING_PROFILE_IDS:
        for strategy in (Strategy.TOMORROW, Strategy.D25):
            entry, = (r for r in rows if isinstance(r, dict) and r.get("profile") == profile and r.get("strategy") == strategy.value)
            model = _digest(entry, "model")
            models.append(ModelPublicationIdentity(
                profile, strategy, model, _digest(entry, "publication"), date.fromisoformat(Text(entry, "label_cutoff")),
                _digest(entry, "training_history_hash"), _digest(entry, "training_run_hash"), _digest(entry, "probability"),
            ))
    return tuple(models)


def _identity(group: PredictionGroup, digest: str) -> dict[str, object]:
    return {
        "day": group.session.day.isoformat(), "profile": group.profile, "target": group.target.identity,
        "adoption_sha256": group.session.adoption, "lock_sha256": digest,
        "capture_sha256": group.session.receipt_digest,
        "prediction_dates": [day.isoformat() for day in group.dates],
    }


def _check_predictions(raw: Mapping[str, object], target: PredictionTarget) -> bool:
    groups = AsSequence(raw.get("groups"))
    if not groups or len(groups) != len(COMPANY_REPLAY_ARMS):
        raise ValueError("prediction_groups_invalid")
    remaining: set[str] = set()
    for arm, entry in zip(COMPANY_REPLAY_ARMS, groups, strict=True):
        if not isinstance(entry, dict) or entry.get("arm") != arm or not IsTextSequence(entry.get("fixed")):
            raise ValueError("prediction_groups_invalid")
        remaining.update(CompanyReplaySelection(arm, tuple(entry["fixed"]), ()).fixed)
    rows = AsSequence(raw.get("predictions"))
    if not rows or len(rows) != len(remaining):
        raise ValueError("prediction_population_invalid")
    complete = True
    for row in rows:
        if not isinstance(row, dict) or set(row) != {"code", "hit", "close_return_pct", "down_five"}:
            raise ValueError("prediction_row_invalid")
        code, hit, change, down = row["code"], row["hit"], row["close_return_pct"], row["down_five"]
        if not isinstance(code, str) or code not in remaining:
            raise ValueError("prediction_population_invalid")
        remaining.remove(code)
        if change is None:
            # A confirmed Tomorrow suspension is a miss even without a comparable close.
            if down is not None or hit is not None and not (target.strategy is Strategy.TOMORROW and hit is False):
                raise ValueError("prediction_unknown_price_invalid")
            complete = False
        # The label and drop use exact ratios. Their float projection can round to the boundary from either side.
        elif (
            not IsFiniteNumber(change) or change <= -100 or type(hit) is not bool or type(down) is not bool
            or change != -5 and down is not (change < -5)
            or hit and change < target.threshold_bps / 100
            or not hit and target.strategy is Strategy.D25 and change > target.threshold_bps / 100
        ):
            raise ValueError("prediction_price_invalid")
    return complete


def PredictionJournalLock(root: Path) -> ProcessLock:
    """Reserve a directory for the full CLI invocation, including the intervals between passes."""
    _safe(root).mkdir(mode=0o700, parents=True, exist_ok=True)
    path = _safe(root / ".predictions.lock")
    if path.exists() and (not path.is_file() or path.stat().st_nlink != 1):
        raise ValueError("prediction_journal_lock_invalid")
    return ProcessLock(path, label="daily predictions")


class PredictionJournal:
    def __init__(self, root: Path, now: Callable[[], datetime], load_targets: Callable[[Path], PredictionTargets]) -> None:
        self._root = _safe(root)
        self._now = now
        self._load_targets = load_targets

    def days(self) -> tuple[date, ...]:
        dates = []
        for number, path in enumerate(self._root.iterdir(), 1):
            if number > 4096:
                raise ValueError("prediction_journal_limit")
            if path.name.startswith("."):
                continue
            day = date.fromisoformat(path.name)
            if day.isoformat() != path.name or not _safe(path).is_dir():
                raise ValueError("prediction_journal_invalid")
            dates.append(day)
        return tuple(sorted(dates))

    def capture(self, day: date, prepare: Callable[[Path], CompanyCaptureReport]) -> CapturedSession:
        destination = _safe(self._root / day.isoformat())
        with TemporaryDirectory(dir=self._root, prefix=".preclose-") as temporary:
            stage = Path(temporary) / "day"
            stage.mkdir(mode=0o700)
            receipt = prepare(stage)
            targets = self._load_targets(stage / "inputs" / day.isoformat() / "config" / "strategy.json")
            _write(stage / "capture.json", {
                "day": receipt.trade_date, "adoption_sha256": receipt.candidate_adoption_sha256,
                "observed_at": receipt.observed_at, "adopted_at": receipt.adopted_at,
                "reference_identity": receipt.reference_identity, "calendar_through": receipt.calendar_through,
                "current_company": receipt.current_company_identity, "candidate_company": receipt.publication,
                "runtime_adoption_verified": False,
                "models": [
                    {
                        "profile": m.profile_id, "strategy": m.strategy.value, "model": m.model_hash,
                        "probability": m.probability_hash,
                        "publication": m.metadata_hash, "label_cutoff": m.label_cutoff,
                        "training_history_hash": m.training_history_hash, "training_run_hash": m.training_run_hash,
                    }
                    for m in receipt.decoded_models
                ],
                "targets": {
                    profile: {strategy.value: targets.for_profile(profile, strategy).identity
                              for strategy in (Strategy.TOMORROW, Strategy.D25)} for profile in SCORING_PROFILE_IDS
                },
                "tomorrow": receipt.tomorrow_dates, "d25": receipt.d25_dates,
            })
            current = InShanghaiTime(self._now())
            if (
                receipt.trade_date != day or current.date() != day or current.time() >= time(15)
                or not receipt.observed_at <= receipt.adopted_at <= current or destination.exists()
            ):
                raise CompanyCaptureError("candidate_capture_outside_window")
            stage.rename(destination)
            SyncDirectory(self._root)
        session = self.read(day)
        if session is None:
            raise ValueError("prediction_capture_missing")
        return session

    def miss(self, day: date) -> None:
        current = InShanghaiTime(self._now())
        if current.date() < day or current.date() == day and current.time() < time(15):
            raise ValueError("prediction_capture_still_open")
        directory = _safe(self._root / day.isoformat())
        with TemporaryDirectory(dir=self._root, prefix=".missed-") as temporary:
            stage = Path(temporary) / "day"
            stage.mkdir(mode=0o700)
            _write(stage / "missed.json", {"day": day, "reason": "preclose_capture_missing"})
            stage.rename(directory)
            SyncDirectory(self._root)

    def read(self, day: date) -> CapturedSession | None:
        root = self._root / day.isoformat()
        missed = _safe(root / "missed.json")
        if missed.exists():
            if _read(missed) != {"day": day.isoformat(), "reason": "preclose_capture_missing"} or (root / "capture.json").exists():
                raise ValueError("prediction_capture_conflict")
            return None
        raw = _read(root / "capture.json")
        adoption = raw.get("adoption_sha256")
        if raw.get("day") != day.isoformat() or not IsSha256Text(adoption):
            raise ValueError("prediction_capture_identity_invalid")
        targets = RequireMapping(raw, "targets")

        def pair(profile: str) -> ProfilePredictionTargets:
            entry = RequireMapping(targets, profile)
            return ProfilePredictionTargets(_target(entry, Strategy.TOMORROW), _target(entry, Strategy.D25))

        return CapturedSession(
            day, root, adoption, PredictionTargets(pair("v1"), pair("v2"), pair("v3"), pair("v5")),
            _window(raw.get("tomorrow"), day, 1), _window(raw.get("d25"), day, 4),
            _digest(raw, "reference_identity"), _digest(raw, "current_company"), _digest(raw, "candidate_company"),
            _models(raw.get("models")), CanonicalDigest(raw),
        )

    def pin(self, group: PredictionGroup) -> str | None:
        path = _safe(group.session.directory / "pins" / f"{_group_name(group)}.json")
        if not path.exists():
            return None
        raw = _read(path)
        digest = raw.get("lock_sha256")
        if not IsSha256Text(digest) or raw != _identity(group, digest):
            raise ValueError("prediction_lock_invalid")
        self._verify_lock(group, digest)
        return digest

    @staticmethod
    def _verify_lock(group: PredictionGroup, digest: str) -> bytes:
        name = PredictionLockName(group.session.day, group.profile, group.target.strategy)
        path = _safe(group.session.directory / "signals" / _group_name(group) / name)
        content = ReadRegularFile(path, maximum_bytes=_MAX_BYTES)
        if sha256(content).hexdigest() != digest:
            raise ValueError("prediction_lock_changed")
        return content

    def remember(self, group: PredictionGroup, digest: str) -> None:
        self._verify_lock(group, digest)
        if InShanghaiTime(self._now()).date() != group.session.day:
            raise ValueError("prediction_pin_outside_signal_day")
        _write(group.session.directory / "pins" / f"{_group_name(group)}.json", _identity(group, digest))

    def completed(self, group: PredictionGroup, digest: str) -> bool:
        path = _safe(group.session.directory / "checks" / f"{_group_name(group)}.json")
        if not path.exists():
            return False
        self._validate_check(group, digest, _read(path), complete=True)
        return True

    def _validate_check(
        self, group: PredictionGroup, digest: str, raw: Mapping[str, object], *, complete: bool,
    ) -> None:
        try:
            lock = json.loads(self._verify_lock(group, digest))
            prices_complete = _check_predictions(raw, group.target)
        except (RecursionError, OverflowError) as exc:
            raise ValueError("prediction_check_invalid") from exc
        if (
            raw.get("identity") != _identity(group, digest) or raw.get("complete") is not complete
            or not IsSha256Text(raw.get("history")) or raw.get("settlement_eligible") is not False
            or not isinstance(lock, dict) or lock.get("selections") != raw.get("groups")
            or not isinstance(raw.get("locked_at"), str) or raw["locked_at"] != lock.get("locked_at")
            or prices_complete is not complete
        ):
            raise ValueError("prediction_check_invalid")

    def record(self, group: PredictionGroup, digest: str, result: FallbackVerification, *, complete: bool) -> None:
        review = result.prediction_review
        if (
            result.failure_reason or result.prediction_dates != group.dates or not review or review.lock_sha256 != digest
            or self.pin(group) != digest
        ):
            raise ValueError("prediction_review_identity_invalid")
        payload = {
            "identity": _identity(group, digest), "complete": complete, "settlement_eligible": False,
            "history": review.source_identity, "locked_at": review.locked_at.isoformat(),
            "groups": [{"arm": arm.arm, "fixed": list(arm.fixed)} for arm in result.selections],
            "predictions": [
                {"code": row.code, "hit": row.hit, "close_return_pct": row.close_return_pct, "down_five": row.down_five}
                for row in review.predictions
            ],
        }
        self._validate_check(group, digest, payload, complete=complete)
        suffix = "" if complete else f".partial-{review.source_identity}"
        _write(group.session.directory / "checks" / f"{_group_name(group)}{suffix}.json", payload)
