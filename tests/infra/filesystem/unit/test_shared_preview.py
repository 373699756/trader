"""Only complete isolated sharing groups can produce or satisfy a preview manifest."""

from __future__ import annotations

import json
import os
import sys
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from shutil import copytree
from zoneinfo import ZoneInfo

import pytest

from scripts.core.paths import PROJECT_ROOT
from scripts.infra.shared_preview import (
    BuildSharedManifest,
    Main,
    PreviewSharedChanges,
    ReadSharedSnapshot,
    SharedChange,
    SharedPreviewError,
)
from scripts.infra.shared_read import ProbeSharedRead, SharedReadError
from scripts.training.models.model_handoff import ModelHandoffError, VerifySharedModels
from tests.helpers.shared.configuration import SQLitePolicyFixture
from tests.helpers.shared.reference_fixtures import PreparedFixture
from trader.download.infra.reference_index import SQLiteReferenceIndex
from trader.download.infra.reference_shared_projection import ReadReferenceProjection
from trader.infra.serialization.canonical import CanonicalJsonBytes, ContentHash
from trader.infra.share_files import ReadSharePair

_CUTOFF = datetime(2027, 1, 4, 9, tzinfo=ZoneInfo("Asia/Shanghai"))


def _line(value: object) -> bytes:
    return CanonicalJsonBytes(value, ascii_only=False) + b"\n"


def _company(root: Path, *, ratio: float = 2.5) -> Path:
    folder = root / "company"
    folder.mkdir(parents=True)
    base = {"code": "600001", "state": "unavailable", "reasons": []}
    window = {"state": "partial", "reasons": [], "checked_at": _CUTOFF, "end": "2027-06-30"}
    (folder / "coverage.jsonl").write_bytes(_line({
        "code": base["code"], "announcement": {**window, "start": "2026-12-01"}, "unlock": window,
        "publication": {
            "sha256": "a" * 64, "extraction_sha256": "b" * 64, "published_at": _CUTOFF, "include_positives": True,
        },
        "published_at": _CUTOFF, "pending_document_count": 0, "reviews": [], "links": [],
    }))
    (folder / "financial.jsonl").write_bytes(_line({
        **base, "reports": [], "formal_published_at": None, "d25_state": "unavailable",
    }))
    (folder / "pledge.jsonl").write_bytes(_line({
        **base, "day": None, "ratio_pct": None, "denominator": None, "proof_sha256": [],
    }))
    (folder / "risks.jsonl").write_bytes(b"")
    (folder / "unlock.jsonl").write_bytes(_line({
        "code": base["code"], "day": "2027-04-09", "ratio_pct": ratio, "proof_sha256": [],
    }))
    return root


def test_preview_accepts_only_permanent_exclusions_outside_company_coverage(tmp_path: Path) -> None:
    root = _company(tmp_path)
    risks = root / "company/risks.jsonl"
    risks.write_bytes(_line({
        "kind": "exclusion", "code": "600002", "reason": "manual_blacklist", "source": "strategy_config",
        "effective_at": _CUTOFF, "source_key": "manual", "evidence_sha256": "a" * 64,
        "event_key": ContentHash(("exclusion", 1, 1, "manual")),
    }))
    BuildSharedManifest(root, cutoff=_CUTOFF)
    unlock = root / "company/unlock.jsonl"
    unlock.write_bytes(unlock.read_bytes().replace(b"600001", b"600002"))
    with pytest.raises(SharedPreviewError, match="inconsistent_company_population"):
        BuildSharedManifest(root, cutoff=_CUTOFF)
    unlock.write_bytes(b"")
    risks.write_bytes(_line({
        "kind": "risk", "code": "600002", "event_id": "warning", "type": "regulatory_warning",
        "subject": "issuer", "level": 1, "status": "active", "evidence_ids": ["proof"],
        "first_disclosed_at": _CUTOFF, "last_disclosed_at": _CUTOFF, "effective_at": _CUTOFF,
        "expires_at": None, "resolved_at": None, "reduction": None, "case_id": None, "confirmed_at": None,
        "event_key": ContentHash(("risk", "warning")),
    }))
    with pytest.raises(SharedPreviewError, match="inconsistent_company_population"):
        BuildSharedManifest(root, cutoff=_CUTOFF)


def test_single_model_preview_loads_and_probes_without_an_existing_manifest(tmp_path: Path) -> None:
    from tests.helpers.training.tomorrow_probability import TomorrowV3ModelFixture
    from trader.training.infra.tomorrow.probability_model import PublishTomorrowProbabilityModel

    source = tmp_path / "source"
    root = tmp_path / "share"
    PublishTomorrowProbabilityModel(source, TomorrowV3ModelFixture(PROJECT_ROOT))
    pair = copytree(source / "v3/tomorrow", root / "models/v3/tomorrow")
    expected = tuple((pair / name).read_bytes() for name in ("model.json", "metadata.json"))
    assert not (root / "manifest.json").exists()
    built = BuildSharedManifest(root, cutoff=_CUTOFF)
    assert built.models and len(built.models.heads) == 1 and built.models.heads[0]["probe"]
    assert ReadSharePair(root, "v3", "tomorrow") == expected
    assert ReadSharedSnapshot(root) == built
    with pytest.raises(ModelHandoffError, match="invalid_shared_model_layout"):
        VerifySharedModels(root)
    manifest = root / "manifest.json"
    document = json.loads(manifest.read_bytes())
    assert document["download_cutoff"] is None
    document["download_cutoff"] = document["cutoff"]
    manifest.write_bytes(CanonicalJsonBytes(document, ascii_only=False))
    with pytest.raises(SharedPreviewError, match="shared_manifest_mismatch"):
        ReadSharedSnapshot(root)
    (pair / "metadata.json").unlink()
    with pytest.raises(SharedPreviewError, match="invalid_shared_model_layout"):
        BuildSharedManifest(root, cutoff=_CUTOFF)


def test_preview_binds_reference_metadata_and_revalidates_the_completed_group(tmp_path: Path) -> None:
    root = _company(tmp_path / "shared")
    source = tmp_path / "reference.sqlite3"
    policy = SQLitePolicyFixture()
    reference = PreparedFixture(_CUTOFF - timedelta(minutes=10))
    security = replace(reference.official_universe[0], source_version="exchange_security_master")
    reference = replace(reference, official_universe=(security,))
    SQLiteReferenceIndex(source, sqlite_policy=policy).publish(
        reference, reference.st_evidence, completion_clock=lambda: _CUTOFF,
    )
    projection = ReadReferenceProjection(source, cutoff=_CUTOFF, sqlite_policy=policy, cancel_requested=lambda: False)
    folder = root / "meta"
    folder.mkdir()
    for item in projection.files:
        (folder / item.name).write_bytes(item.contents)
    built = BuildSharedManifest(root, cutoff=_CUTOFF)
    assert len(built.files) == 9 and PreviewSharedChanges(ReadSharedSnapshot(root), built) == ()
    manifest = root / "manifest.json"
    document = json.loads(manifest.read_bytes())
    assert document["meta"]["publication"] == reference.identity
    assert not document["meta"]["industry_included"]
    dependencies = {item["path"]: item["dependencies"] for item in document["files"]}
    assert dependencies["meta/industry.jsonl"] == dependencies["meta/st.jsonl"] == ["meta/securities.jsonl"]
    document["meta"]["securities"] += 1
    manifest.write_bytes(CanonicalJsonBytes(document, ascii_only=False))
    with pytest.raises(SharedPreviewError, match="shared_manifest_mismatch"):
        ReadSharedSnapshot(root)
    status = folder / "st.jsonl"
    status.write_bytes(status.read_bytes().replace(b'"clear"', b'"unknown"'))
    with pytest.raises(SharedPreviewError, match="invalid_shared_reference"):
        BuildSharedManifest(root, cutoff=_CUTOFF)


def test_preview_counts_by_business_key_and_never_rewrites_identical_manifest(tmp_path: Path) -> None:
    current = _company(tmp_path / "current")
    manifest = current / "manifest.json"
    with pytest.raises(SharedPreviewError, match="missing_shared_manifest"):
        ReadSharedSnapshot(current)
    assert not manifest.exists()
    first = BuildSharedManifest(current, cutoff=_CUTOFF)
    assert first.manifest_written
    stamp = manifest.stat()
    repeated = BuildSharedManifest(current, cutoff=_CUTOFF)
    assert not repeated.manifest_written and repeated == first
    assert manifest.stat().st_mtime_ns == stamp.st_mtime_ns and manifest.stat().st_ino == stamp.st_ino
    assert not PreviewSharedChanges(ReadSharedSnapshot(current), first)
    newer = BuildSharedManifest(_company(tmp_path / "newer", ratio=2.75), cutoff=_CUTOFF)
    assert PreviewSharedChanges(newer, first) == (SharedChange("company/unlock.jsonl", 0, 1, 0),)
    (current / "company/unlock.jsonl").write_bytes(b"")
    with pytest.raises(SharedPreviewError, match="shared_manifest_mismatch"):
        ReadSharedSnapshot(current)
    empty = BuildSharedManifest(current, cutoff=_CUTOFF)
    assert PreviewSharedChanges(empty, first) == (SharedChange("company/unlock.jsonl", 0, 0, 1),)


def test_read_probe_verifies_rows_in_memory_and_estimates_gzip_without_mutating_sources(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    first = _company(tmp_path / "first")
    changed = _company(tmp_path / "changed", ratio=3.5)
    for root in (first, changed):
        BuildSharedManifest(root, cutoff=_CUTOFF)
    for index, (source, difference) in enumerate(((first, 5), (first, 0), (changed, 1))):
        original = ReadSharedSnapshot(source)
        command = ["preview", "--shared-root", str(source), "--read-rounds", "2"]
        if index:
            command.extend(("--previous-root", str(first)))
        monkeypatch.setattr(sys, "argv", command)
        assert Main() == 0
        output = capsys.readouterr()
        assert str(tmp_path) not in output.out + output.err
        summary = json.loads(output.out)["summary"]
        assert len(summary["changes"]) == difference and not summary["manifest_written"]
        assert ("previous_verification_ms" in summary) == bool(index)
        probe = summary["read_probe"]
        assert probe["business_gzip_bytes"] > 0 and probe["manifest_gzip_bytes"] > 0
        assert probe["indexed_rows"] == 4 and probe["in_memory_jsonl_hash_rounds"]["sample_count"] == 2
        assert probe["manifest_sha256"] == original.manifest.sha256 and ReadSharedSnapshot(source) == original


def test_read_probe_rejects_source_changes_between_preview_and_gzip(tmp_path: Path) -> None:
    root = _company(tmp_path / "shared")
    snapshot = BuildSharedManifest(root, cutoff=_CUTOFF)
    item = root / "company/unlock.jsonl"
    item.write_bytes(item.read_bytes().replace(b"2.5", b"2.6"))
    with pytest.raises(SharedReadError, match="read_content_mismatch"):
        ProbeSharedRead(root, snapshot, started=0, rounds=1)


@pytest.mark.parametrize("field,value", [
    ("rows", True), ("bytes", 123), ("path", "../private"), ("dependencies", ["unexpected"]), ("sha256", "a" * 64),
])
def test_reader_recomputes_the_manifest_including_path_and_dependencies(
    tmp_path: Path, field: str, value: object,
) -> None:
    root = _company(tmp_path)
    BuildSharedManifest(root, cutoff=_CUTOFF)
    manifest = root / "manifest.json"
    document = json.loads(manifest.read_bytes())
    document["files"][0][field] = value
    damaged = CanonicalJsonBytes(document, ascii_only=False)
    manifest.write_bytes(damaged)
    with pytest.raises(SharedPreviewError, match="shared_manifest_mismatch"):
        ReadSharedSnapshot(root)
    assert manifest.read_bytes() == damaged


@pytest.mark.parametrize("bad", ["extra", "missing", "link", "hardlink", "fields", "duplicate", "meta", "reference"])
def test_no_manifest_or_sensitive_output_for_bad_material(
    tmp_path: Path, bad: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    root = _company(tmp_path / "shared")
    item = root / "company/risks.jsonl"
    unexpected = "DO_NOT_ECHO"
    if bad == "extra":
        (root / unexpected).write_text("raw", encoding="utf-8")
    elif bad == "missing":
        item.rename(tmp_path / "absent")
    elif bad in {"link", "hardlink"}:
        other = item.rename(tmp_path / "outside")
        if bad == "link":
            item.symlink_to(other)
        else:
            item.hardlink_to(other)
    elif bad == "fields":
        item.write_bytes(_line({"code": "600001", "extra": unexpected}))
    elif bad == "duplicate":
        coverage = root / "company/coverage.jsonl"
        coverage.write_bytes(coverage.read_bytes() * 2)
    else:
        (root / bad).mkdir()
    monkeypatch.setattr(sys, "argv", [
        "preview", "--shared-root", str(root), "--build-manifest", "--cutoff", _CUTOFF.isoformat(),
    ])
    assert Main() == 1
    output = capsys.readouterr()
    assert unexpected not in output.out + output.err and str(tmp_path) not in output.out + output.err
    assert not (root / "manifest.json").exists()


def test_preview_rejects_wrong_or_early_cutoff_but_allows_future_event_days(tmp_path: Path) -> None:
    root = _company(tmp_path)
    with pytest.raises(SharedPreviewError, match="company_observation_after_cutoff"):
        BuildSharedManifest(root, cutoff=_CUTOFF - timedelta(seconds=1))
    assert not (root / "manifest.json").exists()
    BuildSharedManifest(root, cutoff=_CUTOFF)
    with pytest.raises(SharedPreviewError, match="unexpected_business_cutoff"):
        ReadSharedSnapshot(root, cutoff=_CUTOFF + timedelta(seconds=1))


@pytest.mark.skipif(os.name != "posix", reason="POSIX access bits")
def test_read_only_snapshot_and_untrusted_write_permissions(tmp_path: Path) -> None:
    root = _company(tmp_path / "shared")
    BuildSharedManifest(root, cutoff=_CUTOFF)
    manifest = root / "manifest.json"
    manifest.chmod(0o400)
    assert ReadSharedSnapshot(root).cutoff == _CUTOFF
    with pytest.raises(SharedPreviewError, match="manifest_write_denied"):
        BuildSharedManifest(root, cutoff=_CUTOFF + timedelta(seconds=1))
    manifest.chmod(0o666)
    with pytest.raises(SharedPreviewError, match="unsafe_shared_permissions"):
        ReadSharedSnapshot(root)
