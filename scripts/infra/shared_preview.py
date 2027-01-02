"""Inspect complete, isolated sharing groups without importing or activating a batch."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import stat
from dataclasses import dataclass, field
from datetime import datetime
from itertools import islice
from pathlib import Path
from time import monotonic_ns

from scripts.core.paths import PROJECT_ROOT, ExternalPath
from scripts.core.reporting import EmitReport
from scripts.infra.shared_read import ProbeSharedRead, SharedReadError
from scripts.training.models.model_handoff import ModelHandoffError, ModelInspection, SharedModelPairs, VerifySharedModels
from trader.infra.atomic_files.json import AtomicWriteJson
from trader.infra.clock.shanghai import InShanghaiTime
from trader.infra.regular_file import OpenRegularFileLines, ReadRegularFile
from trader.infra.serialization.canonical import CanonicalJsonBytes
from trader.infra.serialization.shared_manifest import (
    COMPANY_FILES,
    REFERENCE_FILES,
    ManifestEntry,
    ProjectionDependencies,
    SharedManifestDocument,
)
from trader.infra.settings import LoadRuntimeSettings

_MANIFEST = "manifest.json"


class SharedPreviewError(ValueError):
    """A local rejection code, safe to print without the offending path or payload."""


@dataclass(frozen=True, slots=True)
class SharedRow:
    key: tuple[str, ...]
    encoded: bytes = field(repr=False)


@dataclass(frozen=True, slots=True)
class SharedFile(ManifestEntry):
    records: tuple[SharedRow, ...] = field(default=(), repr=False)


@dataclass(frozen=True, slots=True)
class SharedSnapshot:
    cutoff: datetime
    files: tuple[SharedFile, ...]
    models: ModelInspection | None = field(repr=False, compare=False)
    manifest: SharedFile
    manifest_written: bool = field(default=False, compare=False)


@dataclass(frozen=True, slots=True)
class SharedChange:
    path: str
    added: int
    modified: int
    removed: int


def _root(directory: Path) -> Path:
    supplied = directory.expanduser()
    if any(path.is_symlink() for path in (supplied, *supplied.parents)):
        raise SharedPreviewError("shared_path_link")
    root = ExternalPath(supplied, "--shared-root")
    settings = LoadRuntimeSettings(PROJECT_ROOT / "config/runtime.json", offline=True)
    if root is None or any(
        root.is_relative_to(path.resolve()) or path.resolve().is_relative_to(root)
        for path in (PROJECT_ROOT, settings.data_paths.root, settings.runtime_dir)
    ):
        raise SharedPreviewError("isolated_shared_directory_required")
    return root


def _inspect_entry(path: Path, *, directory: bool) -> os.stat_result:
    info = path.lstat()
    valid = stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode) and info.st_nlink == 1
    if path.is_symlink() or not valid:
        raise SharedPreviewError("invalid_shared_entry")
    if not os.access(path, os.R_OK | (os.X_OK if directory else 0)) or os.name == "posix" and (
        info.st_mode & stat.S_IWOTH or not info.st_mode & 0o444 or directory and not info.st_mode & 0o111
    ):
        raise SharedPreviewError("unsafe_shared_permissions")
    return info


def _entries(directory: Path, limit: int) -> set[str]:
    _inspect_entry(directory, directory=True)
    return {entry.name for entry in islice(directory.iterdir(), limit + 1)}


@dataclass(frozen=True, slots=True)
class _FileState:
    path: str
    device: int
    inode: int
    size: int
    mtime_ns: int
    ctime_ns: int


def _inventory(root: Path) -> tuple[_FileState, ...]:
    groups = {"company", "models", "meta"}
    names = _entries(root, len(groups) + 1)
    if names - groups - {_MANIFEST} or not names.intersection(groups):
        raise SharedPreviewError("unexpected_shared_layout")
    paths = [_MANIFEST] if _MANIFEST in names else []
    if "company" in names:
        if _entries(root / "company", len(COMPANY_FILES)) != set(COMPANY_FILES):
            raise SharedPreviewError("incomplete_company_group")
        paths.extend(f"company/{name}" for name in COMPANY_FILES)
    if "meta" in names:
        if _entries(root / "meta", len(REFERENCE_FILES)) != set(REFERENCE_FILES):
            raise SharedPreviewError("incomplete_reference_group")
        paths.extend(f"meta/{name}" for name in REFERENCE_FILES)
    if "models" in names:
        try:
            pairs = SharedModelPairs(root / "models", allow_subset=True)
        except ModelHandoffError as exc:
            raise SharedPreviewError("invalid_shared_model_layout") from exc
        model_paths = tuple(f"models/{pair.as_posix()}/{name}" for pair in pairs for name in ("metadata.json", "model.json"))
        for parent in sorted({parent for name in model_paths for parent in (root / name).parents[:3]}):
            _inspect_entry(parent, directory=True)
        paths.extend(model_paths)
    result: list[_FileState] = []
    for relative in sorted(paths):
        info = _inspect_entry(root / relative, directory=False)
        result.append(_FileState(relative, info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns))
    return tuple(result)


def _json_object(raw: bytes) -> dict[str, object]:
    value: object = json.loads(raw.decode("utf-8"))
    if not isinstance(value, dict) or CanonicalJsonBytes(value, ascii_only=False) != raw:
        raise SharedPreviewError("noncanonical_shared_json")
    return value


def _company_file(path: Path, cutoff: datetime) -> SharedFile:
    from trader.download.infra.company_projection_validation import ValidateCompanyProjectionRow

    digest = hashlib.sha256()
    size = 0
    records: list[SharedRow] = []
    with OpenRegularFileLines(
        path, maximum_bytes=64 * 1024**2, maximum_line_bytes=1024**2, maximum_lines=200_000,
    ) as lines:
        for raw in lines:
            if not raw.endswith(b"\n"):
                raise SharedPreviewError("unterminated_company_row")
            try:
                key = ValidateCompanyProjectionRow(path.name, _json_object(raw[:-1]), cutoff=cutoff)
            except ValueError as exc:
                if exc.args == ("company_observation_after_cutoff",):
                    raise SharedPreviewError("company_observation_after_cutoff") from exc
                raise SharedPreviewError("invalid_company_row") from exc
            if records and key <= records[-1].key:
                raise SharedPreviewError("company_row_order_invalid")
            records.append(SharedRow(key, raw))
            digest.update(raw)
            size += len(raw)
    dependencies = ProjectionDependencies(f"company/{path.name}")
    return SharedFile(f"company/{path.name}", digest.hexdigest(), size, len(records), dependencies, tuple(records))


def _reference_files(
    root: Path, cutoff: datetime, files: list[SharedFile],
) -> dict[str, object]:
    from trader.download.infra.reference_shared_projection import (
        ReferenceManifestMetadata,
        ValidateReferenceProjection,
        ValidateReferenceProjectionRow,
    )

    contents = {name: ReadRegularFile(root / name, maximum_bytes=16 * 1024**2) for name in REFERENCE_FILES}
    try:
        reference = ValidateReferenceProjection(contents, cutoff=cutoff)
        for name, raw in contents.items():
            records = tuple(
                SharedRow(ValidateReferenceProjectionRow(name, _json_object(row), cutoff=cutoff), row)
                for row in raw.splitlines()
            ) if name.endswith(".jsonl") else ()
            dependencies = ProjectionDependencies(f"meta/{name}")
            files.append(SharedFile(
                f"meta/{name}", hashlib.sha256(raw).hexdigest(), len(raw),
                len(records) if name.endswith(".jsonl") else 1, dependencies, records,
            ))
    except (ValueError, OverflowError, RecursionError) as exc:
        raise SharedPreviewError("invalid_shared_reference") from exc
    return ReferenceManifestMetadata(reference)


def _check_company_keys(files: list[SharedFile]) -> None:
    codes = {row.key[0] for item in files if item.path == "company/coverage.jsonl" for row in item.records}
    for item in files:
        present = {
            row.key[0] for row in item.records
            if not (item.path == "company/risks.jsonl" and row.key[0] not in codes
                    and _json_object(row.encoded[:-1])["kind"] == "exclusion")
        }
        if not codes or not present.issubset(codes) or not item.dependencies and present != codes:
            raise SharedPreviewError("inconsistent_company_population")


def _snapshot(root: Path, cutoff: datetime | None, *, build: bool) -> SharedSnapshot:
    inventory = _inventory(root)
    manifest = root / _MANIFEST
    previous = None
    download_cutoff = None
    if any(item.path == _MANIFEST for item in inventory):
        previous = ReadRegularFile(manifest, maximum_bytes=128 * 1024)
        document = _json_object(previous)
        stored = document.get("cutoff")
        if (
            set(document) != {"files", "cutoff", "download_cutoff", "meta"}
            or document["meta"] is not None and not isinstance(document["meta"], dict)
            or not isinstance(stored, str) or not isinstance(document["files"], list)
        ):
            raise SharedPreviewError("invalid_shared_manifest")
        declared = InShanghaiTime(datetime.fromisoformat(stored))
        download_time = document["download_cutoff"]
        if download_time is not None and (not build or cutoff == declared):
            if not isinstance(download_time, str):
                raise SharedPreviewError("invalid_shared_manifest")
            download_cutoff = InShanghaiTime(datetime.fromisoformat(download_time))
            if download_cutoff > declared:
                raise SharedPreviewError("invalid_shared_manifest")
        if not build:
            if cutoff is not None and cutoff != declared:
                raise SharedPreviewError("unexpected_business_cutoff")
            cutoff = declared
    elif not build:
        raise SharedPreviewError("missing_shared_manifest")
    if cutoff is None or cutoff.utcoffset() is None or cutoff.utcoffset() != InShanghaiTime(cutoff).utcoffset():
        raise SharedPreviewError("shanghai_business_cutoff_required")
    files = [_company_file(root / item.path, download_cutoff or cutoff) for item in inventory if item.path.startswith("company/")]
    _check_company_keys(files)
    reference = None
    if any(item.path.startswith("meta/") for item in inventory):
        reference = _reference_files(root / "meta", download_cutoff or cutoff, files)
    models = None
    if any(item.path.startswith("models/") for item in inventory):
        models = VerifySharedModels(root, allow_subset=True)
        sizes = {item.path: item.size for item in inventory}
        for head in models.heads:
            trained_at = head.get("trained_at")
            if not isinstance(trained_at, str) or datetime.fromisoformat(trained_at) > cutoff:
                raise SharedPreviewError("model_after_business_cutoff")
            prefix = f"models/{head['profile']}/{head['strategy']}"
            for stem in ("metadata", "model"):
                name = f"{prefix}/{stem}.json"
                if name not in sizes:
                    raise SharedPreviewError("shared_input_changed")
                files.append(SharedFile(name, str(head[f"{stem}_sha256"]), sizes[name], 1, ProjectionDependencies(name)))
        if 2 * len(models.heads) != sum(item.path.startswith("models/") for item in inventory):
            raise SharedPreviewError("shared_input_changed")
    ordered = tuple(sorted(files, key=lambda item: item.path))
    expected = SharedManifestDocument(cutoff, ordered, reference, download_cutoff=download_cutoff)
    if _inventory(root) != inventory:
        raise SharedPreviewError("shared_input_changed")
    encoded = CanonicalJsonBytes(expected, ascii_only=False)
    changed = encoded != previous
    if changed:
        if not build:
            raise SharedPreviewError("shared_manifest_mismatch")
        for entry in (root, manifest) if previous is not None else (root,):
            if not os.access(entry, os.W_OK) or os.name == "posix" and not entry.stat().st_mode & 0o222:
                raise SharedPreviewError("manifest_write_denied")
        AtomicWriteJson(manifest, expected)
    receipt = SharedFile(_MANIFEST, hashlib.sha256(encoded).hexdigest(), len(encoded), 1, ())
    return SharedSnapshot(cutoff, ordered, models, receipt, changed)


def BuildSharedManifest(shared_root: Path, *, cutoff: datetime) -> SharedSnapshot:
    """Write metadata only for an explicitly selected, fully verified private staging tree."""
    return _snapshot(_root(shared_root), cutoff, build=True)


def ReadSharedSnapshot(shared_root: Path, *, cutoff: datetime | None = None) -> SharedSnapshot:
    """Return captured rows and loaded model evidence after exact manifest verification."""
    return _snapshot(_root(shared_root), cutoff, build=False)


def PreviewSharedChanges(current: SharedSnapshot, previous: SharedSnapshot | None = None) -> tuple[SharedChange, ...]:
    before = {item.path: item for item in previous.files} if previous is not None else {}
    after = {item.path: item for item in current.files}
    changes: list[SharedChange] = []
    for path in sorted(before.keys() | after.keys()):
        old, new = before.get(path), after.get(path)
        if old is None or new is None:
            changes.append(SharedChange(path, new.rows if new else 0, 0, old.rows if old else 0))
        elif old.sha256 != new.sha256:
            if not path.endswith(".jsonl"):
                changes.append(SharedChange(path, 0, 1, 0))
                continue
            left = {record.key: record.encoded for record in old.records}
            right = {record.key: record.encoded for record in new.records}
            changes.append(SharedChange(
                path, len(right.keys() - left.keys()), sum(left[k] != right[k] for k in left.keys() & right.keys()),
                len(left.keys() - right.keys()),
            ))
    return tuple(changes)


def Main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--shared-root", type=Path, required=True, help="Isolated shared directory outside the checkout")
    parser.add_argument("--previous-root", type=Path, help="Optional separately verified batch for comparison")
    parser.add_argument("--cutoff", type=datetime.fromisoformat, help="Business cutoff in Asia/Shanghai with +08:00")
    parser.add_argument("--build-manifest", action="store_true", help="Explicitly create or refresh only manifest.json")
    parser.add_argument("--read-rounds", type=int, help="Measure 1-100 in-memory reads and estimate gzip size")
    args = parser.parse_args()
    if args.build_manifest and args.cutoff is None:
        parser.error("--build-manifest requires --cutoff")
    if args.build_manifest and args.read_rounds is not None:
        parser.error("measurement requires a previously verified manifest")
    if args.read_rounds is not None and not 1 <= args.read_rounds <= 100:
        parser.error("--read-rounds must be between 1 and 100")
    measurements: dict[str, object] = {}
    try:
        started = monotonic_ns()
        previous = None
        if args.previous_root and args.read_rounds is None:
            previous = ReadSharedSnapshot(args.previous_root)
        current = (
            BuildSharedManifest(args.shared_root, cutoff=args.cutoff)
            if args.build_manifest else ReadSharedSnapshot(args.shared_root, cutoff=args.cutoff)
        )
        if args.read_rounds is not None:
            measurements["read_probe"] = ProbeSharedRead(
                args.shared_root.expanduser(), current, started=started, rounds=args.read_rounds,
            )
            if args.previous_root:
                prior_start = monotonic_ns()
                previous = ReadSharedSnapshot(args.previous_root)
                measurements["previous_verification_ms"] = (monotonic_ns() - prior_start) / 1e6
                measurements["previous_manifest_sha256"] = previous.manifest.sha256
        diff_start = monotonic_ns()
        changes = PreviewSharedChanges(current, previous)
        if args.read_rounds is not None:
            measurements["preview_diff_ms"] = (monotonic_ns() - diff_start) / 1e6
    except (SharedPreviewError, ModelHandoffError, SharedReadError) as exc:
        EmitReport({"status": "failed", "summary": {"reason": str(exc)}})
        return 1
    except (OSError, ValueError, OverflowError, RecursionError):
        EmitReport({"status": "failed", "summary": {"reason": "invalid_or_unreadable_shared_input"}})
        return 1
    EmitReport({"status": "passed", "summary": {
        "cutoff": current.cutoff.isoformat(), "files": len(current.files),
        "bytes": sum(item.size for item in current.files), "manifest_written": current.manifest_written,
        "model_pairs": len(current.models.heads) if current.models else 0, "compared": previous is not None,
        **measurements,
        "changes": [
            {"path": item.path, "added": item.added, "modified": item.modified, "removed": item.removed}
            for item in changes
        ],
    }})
    return 0
