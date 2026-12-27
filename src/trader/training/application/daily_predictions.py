"""One restartable pass over today's capture and the independently locked prediction windows."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime, time
from pathlib import Path
from typing import Protocol
from zoneinfo import ZoneInfo

from trader.recommendation.domain.outcomes.prediction_target import PredictionTarget, PredictionTargets
from trader.recommendation.domain.publication.models import Strategy
from trader.recommendation.domain.scoring.profile_identity import SCORING_PROFILE_IDS, ScoringProfileId
from trader.training.application.company_replay import CompanyCaptureError, CompanyCaptureReport, FallbackVerification
from trader.training.application.terminal_holdout_execution import ResearchCancelledError
from trader.training.domain.model_publication import ModelPublicationIdentity

_SHANGHAI = ZoneInfo("Asia/Shanghai")


@dataclass(frozen=True, slots=True)
class CapturedSession:
    day: date
    directory: Path
    adoption: str
    targets: PredictionTargets
    tomorrow: tuple[date, ...]
    d25: tuple[date, ...]
    reference_identity: str
    current_company: str
    candidate_company: str
    models: tuple[ModelPublicationIdentity, ...]
    receipt_digest: str


@dataclass(frozen=True, slots=True)
class PredictionGroup:
    session: CapturedSession
    profile: ScoringProfileId
    target: PredictionTarget

    @property
    def dates(self) -> tuple[date, ...]:
        return self.session.tomorrow if self.target.strategy is Strategy.TOMORROW else self.session.d25

    @property
    def publication(self) -> ModelPublicationIdentity:
        model, = (item for item in self.session.models
                  if item.profile_id == self.profile and item.strategy is self.target.strategy)
        return model


@dataclass(frozen=True, slots=True)
class PredictionProgress:
    day: date
    status: str
    profile: ScoringProfileId | None = None
    strategy: Strategy | None = None
    reason: str | None = None
    digest: str | None = None
    maturity: date | None = None


@dataclass(frozen=True, slots=True)
class DailyPredictionReport:
    measured_at: datetime
    progress: tuple[PredictionProgress, ...]

    @property
    def complete(self) -> bool:
        return all(row.reason is None or row.status == "missed" and row.day < self.measured_at.date() for row in self.progress)


class DailyEvidencePort(Protocol):
    def is_trading_day(self, day: date) -> bool: ...
    def capture(self, directory: Path) -> CompanyCaptureReport: ...
    def lock(self, group: PredictionGroup) -> FallbackVerification: ...
    def check(self, group: PredictionGroup, lock_sha256: str) -> FallbackVerification: ...


class PredictionJournalPort(Protocol):
    def days(self) -> tuple[date, ...]: ...
    def capture(self, day: date, prepare: Callable[[Path], CompanyCaptureReport]) -> CapturedSession: ...
    def miss(self, day: date) -> None: ...
    def read(self, day: date) -> CapturedSession | None: ...
    def pin(self, group: PredictionGroup) -> str | None: ...
    def remember(self, group: PredictionGroup, digest: str) -> None: ...
    def completed(self, group: PredictionGroup, digest: str) -> bool: ...
    def record(self, group: PredictionGroup, digest: str, result: FallbackVerification, *, complete: bool) -> None: ...


def _advance(
    group: PredictionGroup, now: datetime, source: DailyEvidencePort, journal: PredictionJournalPort,
) -> PredictionProgress:
    session, profile, target = group.session, group.profile, group.target
    day = session.day

    def status(state: str, reason: str | None = None, digest: str | None = None) -> PredictionProgress:
        return PredictionProgress(day, state, profile, target.strategy, reason, digest, group.dates[-1] if group.dates else None)

    if not group.dates:
        return status("blocked" if day == now.date() else "missed", "prediction_window_missing")
    digest = journal.pin(group)
    if digest is None:
        if day != now.date():
            return status("missed", "signal_day_lock_missing")
        if now.time() < time(15):
            return status("awaiting_close")
        lock = source.lock(group)
        review = lock.prediction_review
        if lock.failure_reason or review is None or lock.prediction_dates != group.dates:
            return status("blocked", lock.failure_reason or "prediction_lock_conflict")
        if (
            review.locked_at.utcoffset() is None or review.locked_at.astimezone(_SHANGHAI).date() != day
            or review.source_identity is not None
        ):
            return status("blocked", "prediction_lock_conflict")
        journal.remember(group, review.lock_sha256)
        return status("locked", digest=review.lock_sha256)
    if now < datetime.combine(group.dates[-1], time(15), now.tzinfo):
        return status("awaiting_maturity", digest=digest)
    if journal.completed(group, digest):
        return status("already_checked", digest=digest)
    result = source.check(group, digest)
    review = result.prediction_review
    if result.failure_reason:
        return status("blocked", result.failure_reason, digest)
    if (
        review is None or review.lock_sha256 != digest or result.prediction_dates != group.dates
        or not review.source_identity or not review.predictions
        or {item.code for item in review.predictions} != {code for arm in result.selections for code in arm.fixed}
    ):
        return status("blocked", "prediction_review_conflict", digest)
    complete = all(p.hit is not None and p.close_return_pct is not None for p in review.predictions)
    journal.record(group, digest, result, complete=complete)
    return status("checked", digest=digest) if complete else status("partial", "prediction_prices_incomplete", digest)


def RunDailyPredictions(
    source: DailyEvidencePort, journal: PredictionJournalPort, *,
    now: Callable[[], datetime], cancel_requested: Callable[[], bool],
) -> DailyPredictionReport:
    """Prioritize the current day's time-limited work, then catch up on earlier windows even on holidays."""
    progress: list[PredictionProgress] = []

    def check() -> datetime:
        if cancel_requested():
            raise ResearchCancelledError("research_cancelled")
        value = now()
        if value.utcoffset() is None:
            raise ValueError("prediction_clock_naive")
        return value.astimezone(_SHANGHAI)

    measured = check()
    today = measured.date()
    dates = journal.days()
    if any(day > today for day in dates):
        raise CompanyCaptureError("prediction_journal_in_future")
    for day in (today, *(d for d in dates if d < today)):
        try:
            current = check()
            if day in dates:
                session = journal.read(day)
            elif not source.is_trading_day(day):
                progress.append(PredictionProgress(day, "market_closed"))
                continue
            elif current.date() != day or current.time() >= time(15):
                journal.miss(day)
                session = None
            else:
                session = journal.capture(day, source.capture)
            if session is None:
                progress.append(PredictionProgress(day, "missed", reason="preclose_capture_missing"))
                continue
            if day == today:
                progress.append(PredictionProgress(day, "captured", digest=session.adoption))
        except InterruptedError:
            raise
        except CompanyCaptureError as exc:
            progress.append(PredictionProgress(day, "blocked", reason=str(exc)))
            continue
        except (OSError, ValueError):
            progress.append(PredictionProgress(day, "blocked", reason="prediction_capture_unreadable"))
            continue
        for profile in SCORING_PROFILE_IDS:
            for strategy in (Strategy.TOMORROW, Strategy.D25):
                group = PredictionGroup(session, profile, session.targets.for_profile(profile, strategy))
                try:
                    item = _advance(group, check(), source, journal)
                except InterruptedError:
                    raise
                except (OSError, ValueError):
                    item = PredictionProgress(day, "blocked", profile, strategy, "prediction_receipt_invalid")
                if item.status != "already_checked":
                    progress.append(item)
    return DailyPredictionReport(measured, tuple(progress))
