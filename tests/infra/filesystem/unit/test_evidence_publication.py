import os
from pathlib import Path
from typing import BinaryIO

import pytest

from trader.infra.serialization.sealing import PublishImmutable, PublishImmutableFile, ReplaceFile


def test_interrupted_binary_write_cannot_publish_partial_bytes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    open_descriptor = os.fdopen

    def short_open(descriptor: int, mode: str, *, encoding: None) -> BinaryIO:
        assert mode == "wb"
        stream = open_descriptor(descriptor, "wb", encoding=encoding)
        write = stream.write
        monkeypatch.setattr(stream, "write", lambda data: write(data[:-1]))
        return stream

    target = tmp_path / "day-report.bin"
    with pytest.raises(ValueError, match="prefix"):
        PublishImmutable(target, b"payload", temporary_prefix="../")
    monkeypatch.setattr(os, "fdopen", short_open)
    with pytest.raises(OSError, match="short write"):
        PublishImmutable(target, b"payload", temporary_prefix="day-")
    assert not tuple(tmp_path.iterdir())


def test_publish_immutable_creates_then_refuses_to_overwrite(tmp_path: Path) -> None:
    target = tmp_path / "nested" / "report.json"

    assert PublishImmutable(target, '{"a":1}') is True
    assert target.read_text(encoding="utf-8") == '{"a":1}'

    assert PublishImmutable(target, '{"a":2}') is False
    assert target.read_text(encoding="utf-8") == '{"a":1}'


def test_publish_immutable_leaves_no_temporary_files(tmp_path: Path) -> None:
    target = tmp_path / "report.json"

    PublishImmutable(target, "first")
    PublishImmutable(target, "second")

    assert [entry.name for entry in tmp_path.iterdir()] == ["report.json"]


def test_publish_immutable_file_copies_once(tmp_path: Path) -> None:
    source = tmp_path / "source.bin"
    source.write_bytes(b"payload")
    target = tmp_path / "copies" / "copy.bin"

    assert PublishImmutableFile(target, source) is True
    assert target.read_bytes() == b"payload"

    assert PublishImmutableFile(target, source) is False
    assert target.read_bytes() == b"payload"


def test_replace_file_overwrites_and_keeps_directory_clean(tmp_path: Path) -> None:
    target = tmp_path / "runtime.json"

    ReplaceFile(target, "first")
    ReplaceFile(target, "second")

    assert target.read_text(encoding="utf-8") == "second"
    assert [entry.name for entry in tmp_path.iterdir()] == ["runtime.json"]
