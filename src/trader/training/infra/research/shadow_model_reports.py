"""Immutable publication for complete Tomorrow shadow reports."""

from __future__ import annotations

import json
from pathlib import Path

from trader.infra.serialization.canonical import CanonicalJsonText, ContentHash
from trader.infra.serialization.sealing import PublishImmutable
from trader.training.application.shadow_model_report import ProjectShadowReport, ShadowModelReport


class ShadowModelReportConflictError(RuntimeError):
    pass


class ShadowModelReportIndex:
    def __init__(self, root: Path) -> None:
        self._root = root

    def seal(self, report: ShadowModelReport) -> str:
        window = f"{report.training_window_start.isoformat()}_{report.training_window_end.isoformat()}"
        path = self._root / report.spec_hash / window / "shadow-report.json"
        expected = ProjectShadowReport(report)
        if ContentHash(expected) != report.content_hash:
            raise ShadowModelReportConflictError("shadow report hash or schema is invalid")
        if path.exists():
            _verify(path, report.content_hash, expected)
            return report.content_hash
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = {**expected, "content_hash": report.content_hash}
        PublishImmutable(path, CanonicalJsonText(payload))
        _verify(path, report.content_hash, expected)
        return report.content_hash


def _verify(path: Path, expected_hash: str, expected_payload: dict[str, object]) -> None:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise TypeError("shadow artifact payload is not an object")
        persisted_hash = raw.pop("content_hash")
        if not isinstance(persisted_hash, str) or persisted_hash != expected_hash:
            raise ValueError("shadow artifact identity mismatch")
        if ContentHash(raw) != persisted_hash or raw != json.loads(CanonicalJsonText(expected_payload)):
            raise ValueError("shadow artifact payload mismatch")
    except (KeyError, TypeError, ValueError, json.JSONDecodeError) as exc:
        raise ShadowModelReportConflictError("shadow report hash or schema is invalid") from exc


__all__ = ["ShadowModelReportConflictError", "ShadowModelReportIndex"]
