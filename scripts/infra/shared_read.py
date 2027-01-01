"""Measure an isolated reader with one pass over validated business inputs per in-memory round."""

from __future__ import annotations

import gzip
import hashlib
import os
import sys
from pathlib import Path
from time import monotonic_ns, process_time_ns
from typing import TYPE_CHECKING

from scripts.core.paths import PROJECT_ROOT
from scripts.core.reporting import SummarizeLatencyMs
from trader.infra.disk_probe import DiskProbe
from trader.infra.process_memory import ReadProcessPeakRssBytes
from trader.infra.regular_file import ReadRegularFile
from trader.infra.serialization.canonical import CanonicalJsonBytes

if TYPE_CHECKING:
    from scripts.infra.shared_preview import SharedSnapshot


class SharedReadError(ValueError):
    """A stable failure category without input paths or payloads."""


def _elapsed(started: int) -> float:
    return round((monotonic_ns() - started) / 1e6, 6)


def _model_digest(snapshot: SharedSnapshot) -> str | None:
    if snapshot.models is None:
        return None
    return hashlib.sha256(CanonicalJsonBytes(snapshot.models.heads, ascii_only=False)).hexdigest()


def _fingerprint() -> str:
    digest = hashlib.sha256()
    for relative in (
        "scripts/infra/shared_preview.py", "scripts/infra/shared_read.py",
        "scripts/training/models/model_baseline.py", "scripts/training/models/model_handoff.py",
        "config/performance.json", "config/strategy.json", "config/training.json",
    ):
        digest.update(hashlib.sha256(ReadRegularFile(PROJECT_ROOT / relative, maximum_bytes=1024**2)).digest())
    return digest.hexdigest()


def _resources() -> dict[str, object]:
    result: dict[str, object] = {
        "process_cpu_ms": round(process_time_ns() / 1e6, 3),
        "process_peak_rss_bytes": ReadProcessPeakRssBytes(),
    }
    if sys.platform.startswith("linux"):
        import resource

        children = resource.getrusage(resource.RUSAGE_CHILDREN)
        result["children_cpu_ms"] = round((children.ru_utime + children.ru_stime) * 1000, 3)
        result["largest_child_peak_rss_bytes"] = children.ru_maxrss * 1024
        # Linux /proc/self/io includes children for which this process has waited.
        try:
            counters = dict(line.split(": ") for line in Path("/proc/self/io").read_text(encoding="ascii").splitlines())
            for key in ("read_bytes", "write_bytes"):
                result["process_with_waited_children_" + key] = int(counters[key])
        except (OSError, ValueError, KeyError):
            result["io_counters_unavailable"] = True
    return result


def ProbeSharedRead(root: Path, snapshot: SharedSnapshot, *, started: int, rounds: int) -> dict[str, object]:
    """Preload verified JSONL rows by key, then visit every row in memory in each measured pass."""
    verify_ms = _elapsed(started)
    indexing = monotonic_ns()
    rows = {(item.path, row.key): row.encoded for item in snapshot.files for row in item.records}
    keys = tuple(rows)
    index_ms = _elapsed(indexing)
    if len(keys) != sum(item.rows for item in snapshot.files if item.path.endswith(".jsonl")):
        raise SharedReadError("read_index_count_mismatch")
    times: list[float] = []
    checksum = None
    for _ in range(rounds):
        begin = monotonic_ns()
        digest = hashlib.sha256()
        for key in keys:
            digest.update(rows[key])
        current = digest.hexdigest()
        times.append(_elapsed(begin))
        if checksum is not None and checksum != current:
            raise SharedReadError("memory_round_mismatch")
        checksum = current
    resources = _resources()
    business_gzip = manifest_gzip = 0
    estimate = monotonic_ns()
    for item in (*snapshot.files, snapshot.manifest):
        path = root / item.path
        if any(parent.is_symlink() for parent in path.parents) or path.lstat().st_nlink != 1:
            raise SharedReadError("unsafe_read_path")
        raw = ReadRegularFile(path, maximum_bytes=max(1, item.size))
        if len(raw) != item.size or hashlib.sha256(raw).hexdigest() != item.sha256:
            raise SharedReadError("read_content_mismatch")
        size = len(gzip.compress(raw, compresslevel=6, mtime=0))
        if item is snapshot.manifest:
            manifest_gzip = size
        else:
            business_gzip += size
    gzip_ms = _elapsed(estimate)
    return {
        "scope": "isolated_local_reader", "disk_kind": DiskProbe().inspect(root).kind,
        "cache_state": "uncontrolled", "production_activation": False,
        "manifest_bytes": snapshot.manifest.size, "business_gzip_bytes": business_gzip,
        "manifest_gzip_bytes": manifest_gzip, "gzip_estimate_ms": gzip_ms,
        "worker_pid": os.getpid(), "manifest_sha256": snapshot.manifest.sha256,
        "tools_and_config_sha256": _fingerprint(),
        "model_worker_pid": snapshot.models.worker_pid if snapshot.models else None,
        "model_evidence_sha256": _model_digest(snapshot), "verification_with_model_probe_ms": verify_ms,
        "jsonl_index_ms": index_ms, "indexed_rows": len(keys),
        "indexed_bytes": sum(map(len, rows.values())), "rows_sha256": checksum,
        "in_memory_jsonl_hash_rounds": SummarizeLatencyMs(times, precision=6),
        "resources_before_gzip": resources,
    }
