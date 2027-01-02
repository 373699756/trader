"""Read the validated industry grouping for D25 without opening the download databases."""

from collections.abc import Callable
from datetime import datetime, time, timedelta
from pathlib import Path
from threading import Lock
from time import monotonic

from trader.download.application.prepare_reference import IndustryPublicationExpiredError
from trader.download.domain.current_industry import CurrentIndustrySnapshot
from trader.download.infra.share_inputs import ReadShareReference
from trader.infra.share_files import ReadShareDownload, ReadShareIdentity


class ShareIndustry:
    def __init__(self, root: Path, *, timer: Callable[[], float] = monotonic) -> None:
        self._root = root
        self._timer = timer
        self._lock = Lock()
        self._current: tuple[str, datetime, CurrentIndustrySnapshot] | None = None

    def read(self, observed_at: datetime) -> CurrentIndustrySnapshot:
        if observed_at.utcoffset() != timedelta(hours=8):
            raise ValueError("current_industry_time_invalid")
        deadline = self._timer() + 180.0

        def check() -> None:
            if self._timer() >= deadline:
                raise TimeoutError("share_industry_timeout")

        with self._lock:
            identity = ReadShareIdentity(self._root, check=check)
            if self._current is None or self._current[0] != identity:
                snapshot = ReadShareDownload(self._root, check=check)
                if snapshot is None or snapshot.download_cutoff is None:
                    raise ValueError("share_download_missing")
                industry = ReadShareReference(snapshot).industry
                if industry is None:
                    raise ValueError("current_industry_not_published")
                check()
                self._current = snapshot.identity, snapshot.download_cutoff, industry
            _, cutoff, industry = self._current
            if cutoff > observed_at or industry.observed_at > observed_at:
                raise ValueError("share_download_in_future")
            refresh = industry.refresh_after
            if observed_at >= refresh or refresh.day > 28 or refresh.time() != time.min:
                raise IndustryPublicationExpiredError()
            return industry
