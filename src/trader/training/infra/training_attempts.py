"""The most recent completed training attempt, kept outside published model directories."""

import json
from datetime import date, datetime
from pathlib import Path

from trader.infra.atomic_files.json import AtomicWriteJson
from trader.infra.regular_file import ReadRegularFile
from trader.recommendation.domain.publication.models import Strategy
from trader.recommendation.domain.scoring.profile_identity import ScoringProfileId
from trader.training.domain.model_publication import TrainingAttempt


def WriteTrainingAttempt(root: Path, profile: ScoringProfileId, strategy: Strategy, attempt: TrainingAttempt) -> None:
    AtomicWriteJson(root / "attempts" / profile / (strategy.value + ".json"), {
        "finished_at": attempt.finished_at.isoformat(),
        "source_cutoff": attempt.source_cutoff.isoformat() if attempt.source_cutoff else None,
        "status": attempt.status, "reason": attempt.reason,
    })


def ReadTrainingAttempt(root: Path, profile: ScoringProfileId, strategy: Strategy) -> TrainingAttempt | None:
    path = root / "attempts" / profile / (strategy.value + ".json")
    try:
        raw = ReadRegularFile(path, maximum_bytes=4096)
    except FileNotFoundError:
        return None
    doc = json.loads(raw)
    if not isinstance(doc, dict) or set(doc) != {"finished_at", "source_cutoff", "status", "reason"} or (
        doc["status"] not in ("trained", "reused", "failed", "cancelled")
        or (doc["reason"] is not None and not isinstance(doc["reason"], str))
        or not isinstance(doc["finished_at"], str)
        or (doc["source_cutoff"] is not None and not isinstance(doc["source_cutoff"], str))
    ):
        raise ValueError("training_attempt_invalid")
    finished = datetime.fromisoformat(doc["finished_at"])
    if finished.utcoffset() is None:
        raise ValueError("training_attempt_invalid")
    return TrainingAttempt(finished, date.fromisoformat(doc["source_cutoff"]) if doc["source_cutoff"] else None,
                           doc["status"], doc["reason"])
