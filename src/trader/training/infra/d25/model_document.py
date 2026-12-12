"""Read and seal the two files belonging to one D25 probability model."""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from itertools import islice
from pathlib import Path

from trader.infra.regular_file import ReadRegularFile
from trader.infra.serialization.canonical import CanonicalJsonText, ContentHash
from trader.infra.serialization.fields import IsSha256Text
from trader.training.infra.d25.model_fields import ParseD25ModelFields

_MAXIMUM_MODEL_BYTES = 160 * 1024**2
_MAXIMUM_METADATA_BYTES = 32 * 1024**2


@dataclass(frozen=True, slots=True)
class D25ModelDocuments:
    metadata: str
    model: str | None

    def decode_metadata(self, keys: set[str]) -> tuple[Mapping[str, object], str, str]:
        """Check the published metadata without opening a numerical model."""
        document = ParseD25ModelFields(json.loads(self.metadata), keys | {"model_hash", "metadata_hash"})
        body = dict(document)
        metadata_hash = body.pop("metadata_hash")
        model_hash = body["model_hash"]
        if not IsSha256Text(metadata_hash) or not IsSha256Text(model_hash) or ContentHash(body) != metadata_hash:
            raise ValueError("d25_probability_metadata_hash_mismatch")
        return document, model_hash, metadata_hash

    def decode_models(self, metadata: Mapping[str, object]) -> list[object]:
        if self.model is None:
            raise ValueError("d25_probability_model_missing")
        model = ParseD25ModelFields(json.loads(self.model), {"models"})
        body = {key: value for key, value in metadata.items() if key not in {"metadata_hash", "model_hash"}}
        if ContentHash((body, model)) != metadata["model_hash"]:
            raise ValueError("d25_probability_model_hash_mismatch")
        models = model["models"]
        if not isinstance(models, list) or not models:
            raise ValueError("d25_probability_models_missing")
        return models


def EncodeD25ModelDocuments(
    metadata: Mapping[str, object], models: tuple[tuple[str, dict[str, object]], ...],
) -> D25ModelDocuments:
    model = {"models": models}
    body = {**metadata, "model_hash": ContentHash((metadata, model))}
    metadata_text = CanonicalJsonText({**body, "metadata_hash": ContentHash(body)})
    model_text = CanonicalJsonText(model)
    if len(model_text) > _MAXIMUM_MODEL_BYTES or len(metadata_text) > _MAXIMUM_METADATA_BYTES:
        raise ValueError("d25_probability_artifact_too_large")
    return D25ModelDocuments(metadata_text, model_text)


def ReadD25ModelDocuments(directory: Path, *, include_model: bool) -> D25ModelDocuments:
    """Copy one publication under its lock and decode it after releasing the lock."""
    if directory.is_symlink():
        raise ValueError("d25_model_directory_invalid")
    files = tuple(islice(directory.iterdir(), 3))
    names = {path.name for path in files}
    expected = {"model.json", "metadata.json"}
    if names < expected:
        raise FileNotFoundError("d25_model_fixed_files_missing")
    if names != expected or any(path.is_symlink() or not path.is_file() for path in files):
        raise ValueError("d25_model_fixed_files_invalid")
    metadata = ReadRegularFile(directory / "metadata.json", maximum_bytes=_MAXIMUM_METADATA_BYTES)
    model = ReadRegularFile(directory / "model.json", maximum_bytes=_MAXIMUM_MODEL_BYTES) if include_model else None
    return D25ModelDocuments(metadata.decode("utf-8"), model.decode("utf-8") if model is not None else None)
