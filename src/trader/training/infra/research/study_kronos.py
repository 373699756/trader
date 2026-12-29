"""Read only independently pinned, pre-exported CPU encoders and local measurements."""

from __future__ import annotations

import hashlib
import json
from bisect import bisect_right
from datetime import date
from io import BytesIO
from typing import cast

from trader.infra.regular_file import OpenRegularFile, ReadRegularFile
from trader.training.application.research_commands import KronosEvidence, KronosRequest
from trader.training.domain.evaluation.study_schedule import KRONOS_FEATURE_LIMIT, TCN_BATCH_ROWS
from trader.training.infra.research.study_algorithms import (
    Check,
    Features,
    FrozenKronosMini,
    StudyAlgorithmUnavailableError,
)


def _unique_fields(pairs: list[tuple[str, object]]) -> dict[str, object]:
    row = dict(pairs)
    if len(row) != len(pairs):
        raise ValueError("kronos_duplicate_field")
    return row


def _read_probe(request: KronosRequest) -> KronosEvidence:
    try:
        raw = ReadRegularFile(request.probe, maximum_bytes=4096)
        if hashlib.sha256(raw).hexdigest() != request.probe_sha256:
            raise ValueError("kronos_probe_mismatch")
        row = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_fields)
        if (
            not isinstance(row, dict) or set(row) != {
                "encoder_sha256", "cutoff", "device", "threads", "batch_rows", "cpu_seconds", "peak_rss_bytes", "disk_bytes",
            }
            or row["encoder_sha256"] != request.encoder_sha256 or row["cutoff"] != request.cutoff.isoformat()
            or row["device"] != "cpu" or type(row["threads"]) is not int or row["threads"] != 1
            or type(row["batch_rows"]) is not int or row["batch_rows"] != TCN_BATCH_ROWS
        ):
            raise ValueError("kronos_probe_invalid")
        return KronosEvidence(
            request.encoder_sha256, request.cutoff, request.probe_sha256,
            row["cpu_seconds"], row["peak_rss_bytes"], row["disk_bytes"],
        )
    except (OSError, ValueError, OverflowError, RecursionError) as exc:
        raise StudyAlgorithmUnavailableError("kronos_resources_unverified") from exc


class LocalKronosMini:
    """Validate the probe at registration. Open weights only inside the candidate's reservation."""

    def __init__(self, request: KronosRequest) -> None:
        self._path = request.encoder
        self.evidence = _read_probe(request)
        # All folds, industries and strategy heads in one study share the same pinned encoder.
        self._width: int | None = None

    def load(self, calendar: tuple[date, ...], first_fit: date, check: Check) -> FrozenKronosMini:
        check()
        evidence = self.evidence
        if evidence.cutoff >= first_fit:
            raise StudyAlgorithmUnavailableError("kronos_cutoff_unverified")
        try:
            with OpenRegularFile(self._path, maximum_bytes=evidence.disk_bytes, check=check) as stream:
                raw = stream.read()
        except InterruptedError:
            raise
        except FileNotFoundError as exc:
            raise StudyAlgorithmUnavailableError("kronos_artifact_missing") from exc
        except (OSError, ValueError) as exc:
            raise StudyAlgorithmUnavailableError("kronos_artifact_untrusted") from exc
        digest = hashlib.sha256(raw).hexdigest()
        if len(raw) != evidence.disk_bytes or digest != evidence.encoder_sha256:
            raise StudyAlgorithmUnavailableError("kronos_artifact_untrusted")
        check()
        try:
            import torch
        except (ImportError, OSError) as exc:
            raise StudyAlgorithmUnavailableError("study_runtime_unavailable") from exc
        try:
            # Never reopen the path for deserialization. The pin covers both tokenizer and encoder.
            module = torch.jit.load(BytesIO(raw), map_location="cpu")
            for parameter in module.parameters():
                parameter.requires_grad_(False)
            frozen = torch.jit.freeze(module.eval())
        except (OSError, ValueError, TypeError, RuntimeError, torch.jit.Error) as exc:
            raise StudyAlgorithmUnavailableError("kronos_encoder_invalid") from exc
        check()

        def encode(history: Features) -> Features:
            try:
                with torch.inference_mode():
                    result = frozen(torch.from_numpy(history))
            except (ValueError, TypeError, RuntimeError, torch.jit.Error) as exc:
                raise StudyAlgorithmUnavailableError("kronos_encoder_invalid") from exc
            if (
                not isinstance(result, torch.Tensor) or result.device.type != "cpu" or result.dtype != torch.float32
                or result.layout != torch.strided or result.is_nested
            ):
                raise StudyAlgorithmUnavailableError("kronos_features_invalid")
            try:
                encoded = cast(Features, result.numpy())
            except (TypeError, ValueError, RuntimeError) as exc:
                raise StudyAlgorithmUnavailableError("kronos_features_invalid") from exc
            if encoded.ndim != 2 or len(encoded) != len(history) or not 1 <= encoded.shape[1] <= KRONOS_FEATURE_LIMIT:
                raise StudyAlgorithmUnavailableError("kronos_features_invalid")
            if self._width is None:
                self._width = encoded.shape[1]
            elif self._width != encoded.shape[1]:
                raise StudyAlgorithmUnavailableError("kronos_width_changed")
            return encoded

        # A non-trading cutoff belongs to the preceding session. Dates before the archive map to -1.
        return FrozenKronosMini(encode, digest, evidence, bisect_right(calendar, evidence.cutoff) - 1)
