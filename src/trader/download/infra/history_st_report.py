"""Last completed Sina check. Only an explicit same-day blank can avoid another request."""

from __future__ import annotations

import json
import re
from collections import Counter
from collections.abc import Mapping
from datetime import date
from pathlib import Path

from trader.download.domain.history_reference import HistoryStEvidence
from trader.download.domain.history_sync import HistoryStCheckFailure
from trader.download.domain.security_master import ListedSecurity
from trader.infra.atomic_files import AtomicWriteJson
from trader.infra.process_lock import ProcessLock, ProcessLockError
from trader.infra.regular_file import ReadRegularFile
from trader.infra.serialization.canonical_codec import CanonicalDigest

_MAX_REPORT_BYTES = 1024 * 1024
_REPORT_FIELDS = frozenset({
    "checked_on", "scheduled_stocks", "empty_histories", "reused_empty_histories", "empty_security_hashes", "failures",
})


def _read_empty_histories(path: Path) -> tuple[date, frozenset[str]]:
    if path.parent.is_symlink():
        raise ValueError("st_check_report_path_unsafe")
    report = json.loads(ReadRegularFile(path, maximum_bytes=_MAX_REPORT_BYTES))
    if not isinstance(report, dict):
        raise ValueError("st_check_report_invalid")
    digest = report.pop("content_hash", None)
    if report.keys() != _REPORT_FIELDS or not isinstance(report["checked_on"], str) or digest != CanonicalDigest(report):
        raise ValueError("st_check_report_invalid")
    hashes = report["empty_security_hashes"]
    scheduled, observed, reused = report["scheduled_stocks"], report["empty_histories"], report["reused_empty_histories"]
    if (
        any(type(count) is not int or count < 0 for count in (scheduled, observed, reused))
        or not 0 < scheduled <= 12_000 - reused or observed > scheduled
        or not isinstance(hashes, list) or len(hashes) > observed + reused
        or any(not isinstance(item, str) or not re.fullmatch("[0-9a-f]{64}", item) for item in hashes)
        or len(hashes) != len(set(hashes))
    ):
        raise ValueError("st_check_empty_histories_invalid")
    return date.fromisoformat(report["checked_on"]), frozenset(hashes)


class StCheckReport:
    """Accumulate observations separately from the authoritative, transactionally merged ST status."""

    def __init__(self, path: Path | None, as_of: date) -> None:
        self._path = path
        self._day = as_of
        self._empty: set[str] = set()
        self._failures: Counter[str] = Counter()
        self._first_codes: dict[str, str] = {}
        self.reused = 0
        self.unreadable = False

    def reuse_empty(
        self, universe: tuple[ListedSecurity, ...], evidence: Mapping[str, HistoryStEvidence],
    ) -> frozenset[str]:
        if self._path is None:
            return frozenset()
        try:
            checked_on, hashes = _read_empty_histories(self._path)
        except FileNotFoundError:
            return frozenset()
        except (OSError, ValueError, RecursionError):
            self.unreadable = True
            return frozenset()
        if checked_on != self._day:
            return frozenset()
        self._empty.update(
            stock.code for stock in universe
            if stock.content_hash in hashes and (item := evidence.get(stock.code)) is not None
            and item.checked_on == self._day and item.status == "unknown"
        )
        self.reused = len(self._empty)
        return frozenset(self._empty)

    def observe(self, failures: tuple[HistoryStCheckFailure, ...]) -> None:
        for failure in failures:
            if failure.is_empty_history:
                self._empty.add(failure.code)
            else:
                self._failures[failure.reason] += 1
                self._first_codes.setdefault(failure.reason, failure.code)

    def save(
        self,
        universe: tuple[ListedSecurity, ...],
        evidence: Mapping[str, HistoryStEvidence],
        scheduled: int,
    ) -> bool:
        # A cache-only invocation has no new observations to replace the last report.
        if self._path is None or not scheduled:
            return True
        report = {
            "checked_on": self._day.isoformat(),
            "scheduled_stocks": scheduled,
            "reused_empty_histories": self.reused,
            "empty_histories": len(self._empty) - self.reused,
            "empty_security_hashes": sorted(
                stock.content_hash for stock in universe if stock.code in self._empty
                and evidence[stock.code].status == "unknown" and evidence[stock.code].checked_on == self._day
            ),
            "failures": {
                reason: {"stocks": count, "first_code": self._first_codes[reason]} for reason, count in self._failures.items()
            },
        }
        try:
            lock = self._path.with_suffix(".lock")
            if self._path.is_symlink() or self._path.parent.is_symlink() or lock.is_symlink():
                return False
            # Only serialize the final replacement. A late check from yesterday
            # must not discard today's report, even with disjoint stock lists.
            with ProcessLock(lock, label="ST check report"):
                try:
                    previous_day, _ = _read_empty_histories(self._path)
                except FileNotFoundError:
                    pass
                except (ValueError, RecursionError):
                    if not self.unreadable:
                        return False
                else:
                    if previous_day > self._day:
                        return False
                AtomicWriteJson(self._path, {**report, "content_hash": CanonicalDigest(report)})
        except (OSError, ProcessLockError):
            return False
        return True
