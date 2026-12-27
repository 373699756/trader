"""Diagnose stored formal settlements without producing new outcomes or opening a replay."""

from __future__ import annotations

from bisect import bisect_left, bisect_right
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime, time
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

from trader.download.infra.reference_index import SQLiteReferenceIndex
from trader.infra.settings.data_paths import DataPaths
from trader.infra.sqlite_policy import SQLiteIoPolicy
from trader.recommendation.application.pipeline.freeze_publish.read_only_queries import TargetOutcomeAudit
from trader.recommendation.application.ports.freeze_records import FreezeRecordError
from trader.recommendation.application.ports.outcomes import OutcomeEvidenceConflictError
from trader.recommendation.application.ports.runtime import SettlementUnavailableError
from trader.recommendation.domain.outcomes.prediction_target import PredictionTarget, PredictionTargets
from trader.recommendation.domain.outcomes.target_outcome import TargetOutcome
from trader.recommendation.domain.publication.model_use import PredictionDates
from trader.recommendation.domain.publication.models import Strategy
from trader.recommendation.domain.scoring.profile_identity import SCORING_PROFILE_IDS, ScoringProfileId
from trader.training.application.company_replay import SettlementAudit, SettlementSeat
from trader.training.application.terminal_holdout_execution import ResearchCancelledError
from trader.training.infra.research.baseline_freezes import BaselineFreezeReader, CheckedBaselineFreeze
from trader.training.infra.research.company_replay_history import ReplayDatabaseStamp, ReplayHistory

_SHANGHAI = ZoneInfo("Asia/Shanghai")


@dataclass(frozen=True, slots=True)
class _Window:
    saved: tuple[date, ...]
    current: tuple[date, ...]
    published: tuple[date, ...]

    def blocker(
        self,
        evaluation_at: datetime,
        *,
        signal: date,
        reference: tuple[date, ...],
        history: tuple[date, ...],
    ) -> str | None:
        # Saved predictions alone cannot prove that the exchange sessions actually occurred.
        if not self.current and not self.published:
            return "calendar_missing"
        dates = self.current or self.published
        if (self.saved and self.saved != dates) or (self.published and self.published != dates):
            return "calendar_mismatch"
        # PredictionDates drops a short window and skips D+1 for D25. Compare all shared sessions first.
        start = max(signal, reference[0], history[0])
        end = min(dates[-1], reference[-1], history[-1])
        if start <= end and (
            reference[bisect_left(reference, start):bisect_right(reference, end)]
            != history[bisect_left(history, start):bisect_right(history, end)]
        ):
            return "calendar_mismatch"
        if evaluation_at < datetime.combine(dates[-1], time(15), _SHANGHAI):
            return "not_mature"
        return None


class SettlementAuditReader:
    """Inspect the eight independent lanes of an isolated baseline copy, including rejected dates."""

    def __init__(
        self, root: Path, *, sqlite_policy: SQLiteIoPolicy, cancel_requested: Callable[[], bool],
    ) -> None:
        self._paths = DataPaths(root)
        self._policy = sqlite_policy
        self._cancel_requested = cancel_requested
        self._baseline = BaselineFreezeReader(root, sqlite_policy=sqlite_policy)

    def _check(self) -> None:
        if self._cancel_requested():
            raise ResearchCancelledError("research_cancelled")

    def read(
        self, dates: tuple[date, ...], targets: PredictionTargets, *, evaluation_at: datetime,
    ) -> SettlementAudit:
        self._check()
        if not dates or len(dates) > 366 or dates != tuple(sorted(set(dates))) or evaluation_at.utcoffset() is None:
            raise ValueError("settlement_audit_request_invalid")
        history = ReplayHistory(self._paths.root, sqlite_policy=self._policy, check=self._check)
        published = history.published_dates(evaluation_at)
        reference = SQLiteReferenceIndex(self._paths.reference_database, sqlite_policy=self._policy).read()
        if reference is None or reference.checked_at > evaluation_at:
            raise ValueError("settlement_calendar_unavailable")
        current = reference.open_dates
        files = (
            *(self._paths.recommendation(profile) / "freeze.sqlite3" for profile in SCORING_PROFILE_IDS),
            *(self._paths.research(profile) / "outcomes.sqlite3" for profile in SCORING_PROFILE_IDS),
            self._paths.root / "research/tomorrow/outcomes.sqlite3",
        )
        stamps = tuple(ReplayDatabaseStamp(path) for path in files)
        rejected: list[tuple[ScoringProfileId, Strategy, date, str]] = []
        seats: list[SettlementSeat] = []
        checked = 0
        for day in dates:
            raw_prices: dict[str, float | None] = {}
            for profile in SCORING_PROFILE_IDS:
                for strategy in (Strategy.TOMORROW, Strategy.D25):
                    self._check()
                    target = targets.for_profile(profile, strategy)
                    try:
                        group = self._baseline.read_freeze(profile, strategy, target, day)
                    except FreezeRecordError:
                        rejected.append((profile, strategy, day, "freeze_unavailable"))
                        continue
                    if isinstance(group, str):
                        rejected.append((profile, strategy, day, group))
                        continue
                    if group.record.committed_at > evaluation_at:
                        rejected.append((profile, strategy, day, "freeze_not_yet_committed"))
                        continue
                    checked += 1
                    use = group.record.freeze.model_use
                    window = _Window(
                        use.prediction_dates if use is not None else (),
                        PredictionDates(strategy, day, current),
                        PredictionDates(strategy, day, published),
                    )
                    blocker = window.blocker(evaluation_at, signal=day, reference=current, history=published)
                    settled = self._settled(profile, target, group, evaluation_at) if blocker is None else None
                    for item in group.seats:
                        if item.code not in raw_prices:
                            raw_prices[item.code] = history.frozen_raw_close(day, item.code)
                        raw = raw_prices[item.code]
                        frozen = item.quote.price if item.quote is not None else None
                        outcome = None
                        if settled is not None:
                            outcome = next((row for row in settled.outcomes if row.code == item.code), None)
                        if settled is not None and (
                            item.code in settled.calendar_conflicts
                            or outcome is not None and outcome.evidence_dates != (window.current or window.published)
                        ):
                            # An empty original window cannot authenticate the dates used by an old settlement.
                            outcome = None
                            reason = "calendar_mismatch"
                        else:
                            reason = _reason(
                                frozen, raw, outcome is not None, blocker,
                                signal_published=day <= history.data_cutoff, window_published=bool(window.published),
                            )
                        seats.append(SettlementSeat(
                            profile, strategy, day, item.code, window.saved,
                            window.saved[-1] if window.saved else None, window.current, frozen, raw, reason,
                            item.rank, item.board.value, item.industry, item.local_score, item.target_probability,
                            item.action, item.risk_codes, outcome.label is TargetOutcome.HIT if outcome else None,
                            outcome.actual_return_pct if outcome else None,
                        ))
        history.verify()
        if stamps != tuple(ReplayDatabaseStamp(path) for path in files):
            raise ValueError("settlement_audit_source_changed")
        return SettlementAudit(history.source_identity, history.data_cutoff, checked, tuple(rejected), tuple(seats))

    def _settled(
        self,
        profile: ScoringProfileId,
        target: PredictionTarget,
        group: CheckedBaselineFreeze,
        evaluation_at: datetime,
    ) -> TargetOutcomeAudit:
        record = group.record
        try:
            current = self._baseline.read_freeze(profile, target.strategy, target, record.trade_date)
            if isinstance(current, str) or (
                current.record.payload_hash != record.payload_hash or current.record.version != record.version
            ):
                raise ValueError("settlement_audit_source_changed")
            return self._baseline.read_outcomes(profile, group, evaluation_at=evaluation_at)
        except (FreezeRecordError, OutcomeEvidenceConflictError, SettlementUnavailableError) as exc:
            raise ValueError("settlement_audit_evidence_unavailable") from exc


def _reason(
    frozen: float | None, raw: float | None, settled: bool, blocker: str | None,
    *, signal_published: bool, window_published: bool,
) -> str:
    # A later price correction cannot invalidate or rewrite an existing settlement.
    if settled:
        return "settled"
    if frozen is None:
        return "frozen_price_missing"
    if raw is not None and Decimal(str(raw)) != Decimal(str(frozen)):
        return "raw_close_conflict"
    if blocker is not None:
        return blocker
    if signal_published and raw is None:
        return "raw_close_missing"
    if not window_published:
        return "history_not_published"
    # The original result is absent. This audit does not independently calculate a replacement.
    return "outcome_missing"


__all__ = ["SettlementAuditReader"]
