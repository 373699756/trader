"""Canonical inventory for the local share, with independent download and model cutoffs."""

import json
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta

from trader.infra.serialization.canonical import CanonicalJsonBytes
from trader.infra.serialization.fields import IsInteger, IsSha256Text

COMPANY_FILES = ("coverage.jsonl", "financial.jsonl", "pledge.jsonl", "risks.jsonl", "unlock.jsonl")
REFERENCE_FILES = ("calendar.json", "securities.jsonl", "st.jsonl", "industry.jsonl")
_DOWNLOAD = frozenset(f"{group}/{name}" for group, files in (("meta", REFERENCE_FILES), ("company", COMPANY_FILES))
                      for name in files)
_PAIRS = tuple(
    frozenset(f"models/{profile}/{strategy}/{name}.json" for name in ("metadata", "model"))
    for profile in ("v1", "v2", "v3", "v5") for strategy in ("tomorrow", "d25")
)
_ALLOWED = _DOWNLOAD.union(*_PAIRS)
_OFFSET = timedelta(hours=8)


def RequireSharePaths(paths: tuple[str, ...]) -> None:
    """Accept complete download files and any subset of whole model pairs."""
    names = frozenset(paths)
    if not names or len(names) != len(paths) or not names <= _ALLOWED:
        raise ValueError("share_unexpected_files")
    for group in (_DOWNLOAD, *_PAIRS):
        if names.intersection(group) and not group <= names:
            raise ValueError("share_incomplete_group")


def ShareSizeLimit(path: str) -> int:
    if path == "manifest.json":
        return 128 * 1024
    if path not in _ALLOWED:
        raise ValueError("share_unexpected_files")
    if path.startswith("models/"):
        if "/tomorrow/" in path:
            return (16 if path.endswith("/model.json") else 1) * 1024**2
        return (160 if path.endswith("/model.json") else 32) * 1024**2
    return (64 if path.startswith("company/") else 16) * 1024**2


def ProjectionDependencies(path: str) -> tuple[str, ...]:
    if path in ("company/risks.jsonl", "company/unlock.jsonl"):
        return ("company/coverage.jsonl",)
    if path in ("meta/st.jsonl", "meta/industry.jsonl"):
        return ("meta/securities.jsonl",)
    if path.startswith("models/") and path.endswith("/model.json"):
        return (path.removesuffix("model.json") + "metadata.json",)
    return ()


@dataclass(frozen=True, slots=True)
class ManifestEntry:
    path: str
    sha256: str
    size: int
    rows: int
    dependencies: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class ShareManifest:
    cutoff: datetime
    download_cutoff: datetime | None
    entries: tuple[ManifestEntry, ...]
    meta: bytes | None


def SharedManifestDocument(
    cutoff: datetime, files: tuple[ManifestEntry, ...], reference: Mapping[str, object] | None,
    *, download_cutoff: datetime | None = None,
) -> dict[str, object]:
    if any(item.path in _DOWNLOAD for item in files):
        download_cutoff = download_cutoff or cutoff
    else:
        download_cutoff = None
    return {
        "cutoff": cutoff.isoformat(), "download_cutoff": download_cutoff.isoformat() if download_cutoff else None,
        "meta": reference,
        "files": [
            {"path": item.path, "sha256": item.sha256, "bytes": item.size, "rows": item.rows,
             "dependencies": item.dependencies}
            for item in sorted(files, key=lambda entry: entry.path)
        ],
    }


def _object(contents: bytes) -> dict[str, object]:
    try:
        value = json.loads(contents.decode("utf-8"))
    except RecursionError as exc:
        raise ValueError("share_invalid_json") from exc
    if not isinstance(value, dict):
        raise ValueError("share_invalid_json")
    return value


def _time(value: object) -> datetime:
    if not isinstance(value, str):
        raise ValueError("share_invalid_time")
    stamp = datetime.fromisoformat(value)
    if stamp.utcoffset() != _OFFSET:
        raise ValueError("share_invalid_time")
    return stamp


def ReadShareTrainingTime(metadata: bytes) -> datetime:
    """The model loader retains responsibility for model-specific identities and quality."""
    return _time(_object(metadata).get("trained_at"))


def ReadCalendarMetadata(calendar: bytes) -> Mapping[str, object]:
    meta = _object(calendar).get("meta")
    if not isinstance(meta, dict):
        raise ValueError("share_invalid_calendar")
    return meta


def DecodeShareManifest(contents: bytes) -> ShareManifest:
    """Parse a bounded inventory before using any declared path, then check its exact canonical bytes."""
    value = _object(contents)
    cutoff = _time(value.get("cutoff"))
    rows, meta = value.get("files"), value.get("meta")
    if not isinstance(rows, list) or len(rows) > len(_ALLOWED):
        raise ValueError("share_invalid_inventory")
    entries = []
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError("share_invalid_entry")
        path, digest, size, count = row.get("path"), row.get("sha256"), row.get("bytes"), row.get("rows")
        if (not isinstance(path, str) or path not in _ALLOWED or not IsSha256Text(digest)
                or not IsInteger(size) or not 0 <= size <= ShareSizeLimit(path)
                or not IsInteger(count) or not 0 <= count <= 200_000
                or path.endswith(".json") and (count != 1 or size == 0)):
            raise ValueError("share_invalid_entry")
        entries.append(ManifestEntry(path, digest, size, count, ProjectionDependencies(path)))
    RequireSharePaths(tuple(entry.path for entry in entries))
    download = None
    if any(entry.path in _DOWNLOAD for entry in entries):
        download = _time(value.get("download_cutoff"))
        if download > cutoff or not isinstance(meta, dict):
            raise ValueError("share_invalid_download")
    elif meta is not None or value.get("download_cutoff") is not None:
        raise ValueError("share_unexpected_download")
    group = tuple(entries)
    document = SharedManifestDocument(cutoff, group, meta, download_cutoff=download)
    try:
        if CanonicalJsonBytes(document, ascii_only=False) != contents:
            raise ValueError("share_manifest_mismatch")
    except RecursionError as exc:
        raise ValueError("share_invalid_json") from exc
    return ShareManifest(cutoff, download, group, CanonicalJsonBytes(meta) if meta is not None else None)


__all__ = [
    "COMPANY_FILES", "REFERENCE_FILES", "DecodeShareManifest", "ManifestEntry", "ProjectionDependencies",
    "ReadCalendarMetadata", "ReadShareTrainingTime", "RequireSharePaths", "ShareManifest", "ShareSizeLimit",
    "SharedManifestDocument",
]
