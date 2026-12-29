"""Merge security identities and compute listing ages under the gateway's commit lock."""

from __future__ import annotations

from bisect import bisect_left, bisect_right
from collections.abc import Callable, Sequence, Set
from dataclasses import replace
from datetime import date

from trader.infra.market_data.observations import SourceObservation
from trader.recommendation.application.runtime.schedule import ShanghaiNow
from trader.recommendation.infra.market_data.gateway_health import SecurityMasterHealthStatus
from trader.recommendation.infra.market_data.gateway_runtime import ShouldReplaceReference


class SecurityReferenceIndex:
    def __init__(
        self, listing_open_dates: Callable[[], Sequence[date]] | None, monotonic: Callable[[], float],
    ) -> None:
        self._monotonic = monotonic
        self._reference_observations: dict[str, SourceObservation] = {}
        self._calendar_open_dates: set[date] = set()
        self._calendar_open_dates_sorted: tuple[date, ...] = ()
        self._listing_open_dates = listing_open_dates
        self._listing_open_dates_retry_at = 0.0

    def select(self, codes: Set[str]) -> tuple[SourceObservation, ...]:
        return tuple(observation for code, observation in self._reference_observations.items() if code in codes)

    def health(self) -> SecurityMasterHealthStatus:
        listing_dates = listing_ages = complete = 0
        for observation in self._reference_observations.values():
            has_date = isinstance(observation.fields.get("listing_date"), str)
            age = observation.fields.get("listing_age_sessions")
            has_age = isinstance(age, (int, float)) and not isinstance(age, bool)
            listing_dates += int(has_date)
            listing_ages += int(has_age)
            complete += int(has_date and has_age)
        return SecurityMasterHealthStatus(
            total_rows=len(self._reference_observations),
            listing_date_rows=listing_dates,
            listing_age_rows=listing_ages,
            complete_rows=complete,
            provider="free_market+production_calendar",
            tushare_required=False,
            persistence_schedule_error_count=0,
        )

    def update(
        self,
        observations: Sequence[SourceObservation],
    ) -> None:
        calendar_changed = False
        for observation in observations:
            if observation.status != "success" or observation.fields.get("is_open") is not True:
                continue
            try:
                open_date = date.fromisoformat(observation.subject_key)
            except ValueError:
                continue
            if open_date not in self._calendar_open_dates:
                self._calendar_open_dates.add(open_date)
                calendar_changed = True
        if calendar_changed:
            self._calendar_open_dates_sorted = tuple(sorted(self._calendar_open_dates))
        for observation in observations:
            if observation.status != "success" or len(observation.subject_key) != 6:
                continue
            self._merge(observation)
        if calendar_changed:
            self._reference_observations = {
                code: self._with_listing_sessions(observation)
                for code, observation in self._reference_observations.items()
            }

    def _merge(self, incoming: SourceObservation) -> None:
        current = self._reference_observations.get(incoming.subject_key)
        if current is None:
            merged = incoming
        else:
            incoming_wins = ShouldReplaceReference(current, incoming)
            winner, supplement = (incoming, current) if incoming_wins else (current, incoming)
            fields = dict(supplement.fields)
            fields.update(winner.fields)
            missing_reasons = dict(supplement.missing_reasons)
            missing_reasons.update(winner.missing_reasons)
            for field, value in fields.items():
                if value is not None:
                    missing_reasons.pop(field, None)
            merged = replace(
                winner,
                fields=fields,
                missing_reasons=missing_reasons,
                payload_hash="",
            )
        self._reference_observations[incoming.subject_key] = self._with_listing_sessions(merged)

    def _with_listing_sessions(self, observation: SourceObservation) -> SourceObservation:
        listing_raw = observation.fields.get("listing_date")
        self._load_listing_open_dates()
        open_dates = self._calendar_open_dates_sorted
        if not isinstance(listing_raw, str):
            return observation
        try:
            listing_date = date.fromisoformat(listing_raw)
        except ValueError:
            return observation
        observed_date = ShanghaiNow(observation.observed_at).date()
        if not open_dates:
            return observation
        sessions = bisect_right(open_dates, observed_date) - bisect_left(open_dates, listing_date)
        if sessions <= 0:
            return observation
        fields = dict(observation.fields)
        fields["listing_age_sessions"] = float(sessions)
        fields["has_price_limit"] = sessions >= 6
        board = str(fields.get("board") or "")
        fields["exchange_limit_pct"] = (20.0 if board in {"chinext", "star"} else 10.0) if sessions >= 6 else None
        return replace(
            observation,
            fields=fields,
            payload_hash="",
        )

    def _load_listing_open_dates(self) -> None:
        if self._calendar_open_dates_sorted or self._listing_open_dates is None:
            return
        now = self._monotonic()
        if now < self._listing_open_dates_retry_at:
            return
        self._listing_open_dates_retry_at = now + 30.0
        try:
            open_dates = tuple(day for day in self._listing_open_dates() if isinstance(day, date))
        except (OSError, RuntimeError, TypeError, ValueError):
            return
        if not open_dates:
            return
        self._calendar_open_dates.update(open_dates)
        self._calendar_open_dates_sorted = tuple(sorted(self._calendar_open_dates))
