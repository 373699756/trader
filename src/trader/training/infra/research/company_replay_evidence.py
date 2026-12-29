"""Bounded external evidence for the paired diagnostic company replay."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from datetime import date, datetime, time
from fractions import Fraction
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING, cast
from zoneinfo import ZoneInfo

from trader.infra.atomic_files.json import SyncDirectory
from trader.infra.regular_file import OpenRegularFile
from trader.infra.serialization.canonical_codec import CanonicalDigest, CanonicalText
from trader.infra.serialization.sealing import PublishImmutable, PublishImmutableFile
from trader.infra.settings.parser import Boolean, Integer, Number, RequireExactKeys, RequireMapping, Text
from trader.infra.sqlite_policy import SQLiteIoPolicy
from trader.recommendation.domain.outcomes.prediction_target import PredictionTarget, PredictionTargets
from trader.recommendation.domain.publication.models import RecommendationAction, ScoredDisposition, Strategy
from trader.recommendation.domain.scoring.profile_identity import SCORING_PROFILE_IDS, ScoringProfileId
from trader.recommendation.domain.selection.scored_selection import SplitFilterReasonCounts
from trader.training.application.company_replay import (
    BlindReplayDay,
    CompanyReplayEvidenceKind,
    CompanyReplayInputAudit,
    CompanyReplayReadiness,
    FallbackPredictionRequest,
    FallbackPredictionReview,
    FallbackVerification,
    RealReplayEvidence,
    SettlementAudit,
)
from trader.training.application.terminal_holdout_execution import ResearchCancelledError
from trader.training.domain.evaluation.company_replay import (
    COMPANY_REPLAY_ARMS,
    CompanyReplayArm,
    CompanyReplayDay,
    CompanyReplayOutcome,
    CompanyReplayRejection,
    CompanyReplaySelection,
    ReplaySignal,
)
from trader.training.infra.research.company_replay_outcomes import CompanyReplayPriceLedger, RealCompanyReplayDay

if TYPE_CHECKING:
    from trader.recommendation.application.pipeline.final_selection.company_replay import CompanyReplayResult
    from trader.training.application.daily_predictions import PredictionGroup
    from trader.training.infra.research.company_replay_blind import BlindDecisions

_SHANGHAI = ZoneInfo("Asia/Shanghai")
_CLOSE = time(15, 0)
_MAX_REPLAY_DATES = 1000
_MAX_LINE_BYTES = 64 * 1024
_MAX_SETTLEMENT_BYTES = 32 * 1024**2
_SHA256 = re.compile(r"[0-9a-f]{64}")


@dataclass(frozen=True)
class _Plan:
    evidence_kind: CompanyReplayEvidenceKind
    profile: ScoringProfileId
    target: PredictionTarget
    trade_dates: tuple[date, ...]
    maturity_dates: tuple[date, ...]
    qualification_sha256: str
    replays_sha256: str | None
    outcomes_sha256: str | None
    horizons: tuple[tuple[date, ...], ...]


@dataclass(frozen=True, slots=True)
class _Admission:
    blind: BlindReplayDay
    benchmark: tuple[str, ...]
    signals: tuple[ReplaySignal, ...]
    calendar_window: tuple[date, ...]

    def settle(
        self, row: Mapping[str, object], target: PredictionTarget, horizons: tuple[date, ...],
        evaluation_at: datetime, ledger: CompanyReplayPriceLedger,
    ) -> CompanyReplayDay:
        return RealCompanyReplayDay(
            row, self.blind.trade_date, self.blind.signal_identity, target, horizons, evaluation_at,
            self.blind.selections, self.benchmark, signals=self.signals, ledger=ledger,
        )


@dataclass(frozen=True)
class _Replay:
    trade_date: date
    signal_identity: str
    selections: tuple[CompanyReplaySelection, ...]


@dataclass(frozen=True, slots=True)
class FallbackSources:
    """Shared pre-close inputs and an independent, published price copy for fallback predictions."""

    inputs_root: Path
    history_root: Path
    group: PredictionGroup | None = None


def PredictionLockName(day: date, profile: ScoringProfileId, strategy: Strategy) -> str:
    return f"predictions-{day.isoformat()}-{profile}-{strategy.value}.json"


class CompanyReplayEvidenceReader:
    def __init__(
        self, root: Path, *, sqlite_policy: SQLiteIoPolicy, cancel_requested: Callable[[], bool],
        fallback_sources: FallbackSources | None = None,
    ) -> None:
        self._root = root
        self._fallback_sources = FallbackSources(root, root) if fallback_sources is None else fallback_sources
        self._sqlite_policy = sqlite_policy
        self._cancel_requested = cancel_requested

    def inspect_settlements(
        self, dates: tuple[date, ...], targets: PredictionTargets, *, evaluation_at: datetime,
    ) -> SettlementAudit:
        from trader.training.infra.research.company_replay_settlements import SettlementAuditReader

        return SettlementAuditReader(
            self._root, sqlite_policy=self._sqlite_policy, cancel_requested=self._cancel_requested,
        ).read(dates, targets, evaluation_at=evaluation_at)

    def inspect_input(
        self, trade_date: date, profile: ScoringProfileId, target: PredictionTarget,
        *, include_rows: bool = False,
    ) -> CompanyReplayInputAudit:
        from trader.training.infra.research.company_replay_freezes import InspectCompanyReplayFreeze

        self._check()
        audit = InspectCompanyReplayFreeze(
            self._root, profile, target, _close_at(trade_date), sqlite_policy=self._sqlite_policy,
            include_rows=include_rows, check=self._check,
        )
        self._check()
        return audit

    def verify_fallback(
        self, audit: CompanyReplayInputAudit, target: PredictionTarget, adoption_sha256: str,
        prediction_request: FallbackPredictionRequest | None = None,
    ) -> FallbackVerification:
        from trader.training.infra.research.company_replay_blind import ReplayProofUnavailable, ReproduceActualFallback

        self._check()
        try:
            proof = ReproduceActualFallback(
                self._root, target, audit, adoption_sha256,
                inputs_root=self._fallback_sources.inputs_root,
                group=self._fallback_sources.group,
                sqlite_policy=self._sqlite_policy, cancel_requested=self._cancel_requested,
            )
            review = self._prediction_review(
                audit, target, adoption_sha256, prediction_request, proof,
            ) if prediction_request is not None else None
        except ReplayProofUnavailable as exc:
            return FallbackVerification(str(exc))
        self._check()
        return FallbackVerification(
            failure_reason=None,
            current_company=proof.result.current_company.identity,
            candidate_company=proof.result.candidate_company.identity,
            prediction_dates=proof.prediction_dates,
            selections=_selections(proof.result),
            changes=proof.changes,
            prediction_review=review,
        )

    def _prediction_review(
        self, audit: CompanyReplayInputAudit, target: PredictionTarget, adoption_sha256: str,
        request: FallbackPredictionRequest, proof: BlindDecisions,
    ) -> FallbackPredictionReview:
        """Pin the actual post-close decisions. Only the repeat can open a mature price publication."""
        from trader.training.infra.research.company_replay_blind import ReplayProofUnavailable
        from trader.training.infra.research.company_replay_history import ReplayHistory
        from trader.training.infra.research.company_replay_outcomes import FallbackPredictions

        day, committed = audit.trade_date, audit.committed_at
        now = request.now().astimezone(_SHANGHAI)
        pin = request.expected_sha256
        if committed is None or now < committed or pin is None and now.date() != day:
            raise ReplayProofUnavailable("prediction_lock_outside_signal_day")
        if not proof.prediction_dates or not proof.calendar_window or proof.prediction_dates != audit.prediction_dates:
            raise ReplayProofUnavailable("prediction_window_missing")
        codes = tuple(sorted({seat.code for arm in proof.result.arms for seat in arm.seats}))
        signals = tuple(row for row in proof.signals if row.code in codes)
        if not codes or tuple(sorted(row.code for row in signals)) != codes or any(
            row.price is None or not _close_at(day) <= row.source_time <= proof.result.evaluated_at
            for row in signals
        ):
            raise ReplayProofUnavailable("prediction_quotes_missing")
        name = PredictionLockName(day, audit.profile, audit.strategy)
        path = self._root / name

        def render(locked_at: datetime) -> bytes:
            return _encode({
                "trade_date": day.isoformat(), "profile": audit.profile, "strategy": audit.strategy.value,
                "prediction_target_bps": target.threshold_bps, "committed_at": committed.isoformat(),
                "evaluated_at": proof.result.evaluated_at.isoformat(), "locked_at": locked_at.isoformat(),
                "record_sha256": audit.record_hash, "local_event_sha256": audit.local_event_hash,
                "capture_sha256": audit.replay_digest, "candidate_adoption_sha256": adoption_sha256,
                "calendar_window": [date_.isoformat() for date_ in proof.calendar_window],
                "prediction_dates": [date_.isoformat() for date_ in proof.prediction_dates],
                "decisions_sha256": CanonicalDigest((proof.result, proof.signals)),
                "selections": [
                    {"arm": arm.name, "fixed": [seat.code for seat in arm.seats]} for arm in proof.result.arms
                ],
            })

        def check_day() -> None:
            self._check()
            current = request.now().astimezone(_SHANGHAI)
            if current < now or current.date() != day:
                raise ReplayProofUnavailable("prediction_lock_outside_signal_day")

        if pin is None and PublishImmutable(path, render(now), before_publish=check_day):
            SyncDirectory(self._root)
        try:
            content = self._read_document(name)
            digest = hashlib.sha256(content).hexdigest()
            locked_at = _timestamp(_document(content), "locked_at").astimezone(_SHANGHAI)
        except FileNotFoundError as exc:
            raise ReplayProofUnavailable("prediction_lock_missing") from exc
        except (ValueError, TypeError, OverflowError) as exc:
            raise ReplayProofUnavailable("prediction_lock_invalid") from exc
        if (
            pin is not None and pin != digest or not committed <= locked_at <= now
            or locked_at.date() != day or content != render(locked_at)
        ):
            raise ReplayProofUnavailable("prediction_lock_mismatch")
        if pin is None:
            return FallbackPredictionReview(locked_at, digest)
        if now < _close_at(proof.calendar_window[-1]):
            raise ReplayProofUnavailable("prediction_window_not_mature")
        try:
            history = ReplayHistory(self._fallback_sources.history_root, sqlite_policy=self._sqlite_policy, check=self._check)
            prices = history.settlement(day, proof.calendar_window, codes, target, digest, now)
            predictions = FallbackPredictions(prices, day, digest, target, proof.calendar_window, now, signals=signals)
            history.verify()
        except ValueError as exc:
            reason = str(exc)
            if reason not in {"replay_history_not_mature", "replay_history_calendar_mismatch", "replay_history_unavailable"}:
                reason = "prediction_price_evidence_conflict"
            raise ReplayProofUnavailable(reason) from exc
        if self._read_document(name) != content:
            raise ReplayProofUnavailable("prediction_lock_changed")
        return FallbackPredictionReview(locked_at, digest, history.source_identity, predictions)

    def inspect(self) -> CompanyReplayReadiness:
        try:
            content = self._read_document("plan.json")
        except FileNotFoundError:
            return CompanyReplayReadiness(None, None, None, ("company_replay_plan_unavailable",))
        plan = _plan(_document(content))
        try:
            qualification = self._read_document("qualification.json")
        except FileNotFoundError:
            return CompanyReplayReadiness(
                plan.evidence_kind, plan.profile, plan.target, ("point_in_time_qualification_unavailable",),
                trade_dates=plan.trade_dates,
            )
        if hashlib.sha256(qualification).hexdigest() != plan.qualification_sha256:
            raise ValueError("company replay qualification digest mismatch")
        receipt = _document(qualification)
        if Boolean(receipt, "terminal_holdout_opened") or Boolean(receipt, "production_authority"):
            raise ValueError("company replay requires development evidence")
        status = Text(receipt, "status")
        parity = Boolean(receipt, "point_in_time_parity")
        if status not in {"qualified", "historical_data_insufficient"} or parity != (status == "qualified"):
            raise ValueError("company replay qualification status is invalid")
        reasons = _text_items(receipt, "failure_reasons")
        if parity == bool(reasons):
            raise ValueError("company replay qualification reasons are inconsistent")
        return CompanyReplayReadiness(
            plan.evidence_kind,
            plan.profile,
            plan.target,
            reasons,
            hashlib.sha256(content).hexdigest(),
            plan.trade_dates,
        )

    def _admitted_plan(self, readiness: CompanyReplayReadiness) -> _Plan:
        content = self._read_document("plan.json")
        if (
            readiness.plan_sha256 is None
            or readiness.failure_reasons
            or hashlib.sha256(content).hexdigest() != readiness.plan_sha256
        ):
            raise ValueError("company replay plan differs from admitted evidence")
        plan = _plan(_document(content))
        if (
            (plan.evidence_kind, plan.profile, plan.target, plan.trade_dates)
            != (readiness.evidence_kind, readiness.profile, readiness.target, readiness.trade_dates)
        ):
            raise ValueError("company replay admission scope changed")
        return plan

    def prepare_plan(
        self, audits: tuple[CompanyReplayInputAudit, ...], target: PredictionTarget, pins: tuple[str, ...],
    ) -> RealReplayEvidence:
        """Only seal the receipt once every day's independent inputs have been reproduced."""
        if not audits or any(
            item.profile != audits[0].profile or item.strategy is not target.strategy
            or item.commit_kind != "scheduled" or item.strict_close_gaps or not item.prediction_dates
            for item in audits
        ):
            raise ValueError("company replay requires scheduled signals in a single scope")
        self._check_new_plan()
        profile = audits[0].profile
        qualification = _encode({
            "status": "qualified", "point_in_time_parity": True, "failure_reasons": [],
            "terminal_holdout_opened": False, "production_authority": False,
            "sessions": [
                {
                    "trade_date": item.trade_date.isoformat(), "record_sha256": item.record_hash,
                    "local_event_sha256": item.local_event_hash, "capture_sha256": item.replay_digest,
                    "candidate_adoption_sha256": pin, "benchmark_sha256": item.benchmark_sha256,
                }
                for item, pin in zip(audits, pins, strict=True)
            ],
        })
        admitted, result = self._blind(profile, target, audits, _document(qualification), None)
        if result.failure_reasons:
            return result
        calendar = {item.trade_date for item in audits}
        for day in admitted:
            calendar.update(day.calendar_window)
        qualification_digest = hashlib.sha256(qualification).hexdigest()
        content = _encode({
            "evidence_kind": "point_in_time", "profile": profile, "strategy": target.strategy.value,
            "prediction_target_bps": target.threshold_bps, "trade_dates": [item.trade_date.isoformat() for item in audits],
            "calendar_dates": [day.isoformat() for day in sorted(calendar)],
            "qualification_sha256": qualification_digest, "replays_sha256": None, "outcomes_sha256": None,
        })
        plan = _plan(_document(content))
        if plan.horizons != tuple(item.calendar_window for item in admitted):
            return RealReplayEvidence(result.blind_days, ("replay_calendar_conflict",))
        # A retry may finish an interrupted pair only when the receipt is identical.
        self._check_new_plan()
        PublishImmutable(self._root / "qualification.json", qualification, before_publish=self._check_new_plan)
        SyncDirectory(self._root)
        if self._read_document("qualification.json") != qualification:
            raise ValueError("company replay qualification already differs")
        if not PublishImmutable(self._root / "plan.json", content, before_publish=self._check_new_plan):
            raise FileExistsError("company replay plan already present")
        SyncDirectory(self._root)
        return replace(result, plan_sha256=hashlib.sha256(content).hexdigest(), qualification_sha256=qualification_digest)

    def _check_new_plan(self) -> None:
        self._check()
        for name in ("plan.json", "replays.jsonl", "outcomes.jsonl"):
            path = self._root / name
            if path.exists() or path.is_symlink():
                raise FileExistsError("company replay plan or results already present")

    def read_point_in_time(
        self, readiness: CompanyReplayReadiness, audits: tuple[CompanyReplayInputAudit, ...], *, evaluation_at: datetime,
        prepare_outcomes: str | None = None, evaluate_outcomes: tuple[str, str] | None = None,
    ) -> RealReplayEvidence:
        plan = self._admitted_plan(readiness)
        if sum((prepare_outcomes is not None, evaluate_outcomes is not None, plan.replays_sha256 is not None)) > 1:
            raise ValueError("company replay requires one source of settlement digests")
        if (
            plan.evidence_kind != "point_in_time" or evaluation_at.utcoffset() is None
            or tuple(audit.trade_date for audit in audits) != plan.trade_dates
            or any(
                audit.profile != plan.profile or audit.strategy is not plan.target.strategy
                or audit.blocks_reconstruction
                for audit in audits
            )
        ):
            raise ValueError("company replay requires a complete admitted input audit")
        future = tuple(f"{row.trade_date.isoformat()}:freeze_not_yet_committed"
                       for row in audits if row.committed_at is not None and row.committed_at > evaluation_at)
        if future:
            return RealReplayEvidence((), future)
        missing = tuple(f"{row.trade_date.isoformat()}:{row.replay_issue or 'replay_inputs_not_recorded'}"
                        for row in audits if not row.replay_digest or row.replay_issue)
        if missing:
            return RealReplayEvidence((), missing)
        qualification = self._read_document("qualification.json")
        if hashlib.sha256(qualification).hexdigest() != plan.qualification_sha256:
            raise ValueError("company replay qualification changed after admission")
        receipt = _document(qualification)
        if "sessions" not in receipt or len(_items(receipt, "sessions")) != len(audits):
            return RealReplayEvidence((), ("independent_point_in_time_replay_proof_unavailable",))

        admitted, result = self._blind(plan.profile, plan.target, audits, receipt, plan.horizons)
        if result.failure_reasons:
            return result
        if self._admitted_plan(readiness) != plan or self._read_document("qualification.json") != qualification:
            raise ValueError("company replay sources changed during blind reproduction")
        if evaluate_outcomes is not None:
            plan = replace(plan, replays_sha256=evaluate_outcomes[0], outcomes_sha256=evaluate_outcomes[1])
        expected = prepare_outcomes if prepare_outcomes is not None else plan.replays_sha256
        if expected is None:
            return result
        if result.replays_sha256 != expected:
            return replace(result, failure_reasons=("blind_replay_digest_mismatch",))
        if evaluation_at < _close_at(plan.maturity_dates[-1]):
            return replace(result, failure_reasons=("replay_not_mature",))
        self._check()
        if prepare_outcomes is not None:
            digest_hex = self._prepare_outcomes(plan, admitted, evaluation_at, readiness)
            return replace(result, outcomes_sha256=digest_hex)
        try:
            days = self._read_real_outcomes(plan, admitted, evaluation_at)
        except FileNotFoundError:
            return replace(result, failure_reasons=("mature_replay_evidence_unavailable",))
        return replace(result, days=days, outcomes_sha256=plan.outcomes_sha256)

    def _blind(
        self, profile: ScoringProfileId, target: PredictionTarget, audits: tuple[CompanyReplayInputAudit, ...],
        receipt: Mapping[str, object], windows: tuple[tuple[date, ...], ...] | None,
    ) -> tuple[list[_Admission], RealReplayEvidence]:
        from trader.training.infra.research.company_replay_blind import ReplayProofUnavailable, ReproduceCompanyReplay

        digest = hashlib.sha256()
        admitted: list[_Admission] = []
        gaps: list[str] = []
        for index, (audit, session) in enumerate(zip(audits, _items(receipt, "sessions"), strict=True)):
            self._check()
            try:
                proof = ReproduceCompanyReplay(
                    self._root, target, audit, _object(session), windows[index] if windows is not None else None,
                    sqlite_policy=self._sqlite_policy, cancel_requested=self._cancel_requested,
                )
            except ReplayProofUnavailable as exc:
                gaps.append(f"{audit.trade_date.isoformat()}:{exc}")
                continue
            result = proof.result
            projected = ProjectCompanyReplayDay(result)
            restored = _replay(projected, profile, target)
            if restored.trade_date != audit.trade_date or result.model_identity != audit.model_hash:
                raise ValueError("company replay result differs from the admitted freeze")
            blind = BlindReplayDay(
                restored.trade_date, restored.signal_identity, result.config_identity, result.model_identity,
                result.current_company.identity, result.current_company.published_at,
                result.candidate_company.identity, result.candidate_company.published_at,
                len(proof.benchmark_codes), CanonicalDigest(proof.benchmark_codes), restored.selections, proof.changes,
            )
            # Bind the entire blind run, including losers and both original and variant decisions.
            digest.update(CanonicalText((session, blind, proof.signals, tuple(arm.decision.rows for arm in result.arms))).encode())
            digest.update(b"\n")
            admitted.append(_Admission(blind, proof.benchmark_codes, proof.signals, proof.calendar_window))
            del proof, result

        rows = tuple(item.blind for item in admitted)
        return admitted, RealReplayEvidence(rows, tuple(gaps), replays_sha256=None if gaps else digest.hexdigest())

    def _prepare_outcomes(
        self, plan: _Plan, admitted: list[_Admission], evaluation_at: datetime, readiness: CompanyReplayReadiness,
    ) -> str:
        """Open published prices only after all decisions match the external blind seal."""
        from trader.training.infra.research.company_replay_history import ReplayHistory

        destination = self._root / "outcomes.jsonl"
        if destination.exists() or destination.is_symlink():
            raise FileExistsError("company replay settlement already present")
        history = ReplayHistory(self._root, sqlite_policy=self._sqlite_policy, check=self._check)
        ledger = CompanyReplayPriceLedger()
        digest = hashlib.sha256()
        with TemporaryDirectory(dir=self._root, prefix=".settlement-") as directory:
            staged = Path(directory) / destination.name
            with staged.open("xb") as stream:
                for item, horizons in zip(admitted, plan.horizons, strict=True):
                    self._check()
                    members = set(item.benchmark)
                    for arm in item.blind.selections:
                        members.update(arm.fixed)
                    row = history.settlement(
                        item.blind.trade_date, horizons, tuple(sorted(members)), plan.target,
                        item.blind.signal_identity, evaluation_at,
                    )
                    line = (json.dumps(row, allow_nan=False, separators=(",", ":")) + "\n").encode()
                    if len(line) > _MAX_SETTLEMENT_BYTES:
                        raise ValueError("oversized company replay settlement")
                    item.settle(_document(line), plan.target, horizons, evaluation_at, ledger)
                    if stream.write(line) != len(line):
                        raise OSError("short company replay settlement write")
                    digest.update(line)
            history.verify()
            if (
                self._admitted_plan(readiness) != plan
                or hashlib.sha256(self._read_document("qualification.json")).hexdigest() != plan.qualification_sha256
            ):
                raise ValueError("company replay sources changed during settlement preparation")
            self._check()
            if not PublishImmutableFile(destination, staged):
                raise FileExistsError("company replay settlement already present")
            SyncDirectory(self._root)
        return digest.hexdigest()

    def _read_real_outcomes(
        self, plan: _Plan, admitted: list[_Admission], evaluation_at: datetime,
    ) -> tuple[CompanyReplayDay, ...]:
        if not plan.outcomes_sha256 or tuple(row.blind.trade_date for row in admitted) != plan.trade_dates:
            raise ValueError("mature replay requires all admitted signals")
        digest = hashlib.sha256()
        days: list[CompanyReplayDay] = []
        ledger = CompanyReplayPriceLedger()
        with OpenRegularFile(
            self._root / "outcomes.jsonl", maximum_bytes=_MAX_SETTLEMENT_BYTES * len(admitted), check=self._check,
        ) as stream:
            for item, horizons in zip(admitted, plan.horizons, strict=True):
                self._check()
                line = stream.readline(_MAX_SETTLEMENT_BYTES + 1)
                if not line or len(line) > _MAX_SETTLEMENT_BYTES:
                    raise ValueError("missing or oversized company replay settlement")
                digest.update(line)
                days.append(item.settle(_document(line), plan.target, horizons, evaluation_at, ledger))
            if stream.read(1) or digest.hexdigest() != plan.outcomes_sha256:
                raise ValueError("company replay settlements differ from the sealed plan")
        return tuple(days)

    def read_mature_days(
        self, *, readiness: CompanyReplayReadiness, evaluation_at: datetime,
    ) -> tuple[CompanyReplayDay, ...] | None:
        plan = self._admitted_plan(readiness)
        if plan.evidence_kind != "fixture":
            return None
        assert plan.replays_sha256 and plan.outcomes_sha256
        if evaluation_at.utcoffset() is None:
            raise ValueError("company replay evaluation time must be timezone-aware")
        if evaluation_at < _close_at(plan.maturity_dates[-1]):
            return None
        try:
            replays = tuple(
                _replay(row, plan.profile, plan.target)
                for row in self._read_lines("replays.jsonl", plan.replays_sha256, len(plan.trade_dates))
            )
        except FileNotFoundError:
            return None
        if tuple(row.trade_date for row in replays) != plan.trade_dates:
            raise ValueError("company replay dates differ from their sealed plan")
        try:
            outcomes = self._read_lines("outcomes.jsonl", plan.outcomes_sha256, len(plan.trade_dates))
        except FileNotFoundError:
            return None
        return tuple(
            _mature_day(replay, row, maturity, plan.target, evaluation_at)
            for replay, row, maturity in zip(replays, outcomes, plan.maturity_dates, strict=True)
        )

    def _check(self) -> None:
        if self._cancel_requested():
            raise ResearchCancelledError("research_cancelled")

    def _read_document(self, name: str) -> bytes:
        limit = 1024 * 1024
        with OpenRegularFile(self._root / name, maximum_bytes=limit, check=self._check) as stream:
            return stream.read()

    def _read_lines(self, name: str, expected_sha256: str, days: int) -> tuple[Mapping[str, object], ...]:
        digest = hashlib.sha256()
        rows: list[Mapping[str, object]] = []
        with OpenRegularFile(self._root / name, maximum_bytes=_MAX_LINE_BYTES * days, check=self._check) as stream:
            while line := stream.readline(_MAX_LINE_BYTES + 1):
                if len(line) > _MAX_LINE_BYTES or len(rows) >= days:
                    raise ValueError("company replay evidence exceeds its declared bounds")
                digest.update(line)
                rows.append(_document(line))
        if len(rows) != days or digest.hexdigest() != expected_sha256:
            raise ValueError("company replay evidence differs from its sealed plan")
        return tuple(rows)


def _selections(result: CompanyReplayResult) -> tuple[CompanyReplaySelection, ...]:
    fixed_codes = frozenset(seat.code for arm in result.arms for seat in arm.seats)
    return tuple(
        CompanyReplaySelection(
            arm.name,
            tuple(seat.code for seat in arm.seats),
            tuple(seat.code for seat in arm.seats if seat.action is RecommendationAction.EXECUTABLE),
            tuple(
                CompanyReplayRejection(row.code, reasons)
                for row in arm.decision.rows
                if row.code in fixed_codes and row.disposition is ScoredDisposition.REJECT
                and (reasons := _business_reasons(row.filter_reasons))
            ),
        )
        for arm in result.arms
    )


def ProjectCompanyReplayDay(result: CompanyReplayResult) -> dict[str, object]:
    """Project native local decisions into one offline review record."""
    return {
        "trade_date": result.trade_date.isoformat(),
        "evaluated_at": result.evaluated_at.isoformat(),
        "profile": result.profile,
        "strategy": result.strategy.value,
        "signal_identity": result.signal_identity,
        "config_identity": result.config_identity,
        "model_identity": result.model_identity,
        "prediction_target_bps": result.prediction_target_bps,
        "current_company": _project_publication(result.current_company.identity, result.current_company.published_at),
        "candidate_company": _project_publication(result.candidate_company.identity, result.candidate_company.published_at),
        "arms": [
            {
                "arm": arm.arm,
                "fixed": list(arm.fixed),
                "executable": list(arm.executable),
                "rejections": [{"code": item.code, "reasons": list(item.reasons)} for item in arm.rejections],
            }
            for arm in _selections(result)
        ],
    }


def _business_reasons(reasons: tuple[str, ...]) -> tuple[str, ...]:
    business, _readiness = SplitFilterReasonCounts(dict.fromkeys(reasons, 1))
    return tuple(sorted(business))


def _project_publication(identity: str, published_at: datetime) -> dict[str, str]:
    return {"identity": identity, "published_at": published_at.isoformat()}


def _plan(raw: Mapping[str, object]) -> _Plan:
    RequireExactKeys(
        raw,
        {
            "evidence_kind", "profile", "strategy", "prediction_target_bps", "trade_dates", "calendar_dates",
            "qualification_sha256", "replays_sha256", "outcomes_sha256",
        },
        "company_replay_plan",
    )
    kind = Text(raw, "evidence_kind")
    profile = Text(raw, "profile")
    if kind not in {"fixture", "point_in_time"} or profile not in SCORING_PROFILE_IDS:
        raise ValueError("company replay evidence kind or profile is invalid")
    target = PredictionTarget(Strategy(Text(raw, "strategy")), Integer(raw, "prediction_target_bps", minimum=0))
    trade_dates = _dates(raw, "trade_dates")
    calendar = _dates(raw, "calendar_dates")
    if len(trade_dates) > _MAX_REPLAY_DATES:
        raise ValueError("company replay exceeds the bounded date count")
    offsets = {day: index for index, day in enumerate(calendar)}
    horizon = 1 if target.strategy is Strategy.TOMORROW else 5
    maturity = []
    horizons = []
    for day in trade_dates:
        index = offsets.get(day)
        if index is None or index + horizon >= len(calendar):
            raise ValueError("company replay dates require all maturity sessions in the sealed trading calendar")
        maturity.append(calendar[index + horizon])
        horizons.append(calendar[index + 1:index + 1 + horizon])
    blind = kind == "point_in_time" and raw["replays_sha256"] is None and raw["outcomes_sha256"] is None
    return _Plan(
        cast(CompanyReplayEvidenceKind, kind),
        profile,
        target,
        trade_dates,
        tuple(maturity),
        _digest(raw, "qualification_sha256"),
        None if blind else _digest(raw, "replays_sha256"),
        None if blind else _digest(raw, "outcomes_sha256"),
        tuple(horizons),
    )


def _replay(raw: Mapping[str, object], profile: ScoringProfileId, target: PredictionTarget) -> _Replay:
    RequireExactKeys(
        raw,
        {
            "trade_date", "evaluated_at", "profile", "strategy", "signal_identity", "config_identity",
            "model_identity", "prediction_target_bps", "current_company", "candidate_company", "arms",
        },
        "company_replay_day",
    )
    trade_date = date.fromisoformat(Text(raw, "trade_date"))
    evaluated_at = _timestamp(raw, "evaluated_at")
    current = _publication(RequireMapping(raw, "current_company"))
    candidate = _publication(RequireMapping(raw, "candidate_company"))
    if (
        Text(raw, "profile") != profile
        or Text(raw, "strategy") != target.strategy.value
        or Integer(raw, "prediction_target_bps", minimum=0) != target.threshold_bps
        or evaluated_at != _close_at(trade_date)
        or not current <= candidate <= evaluated_at
    ):
        raise ValueError("company replay decision is outside its frozen scope or original cutoff")
    Text(raw, "model_identity")
    Text(raw, "config_identity")
    selections = tuple(_selection(_object(item)) for item in _items(raw, "arms"))
    if tuple(item.arm for item in selections) != COMPANY_REPLAY_ARMS:
        raise ValueError("company replay requires four ordered arms")
    return _Replay(trade_date, Text(raw, "signal_identity"), selections)


def _selection(raw: Mapping[str, object]) -> CompanyReplaySelection:
    RequireExactKeys(raw, {"arm", "fixed", "executable", "rejections"}, "company_replay_selection")
    return CompanyReplaySelection(
        cast(CompanyReplayArm, Text(raw, "arm")),
        _text_items(raw, "fixed"),
        _text_items(raw, "executable"),
        tuple(_rejection(_object(item)) for item in _items(raw, "rejections")),
    )


def _rejection(raw: Mapping[str, object]) -> CompanyReplayRejection:
    RequireExactKeys(raw, {"code", "reasons"}, "company_replay_rejection")
    reasons = _text_items(raw, "reasons")
    if reasons != _business_reasons(reasons):
        raise ValueError("company replay business rejection reason is invalid")
    return CompanyReplayRejection(Text(raw, "code"), reasons)


def _mature_day(
    replay: _Replay,
    raw: Mapping[str, object],
    maturity: date,
    target: PredictionTarget,
    evaluation_at: datetime,
) -> CompanyReplayDay:
    RequireExactKeys(
        raw,
        {"trade_date", "signal_identity", "settled_at", "maturity_date", "prediction_target_bps", "outcomes"},
        "company_replay_settlement",
    )
    if (
        date.fromisoformat(Text(raw, "trade_date")) != replay.trade_date
        or Text(raw, "signal_identity") != replay.signal_identity
        or Integer(raw, "prediction_target_bps", minimum=0) != target.threshold_bps
        or date.fromisoformat(Text(raw, "maturity_date")) != maturity
        or not _close_at(maturity) <= _timestamp(raw, "settled_at") <= evaluation_at
    ):
        raise ValueError("company replay settlement does not match the sealed signal and maturity")
    horizon_count = 1 if target.strategy is Strategy.TOMORROW else 4
    return CompanyReplayDay(
        replay.trade_date, replay.selections, tuple(_outcome(_object(item), horizon_count) for item in _items(raw, "outcomes")),
    )


def _outcome(raw: Mapping[str, object], horizon_count: int) -> CompanyReplayOutcome:
    RequireExactKeys(
        raw,
        {"code", "hit", "entry_tradable", "exit_untradable", "severe_loss", "pre_cost_excess_returns"},
        "company_replay_outcome",
    )
    returns = None
    if raw["pre_cost_excess_returns"] is not None:
        items = _items(raw, "pre_cost_excess_returns")
        if len(items) != horizon_count:
            raise ValueError("company replay outcome does not contain all expected horizons")
        returns = tuple(Fraction(str(Number({"return": item}, "return"))) for item in items)
    return CompanyReplayOutcome(
        code=Text(raw, "code"),
        hit=_optional_flag(raw, "hit"),
        entry_tradable=_optional_flag(raw, "entry_tradable"),
        exit_untradable=_optional_flag(raw, "exit_untradable"),
        severe_loss=_optional_flag(raw, "severe_loss"),
        pre_cost_excess_returns=returns,
    )


def _publication(raw: Mapping[str, object]) -> datetime:
    RequireExactKeys(raw, {"identity", "published_at"}, "company_replay_publication")
    Text(raw, "identity")
    return _timestamp(raw, "published_at")


def _close_at(day: date) -> datetime:
    return datetime.combine(day, _CLOSE, _SHANGHAI)


def _timestamp(raw: Mapping[str, object], key: str) -> datetime:
    timestamp = datetime.fromisoformat(Text(raw, key))
    if timestamp.utcoffset() is None:
        raise ValueError("company replay timestamps must be timezone-aware")
    return timestamp


def _dates(raw: Mapping[str, object], key: str) -> tuple[date, ...]:
    values = tuple(date.fromisoformat(value) for value in _text_items(raw, key))
    if not values or values != tuple(sorted(set(values))):
        raise ValueError("company replay calendar and signal dates must be nonempty, sorted, and unique")
    return values


def _digest(raw: Mapping[str, object], key: str) -> str:
    value = Text(raw, key)
    if _SHA256.fullmatch(value) is None:
        raise ValueError("company replay evidence requires a SHA-256 digest")
    return value


def _optional_flag(raw: Mapping[str, object], key: str) -> bool | None:
    return None if raw[key] is None else Boolean(raw, key)


def _items(raw: Mapping[str, object], key: str) -> tuple[object, ...]:
    values = raw.get(key)
    if not isinstance(values, list):
        raise ValueError("company replay evidence requires array fields")
    return tuple(values)


def _text_items(raw: Mapping[str, object], key: str) -> tuple[str, ...]:
    return tuple(Text({"value": value}, "value") for value in _items(raw, key))


def _encode(fields: Mapping[str, object]) -> bytes:
    content = (json.dumps(fields, allow_nan=False, separators=(",", ":")) + "\n").encode()
    if len(content) > 1024 * 1024:
        raise ValueError("company replay document exceeds its size limit")
    return content


def _document(content: bytes) -> Mapping[str, object]:
    def unique_fields(pairs: list[tuple[str, object]]) -> dict[str, object]:
        fields = dict(pairs)
        if len(fields) != len(pairs):
            raise ValueError("duplicate company replay evidence field")
        return fields

    try:
        return _object(json.loads(content.decode("utf-8"), object_pairs_hook=unique_fields))
    except RecursionError as exc:
        raise ValueError("company replay evidence nesting too deep") from exc


def _object(raw: object) -> Mapping[str, object]:
    if not isinstance(raw, dict) or any(not isinstance(key, str) for key in raw):
        raise ValueError("company replay evidence requires JSON objects")
    return raw


__all__ = [
    "CompanyReplayEvidenceReader",
    "FallbackSources",
    "PredictionLockName",
    "ProjectCompanyReplayDay",
]
