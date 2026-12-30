"""The replay sidecar keeps one immutable, bounded copy of both quote cuts."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from trader.infra.serialization import sealing
from trader.recommendation.application.ports.scoring import TomorrowNativeInput
from trader.recommendation.domain.market.epochs import CompanyAdoption
from trader.recommendation.domain.market.models import FeatureSnapshot
from trader.recommendation.infra.persistence import replay_capture
from trader.recommendation.infra.persistence.replay_capture import PrepareCapture, ReadReplayCapture, WriteCapture
from trader.recommendation.infra.persistence.trace_codec import DecodedPayloadBytes, Sha256
from trader.training.application.research_audit import ReplayCapture

_CLOSE = datetime(2026, 12, 22, 15, tzinfo=ZoneInfo("Asia/Shanghai"))
_DAY = _CLOSE.date()
_DISCOVERY = _CLOSE - timedelta(minutes=2)


@pytest.fixture
def capture(application_feature_factory: Callable[[str, datetime], FeatureSnapshot]) -> ReplayCapture:
    code = "600001"
    native = TomorrowNativeInput(
        _DAY, "final_review", "market", "config", _CLOSE,
        (application_feature_factory(code, _DISCOVERY),), (code,),
        (application_feature_factory(code, _CLOSE),), 60, 30,
    )
    adoption = CompanyAdoption("a" * 64, _DISCOVERY - timedelta(hours=1), _DISCOVERY - timedelta(minutes=1))
    return ReplayCapture(
        native, 12, _DISCOVERY, "market:13", adoption, "b" * 64,
        (native.market_features[0].quote,), (native.candidate_features[0].quote,),
    )


def test_capture_is_idempotent_and_never_repairs_a_conflicting_file(tmp_path: Path, capture: ReplayCapture) -> None:
    prepared = PrepareCapture(capture)
    WriteCapture(tmp_path, _DAY, prepared)
    path, = (tmp_path / "replay").iterdir()
    before = path.stat()
    WriteCapture(tmp_path, _DAY, prepared)
    assert path.stat().st_ino == before.st_ino
    restored = ReadReplayCapture(tmp_path, _DAY, prepared.digest)
    assert restored == capture
    assert replay_capture.ReadReplayQuotes(tmp_path, _DAY, prepared.digest) == (
        capture.market_quotes, capture.directed_quotes,
    )
    assert restored.discovery_at.tzinfo == restored.native.evaluated_at.tzinfo == ZoneInfo("Asia/Shanghai")
    path.write_bytes(b"wrong capture")
    with pytest.raises(ValueError, match="digest_mismatch"):
        replay_capture.ReadReplayQuotes(tmp_path, _DAY, prepared.digest)
    with pytest.raises(ValueError, match="digest_mismatch"):
        WriteCapture(tmp_path, _DAY, prepared)
    assert path.read_bytes() == b"wrong capture"


@pytest.mark.parametrize("limit", ("_MAX_FILES", "_MAX_TOTAL_BYTES", "_MAX_DAY_BYTES", "_MAX_COMPRESSED_BYTES"))
def test_capture_limits_include_orphans_and_new_file(
    tmp_path: Path, capture: ReplayCapture, limit: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    prepared = PrepareCapture(capture)
    directory = tmp_path / "replay"
    directory.mkdir()
    orphan = directory / f"{_DAY}-orphan"
    orphan.write_bytes(b"x")
    capacity = 1 if limit == "_MAX_FILES" else len(prepared.payload) - int(limit == "_MAX_COMPRESSED_BYTES")
    monkeypatch.setattr(replay_capture, limit, capacity)
    with pytest.raises(ValueError, match="capacity"):
        WriteCapture(tmp_path, _DAY, prepared)
    assert tuple(directory.iterdir()) == (orphan,)


@pytest.mark.parametrize("link", ("ancestor", "directory", "file", "dangling"))
def test_capture_refuses_symlinks_for_reads_and_writes(tmp_path: Path, capture: ReplayCapture, link: str) -> None:
    prepared = PrepareCapture(capture)
    real = tmp_path / "real"
    root = real / "profile"
    root.mkdir(parents=True)
    directory = root / "replay"
    target = tmp_path / "target"
    target.write_bytes(prepared.payload)
    try:
        if link == "ancestor":
            shortcut = tmp_path / "shortcut"
            shortcut.symlink_to(real, target_is_directory=True)
            root = shortcut / "profile"
        elif link == "directory":
            directory.symlink_to(tmp_path, target_is_directory=True)
        else:
            directory.mkdir()
            path = directory / f"{_DAY}-{prepared.digest}.bin"
            path.symlink_to(target if link == "file" else tmp_path / "absent")
    except OSError as exc:
        pytest.skip(f"symlinks unavailable: {exc.errno}")
    with pytest.raises(ValueError, match="unsafe_replay"):
        WriteCapture(root, _DAY, prepared)
    with pytest.raises(ValueError, match="unsafe_replay"):
        ReadReplayCapture(root, _DAY, prepared.digest)
    assert target.read_bytes() == prepared.payload


@pytest.mark.parametrize("failure", ("sync", "concurrent"))
def test_capture_cleans_temporary_file_and_preserves_winner(
    tmp_path: Path, capture: ReplayCapture, failure: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    prepared = PrepareCapture(capture)
    directory = tmp_path / "replay"
    directory.mkdir()
    winner = directory / f"{_DAY}-{prepared.digest}.bin"

    def fail_sync(descriptor: int) -> None:
        raise OSError("sync interrupted")

    def concurrent_link(source: Path, destination: Path) -> None:
        assert source.name.startswith(f"{_DAY}-")
        assert source.read_bytes() == prepared.payload
        destination.write_bytes(b"first")
        raise FileExistsError("already linked")

    if failure == "sync":
        monkeypatch.setattr(sealing.os, "fsync", fail_sync)
    else:
        monkeypatch.setattr(sealing.os, "link", concurrent_link)
    with pytest.raises(OSError):
        WriteCapture(tmp_path, _DAY, prepared)
    assert tuple(directory.iterdir()) == ((winner,) if failure == "concurrent" else ())
    if failure == "concurrent":
        assert winner.read_bytes() == b"first"


def test_capture_checks_discovery_adoption_and_trade_date(tmp_path: Path, capture: ReplayCapture) -> None:
    assert capture.company is not None
    for invalid in (
        replace(capture, discovery_at=_DISCOVERY.replace(tzinfo=None)),
        replace(capture, discovery_at=_DISCOVERY - timedelta(days=1)),
        replace(capture, discovery_at=_DISCOVERY - timedelta(seconds=1)),
        replace(capture, discovery_at=_CLOSE + timedelta(seconds=1)),
        replace(capture, company=replace(capture.company, adopted_at=_CLOSE)),
        replace(capture, company=replace(capture.company, observed_at=_DISCOVERY)),
    ):
        with pytest.raises(ValueError, match="time_mismatch"):
            PrepareCapture(invalid)
    with pytest.raises(ValueError, match="time_mismatch"):
        WriteCapture(tmp_path, _DAY + timedelta(days=1), PrepareCapture(capture))
    assert not (tmp_path / "replay").exists()


def test_reader_rejects_duplicate_keys_even_with_matching_digest(tmp_path: Path, capture: ReplayCapture) -> None:
    prepared = PrepareCapture(capture)
    original = DecodedPayloadBytes(prepared.payload, maximum_bytes=1024**2)
    altered = b'{"sequence":11,' + original[1:]
    digest = Sha256(altered)
    directory = tmp_path / "replay"
    directory.mkdir()
    (directory / f"{_DAY}-{digest}.bin").write_bytes(altered)
    with pytest.raises(ValueError, match="invalid_replay_header"):
        ReadReplayCapture(tmp_path, _DAY, digest)
