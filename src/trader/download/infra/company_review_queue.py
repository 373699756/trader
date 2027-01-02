"""Local evidence requests. Only security identifiers and observation times can cross this boundary."""

from __future__ import annotations

import json
import logging
import threading
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

from trader.download.domain.company_evidence import EvidenceMarket
from trader.infra.atomic_files.json import AtomicWriteJson
from trader.infra.process_lock import ProcessLock
from trader.infra.regular_file import ReadRegularFile

_LOCK = threading.Lock()


@dataclass(frozen=True, slots=True)
class CompanyReviewQueue:
    path: Path

    def read(self) -> dict[str, datetime]:
        try:
            raw = ReadRegularFile(self.path, maximum_bytes=1024 * 1024)
        except FileNotFoundError:
            return {}
        entries = json.loads(raw)
        if not isinstance(entries, dict) or len(entries) > 12000:
            raise ValueError("invalid_company_review_queue")
        result = {}
        for code, value in entries.items():
            EvidenceMarket(code)
            if not isinstance(value, str):
                raise ValueError("invalid_company_review_time")
            stamp = datetime.fromisoformat(value)
            if stamp.utcoffset() != timedelta(hours=8):
                raise ValueError("invalid_company_review_time")
            result[code] = stamp
        return result

    def _write(self, entries: Mapping[str, datetime]) -> None:
        AtomicWriteJson(self.path, {code: stamp.isoformat() for code, stamp in entries.items()})

    def record(self, codes: tuple[str, ...], at: datetime) -> None:
        if not 1 <= len(codes) <= 48 or at.utcoffset() != timedelta(hours=8):
            raise ValueError("invalid_company_review_request")
        with _LOCK, ProcessLock(self.path.with_suffix(".lock"), label="company review"):
            pending = self.read()
            for code in codes:
                EvidenceMarket(code)
                pending[code] = max(at, pending.get(code, at))
            self._write(pending)

    def confirm(self, checked: Mapping[str, datetime]) -> None:
        """A concurrent later finding must survive the acknowledgement of an older check."""
        if not checked or not self.path.is_file():
            return
        with _LOCK, ProcessLock(self.path.with_suffix(".lock"), label="company review"):
            pending = self.read()
            kept = {code: stamp for code, stamp in pending.items() if code not in checked or checked[code] < stamp}
            if len(kept) != len(pending):
                self._write(kept)
            if kept:
                logging.getLogger(__name__).info("Company 待后续同步复查 %d 股", len(kept))
