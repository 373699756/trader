"""A point-in-time plan may open settlement only after every blind day is bound."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Mapping
from contextlib import AbstractContextManager
from dataclasses import dataclass, replace
from datetime import date, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from tests.helpers.recommendation.company_replay_fixture import BuildCompanyReplayCase
from tests.helpers.shared.configuration import SQLitePolicyFixture
from trader.infra.regular_file import OpenRegularFile, RegularFileStream
from trader.infra.serialization.canonical_codec import CanonicalDigest
from trader.infra.sqlite_policy import SQLiteIoPolicy
from trader.recommendation.application.pipeline.final_selection.company_replay import ReplayCompanyDecisions
from trader.recommendation.application.ports.scoring import D25NativeInput, TomorrowNativeInput
from trader.recommendation.domain.market.models import FeatureSnapshot
from trader.recommendation.domain.outcomes.prediction_target import PredictionTarget
from trader.recommendation.domain.publication.models import ScoredDisposition, Strategy
from trader.training.application.company_replay import CompanyReplayInputAudit, RealReplayEvidence
from trader.training.application.research_audit import ReplayCapture
from trader.training.domain.evaluation.company_replay import ReplaySignal
from trader.training.infra.research import company_replay_blind as blind
from trader.training.infra.research import company_replay_evidence as evidence
from trader.training.infra.research import company_replay_quotes as quotes

_ZONE = ZoneInfo("Asia/Shanghai")
_CALENDAR = tuple(date.fromisoformat(day) for day in (
    "2026-07-29", "2026-07-30", "2026-07-31", "2026-08-03", "2026-08-04", "2026-08-05", "2026-08-06",
))
_DATES = _CALENDAR[:2]
_MATURE = datetime.combine(_CALENDAR[-1], time(15), _ZONE)
_Factory = Callable[[str, datetime], FeatureSnapshot]


def _write(path: Path, *rows: object) -> str:
    content = b"".join((json.dumps(row) + "\n").encode() for row in rows)
    path.write_bytes(content)
    return hashlib.sha256(content).hexdigest()


def _settlement(proof: blind.BlindDecisions, index: int) -> dict[str, object]:
    day = proof.result.trade_date
    future = _CALENDAR[index + 1:index + 6]

    def close(session: date) -> float:
        return 12.0 if session in _DATES else 12.12

    return {
        "trade_date": day.isoformat(),
        "signal_identity": proof.result.signal_identity,
        "strategy": "d25",
        "prediction_target_bps": 100,
        "maturity_date": future[-1].isoformat(),
        "settled_at": datetime.combine(future[-1], time(15), _ZONE).isoformat(),
        "source_identity": "fixture-adjusted-and-raw",
        "outcomes": [
            {
                "code": code,
                "entry": {
                    "trade_date": day.isoformat(), "raw_close": 12, "qfq_close": 12,
                    "suspended": False, "buy_blocked": False,
                },
                "sessions": [
                    {
                        "trade_date": session.isoformat(), "raw_close": close(session), "raw_reference": close(previous),
                        "qfq_close": close(session), "qfq_low": 12, "suspended": False, "sell_blocked": False,
                    }
                    for previous, session in zip(_CALENDAR[index:index + 5], future, strict=True)
                ],
            }
            for code in proof.benchmark_codes
        ],
    }


@dataclass
class _Case:
    root: Path
    reader: evidence.CompanyReplayEvidenceReader
    audits: tuple[CompanyReplayInputAudit, ...]
    proofs: dict[date, blind.BlindDecisions]
    reads: list[str]
    qualification: str
    outcomes: str

    def read(
        self, digest: str | None = None, at: datetime = _MATURE, *, prepare: str | None = None,
    ) -> RealReplayEvidence:
        self.reads.clear()
        _write(self.root / "plan.json", {
            "evidence_kind": "point_in_time", "profile": "v3", "strategy": "d25", "prediction_target_bps": 100,
            "trade_dates": [day.isoformat() for day in _DATES],
            "calendar_dates": [day.isoformat() for day in _CALENDAR],
            "qualification_sha256": self.qualification,
            "replays_sha256": digest,
            "outcomes_sha256": self.outcomes if digest is not None else None,
        })
        return self.reader.read_point_in_time(self.reader.inspect(), self.audits, evaluation_at=at, prepare_outcomes=prepare)


@pytest.fixture
def case(tmp_path: Path, application_feature_factory: _Factory, monkeypatch: pytest.MonkeyPatch) -> _Case:
    # Only the external proof provider is substituted. Use the real local four-arm
    # decisions, admission and digest implementation, bounded file reader and settlement.
    proofs: dict[date, blind.BlindDecisions] = {}
    reads: list[str] = []
    audits = []
    for day in _DATES:
        inputs, policy, runtime, _ = BuildCompanyReplayCase(
            application_feature_factory, evaluated_at=datetime.combine(day, time(15), _ZONE),
        )
        # Keep the originally filtered ninth row out of both qualifying sets
        # here. Its expansion without a quote is the separate failure below.
        candidate = inputs.candidate_company_features
        matched = replace(
            candidate, market_features=(*candidate.market_features[:-1], inputs.baseline.market_features[-1]),
        )
        result = ReplayCompanyDecisions(
            replace(inputs, candidate_company_features=matched, require_complete_quotes=True), policy, runtime=runtime,
        )
        quotes = {item.quote.code: item.quote for item in inputs.baseline.market_features}
        signals = tuple(
            ReplaySignal(
                row.code, quotes[row.code].price, quotes[row.code].source_time,
                "fixed" if row.rank is not None else "rejected" if row.disposition is ScoredDisposition.REJECT else "below_top_six",
                row.action.value if row.action else None, 2.0,
                board=quotes[row.code].board.value,
                industry=quotes[row.code].industry,
                rank_before_board=None,
                rank=row.rank,
                tied_for_seat=None,
                local_score=row.local_score,
                ranking_score=row.ranking_score,
                target_probability=None,
                filter_reasons=row.filter_reasons,
                skip_reason=row.selection_reason,
                action_reason=row.action_reason,
            )
            for row in result.arms[0].decision.rows
        )
        eligible = tuple(sorted(
            row.code for row in result.arms[0].decision.rows if row.disposition is not ScoredDisposition.REJECT
        ))
        start = _DATES.index(day) + 1
        window = _CALENDAR[start:start + 5]
        proofs[day] = blind.BlindDecisions(result, eligible, signals, (), window[1:], window)
        audits.append(CompanyReplayInputAudit(
            day, "v3", Strategy.D25, ("research_d25_raw_rank_unavailable",),
            model_hash=result.model_identity, replay_digest="b" * 64, record_hash="a" * 64, local_event_hash="c" * 64,
            commit_kind="scheduled", committed_at=result.evaluated_at, prediction_dates=window[1:],
            benchmark_sha256=CanonicalDigest(eligible),
        ))

    def reproduce(
        root: Path, target: PredictionTarget, admission: CompanyReplayInputAudit,
        receipt: Mapping[str, object], horizons: tuple[date, ...] | None, **kwargs: object,
    ) -> blind.BlindDecisions:
        assert root == tmp_path and target == PredictionTarget(Strategy.D25, 100)
        day = admission.trade_date
        reads.append(day.isoformat())
        assert receipt["trade_date"] == day.isoformat()
        index = _DATES.index(day)
        assert horizons is None or horizons == _CALENDAR[index + 1:index + 6]
        if day not in proofs:
            raise blind.ReplayProofUnavailable("replay_model_or_configuration_mismatch")
        return proofs[day]

    def observe_open(
        path: Path, *, maximum_bytes: int, check: Callable[[], None] | None = None,
    ) -> AbstractContextManager[RegularFileStream]:
        if path.name == "outcomes.jsonl":
            reads.append(path.name)
        return OpenRegularFile(path, maximum_bytes=maximum_bytes, check=check)

    monkeypatch.setattr(blind, "ReproduceCompanyReplay", reproduce)
    monkeypatch.setattr(evidence, "OpenRegularFile", observe_open)
    qualification = _write(tmp_path / "qualification.json", {
        "status": "qualified", "point_in_time_parity": True, "terminal_holdout_opened": False,
        "production_authority": False, "failure_reasons": [],
        "sessions": [
            {
                "trade_date": audit.trade_date.isoformat(), "record_sha256": audit.record_hash,
                "local_event_sha256": audit.local_event_hash, "capture_sha256": audit.replay_digest,
                "candidate_adoption_sha256": "d" * 64,
                "benchmark_sha256": CanonicalDigest(proofs[audit.trade_date].benchmark_codes),
            }
            for audit in audits
        ],
    })
    outcomes = _write(tmp_path / "outcomes.jsonl", *(
        _settlement(proofs[day], index) for index, day in enumerate(_DATES)
    ))
    reader = evidence.CompanyReplayEvidenceReader(
        tmp_path, sqlite_policy=SQLitePolicyFixture(), cancel_requested=lambda: False,
    )
    return _Case(tmp_path, reader, tuple(audits), proofs, reads, qualification, outcomes)


def test_plan_preparation_is_all_dates_or_none_and_preserves_an_interrupted_receipt(case: _Case) -> None:
    plan = case.root / "plan.json"
    receipt = case.root / "qualification.json"
    receipt.rename(receipt.with_suffix(".fixture"))
    (case.root / "outcomes.jsonl").rename(case.root / "settled.fixture")
    target = PredictionTarget(Strategy.D25, 100)
    pins = ("d" * 64, "d" * 64)
    second = case.proofs.pop(_DATES[-1])
    missing = case.reader.prepare_plan(case.audits, target, pins)
    assert missing.failure_reasons == ("2026-07-30:replay_model_or_configuration_mismatch",)
    assert not missing.replays_sha256 and not receipt.exists() and not plan.exists()
    case.proofs[_DATES[-1]] = replace(second, calendar_window=(*second.calendar_window[:-1], date(2026, 8, 7)))
    case.proofs[_DATES[0]] = replace(case.proofs[_DATES[0]], calendar_window=(*_CALENDAR[1:5], date(2026, 8, 6)))
    conflict = case.reader.prepare_plan(case.audits, target, pins)
    assert conflict.failure_reasons == ("replay_calendar_conflict",) and conflict.replays_sha256 is None
    assert not receipt.exists() and not plan.exists()
    case.proofs[_DATES[0]] = replace(case.proofs[_DATES[0]], calendar_window=_CALENDAR[1:6])
    case.proofs[_DATES[-1]] = second
    sealed = case.reader.prepare_plan(case.audits, target, pins)
    assert sealed.replays_sha256 and json.loads(plan.read_bytes())["calendar_dates"] == [d.isoformat() for d in _CALENDAR]
    plan.rename(plan.with_suffix(".fixture"))
    saved = receipt.read_bytes()
    with pytest.raises(ValueError, match="qualification already differs"):
        case.reader.prepare_plan(case.audits, target, ("e" * 64, "d" * 64))
    assert not plan.exists() and receipt.read_bytes() == saved
    assert case.reader.prepare_plan(case.audits, target, pins) == sealed
    assert "outcomes.jsonl" not in case.reads


def test_seal_then_recompute_every_day_before_reading_the_common_settlement(case: _Case) -> None:
    first = case.read()
    assert first.days is None and not first.failure_reasons and first.replays_sha256
    assert tuple(day.trade_date for day in first.blind_days) == _DATES
    assert all(
        len(day.selections) == 4 and day.benchmark_count == len(case.proofs[day.trade_date].benchmark_codes)
        for day in first.blind_days
    )
    assert case.reads == [day.isoformat() for day in _DATES]
    settled = case.read(first.replays_sha256)
    assert case.reads == [*(day.isoformat() for day in _DATES), "outcomes.jsonl"]
    assert settled.blind_days == first.blind_days and settled.replays_sha256 == first.replays_sha256
    assert settled.days and tuple(day.trade_date for day in settled.days) == _DATES
    for day, original in zip(settled.days, first.blind_days, strict=True):
        assert day.selections == original.selections and day.outcomes
        assert all(row.hit is True and row.pre_cost_excess_returns is not None for row in day.outcomes)


@pytest.mark.parametrize(("offset", "field", "value"), (
    (0, "raw_close", 12.01), (0, "qfq_close", 12.01), (0, "suspended", True),
    (2, "raw_close", 13.2), (2, "qfq_close", 13.2), (2, "suspended", True),
    (2, "raw_reference", 12.01), (2, "qfq_low", 11.99), (2, "sell_blocked", True),
))
def test_same_source_rejects_conflicting_exit_and_entry_or_two_overlapping_exits(
    case: _Case, offset: int, field: str, value: float | bool,
) -> None:
    digest = case.read().replays_sha256
    assert digest
    path = case.root / "outcomes.jsonl"
    first, second = (json.loads(line) for line in path.read_bytes().splitlines())
    # D+1 is the next signal's entry. D+3 is the next signal's D+2.
    first["outcomes"][0]["sessions"][offset][field] = value
    case.outcomes = _write(path, first, second)
    with pytest.raises(ValueError, match="overlapping settlement observations conflict"):
        case.read(digest)
    assert case.reads.count("outcomes.jsonl") == 1


def test_overlapping_windows_keep_unknowns_and_separate_publications(case: _Case) -> None:
    digest = case.read().replays_sha256
    assert digest
    path = case.root / "outcomes.jsonl"
    first, second = (json.loads(line) for line in path.read_bytes().splitlines())
    selected = case.proofs[_DATES[1]].result.arms[0].seats[0].code
    shared = next(row for row in second["outcomes"] if row["code"] == selected)["sessions"][1]
    shared["qfq_close"] = None
    case.outcomes = _write(path, first, second)
    days = case.read(digest).days
    assert days and next(item for item in days[1].outcomes if item.code == selected).hit is None
    assert next(item for item in days[0].outcomes if item.code == selected).hit is True

    # The close and low may each be known in just one of the two windows.
    next(row for row in first["outcomes"] if row["code"] == selected)["sessions"][2]["qfq_low"] = None
    shared["qfq_low"] = 12.13
    case.outcomes = _write(path, first, second)
    with pytest.raises(ValueError, match="overlapping settlement observations conflict"):
        case.read(digest)

    second["source_identity"] = "later-publication"
    shared["qfq_close"] = 12.13
    case.outcomes = _write(path, first, second)
    assert case.read(digest).days


def test_conflicting_fields_cannot_be_hidden_by_resealing_json(case: _Case) -> None:
    digest = case.read().replays_sha256
    assert digest
    outcomes = case.root / "outcomes.jsonl"
    changed = outcomes.read_bytes().replace(b'"raw_close": 12', b'"raw_close": 19, "raw_close": 12', 1)
    outcomes.write_bytes(changed)
    case.outcomes = hashlib.sha256(changed).hexdigest()
    with pytest.raises(ValueError, match="duplicate"):
        case.read(digest)
    qualification = case.root / "qualification.json"
    changed = qualification.read_bytes().replace(
        b'"terminal_holdout_opened": false', b'"terminal_holdout_opened": true, "terminal_holdout_opened": false',
    )
    qualification.write_bytes(changed)
    case.qualification = hashlib.sha256(changed).hexdigest()
    with pytest.raises(ValueError, match="duplicate"):
        case.read(digest)
    assert not case.reads


def test_second_day_incomplete_or_immature_never_opens_even_the_first_settlement(case: _Case) -> None:
    digest = case.read().replays_sha256
    assert digest
    early = case.read(digest, _MATURE - timedelta(microseconds=1))
    assert early.failure_reasons == ("replay_not_mature",) and early.days is None
    assert "outcomes.jsonl" not in case.reads
    assert case.read(at=_MATURE - timedelta(microseconds=1), prepare=digest).failure_reasons == early.failure_reasons
    del case.proofs[_DATES[-1]]
    missing = case.read(digest)
    assert missing.failure_reasons == ("2026-07-30:replay_model_or_configuration_mismatch",)
    assert missing.days is None and len(missing.blind_days) == 1 and missing.replays_sha256 is None
    assert case.reads == [day.isoformat() for day in _DATES]
    assert case.read(prepare=digest).failure_reasons == missing.failure_reasons
    case.audits = (case.audits[0], replace(case.audits[1], replay_digest=None))
    assert case.read(digest).failure_reasons == ("2026-07-30:replay_inputs_not_recorded",)
    assert case.read(prepare=digest).failure_reasons == ("2026-07-30:replay_inputs_not_recorded",)
    assert not case.reads


def test_changed_loser_or_incorrect_seal_prevents_outcome_access_even_with_identical_seats(case: _Case) -> None:
    first = case.read()
    assert first.replays_sha256
    assert case.read("0" * 64).failure_reasons == ("blind_replay_digest_mismatch",)
    assert "outcomes.jsonl" not in case.reads
    proof = case.proofs[_DATES[-1]]
    first_signal, *remaining = proof.signals
    for altered in (
        replace(first_signal, stage="unscored"), replace(first_signal, price=12.01), replace(first_signal, atr20_pct=4.0),
        replace(first_signal, rank_before_board=2), replace(first_signal, target_probability=0.0),
    ):
        case.proofs[_DATES[-1]] = replace(proof, signals=(altered, *remaining))
        assert case.read(first.replays_sha256).failure_reasons == ("blind_replay_digest_mismatch",)
        assert "outcomes.jsonl" not in case.reads
    arm, *others = proof.result.arms
    loser = next(item for item in arm.decision.rows if item.rank is None)
    rows = tuple(
        replace(item, selection_reason="changed") if item is loser else item for item in arm.decision.rows
    )
    changed = replace(arm, decision=replace(arm.decision, rows=rows))
    case.proofs[_DATES[-1]] = replace(proof, result=replace(proof.result, arms=(changed, *others)))
    mismatch = case.read(first.replays_sha256)
    assert mismatch.blind_days == first.blind_days and mismatch.failure_reasons == ("blind_replay_digest_mismatch",)
    assert "outcomes.jsonl" not in case.reads


def test_late_publication_and_changed_settlement_are_rejected_at_their_respective_boundaries(case: _Case) -> None:
    digest = case.read().replays_sha256
    assert digest
    proof = case.proofs[_DATES[-1]]
    late = replace(proof.result.candidate_company, published_at=proof.result.evaluated_at + timedelta(microseconds=1))
    case.proofs[_DATES[-1]] = replace(proof, result=replace(proof.result, candidate_company=late))
    with pytest.raises(ValueError, match="original cutoff"):
        case.read(digest)
    assert "outcomes.jsonl" not in case.reads
    case.proofs[_DATES[-1]] = proof
    case.outcomes = "0" * 64
    with pytest.raises(ValueError, match="settlements differ"):
        case.read(digest)
    assert case.reads == [*(day.isoformat() for day in _DATES), "outcomes.jsonl"]


def test_newly_eligible_loser_requires_an_original_directed_input_before_settlement(
    case: _Case, application_feature_factory: _Factory, monkeypatch: pytest.MonkeyPatch,
) -> None:
    digest = case.read().replays_sha256
    assert digest
    inputs, policy, runtime, _ = BuildCompanyReplayCase(
        application_feature_factory, evaluated_at=datetime.combine(_DATES[-1], time(15), _ZONE),
    )
    # The ninth name is rejected by the original risk gate. Removing the loss
    # flag admits it, but its directed quote was never captured.
    assert inputs.baseline.market_features[-1].quote.code not in inputs.baseline.requested_codes
    with pytest.raises(ValueError, match="company_replay_directed_input_missing"):
        ReplayCompanyDecisions(replace(inputs, require_complete_quotes=True), policy, runtime=runtime)

    reproduce = blind.ReproduceCompanyReplay

    def incomplete(
        root: Path, target: PredictionTarget, admission: CompanyReplayInputAudit,
        receipt: Mapping[str, object], horizons: tuple[date, ...],
        *, sqlite_policy: SQLiteIoPolicy, cancel_requested: Callable[[], bool],
    ) -> blind.BlindDecisions:
        proof = reproduce(
            root, target, admission, receipt, horizons, sqlite_policy=sqlite_policy, cancel_requested=cancel_requested,
        )
        if admission.trade_date == _DATES[-1]:
            raise blind.ReplayProofUnavailable("replay_directed_input_missing")
        return proof

    monkeypatch.setattr(blind, "ReproduceCompanyReplay", incomplete)
    missing = case.read(digest)
    assert missing.failure_reasons == ("2026-07-30:replay_directed_input_missing",)
    assert missing.days is None and "outcomes.jsonl" not in case.reads


def test_source_quotes_include_rejected_rows_and_cannot_be_retimed(application_feature_factory: _Factory) -> None:
    inputs, _, runtime, _ = BuildCompanyReplayCase(
        application_feature_factory, evaluated_at=datetime.combine(_DATES[0], time(15), _ZONE),
    )
    native = inputs.baseline
    assert runtime.population_qualifications is not None
    discovery = runtime.population_qualifications.request
    market = tuple(feature.quote for feature in native.market_features)
    directed = tuple(feature.quote for feature in native.candidate_features)
    capture = ReplayCapture(native, 4, discovery.evaluated_at, discovery.data_version, None, None, market, directed)
    quotes._verify_quotes(capture, lambda: None)
    with pytest.raises(ValueError, match="replay_market_input_missing"):
        quotes._verify_quotes(replace(capture, market_quotes=market[:-1]), lambda: None)
    late = replace(market[-1], received_time=discovery.evaluated_at + timedelta(microseconds=1))
    with pytest.raises(ValueError, match="replay_market_received_after_input"):
        quotes._verify_quotes(replace(capture, market_quotes=(*market[:-1], late)), lambda: None)
    with pytest.raises(ValueError, match="replay_directed_input_missing"):
        quotes._verify_quotes(replace(capture, directed_quotes=directed[:-1]), lambda: None)
    with pytest.raises(ValueError, match="replay_directed_duplicate_quote"):
        quotes._verify_quotes(replace(capture, directed_quotes=(*directed, directed[-1])), lambda: None)
    early = replace(directed[-1], received_time=directed[-1].source_time - timedelta(microseconds=1))
    with pytest.raises(ValueError, match="replay_directed_received_before_source"):
        quotes._verify_quotes(replace(capture, directed_quotes=(*directed[:-1], early)), lambda: None)


@pytest.mark.parametrize("strategy", (Strategy.TOMORROW, Strategy.D25))
@pytest.mark.parametrize("phase", ("final_review", "close_fallback"))
def test_quote_assembly_preserves_supplier_restrictions_and_limits_local_changes(
    application_feature_factory: _Factory, strategy: Strategy, phase: str,
) -> None:
    at = datetime.combine(_DATES[0], time(15), _ZONE)
    row = application_feature_factory("600001", at)
    supplier = "market_data_degraded"
    issuer = "issuer_risk:confirmed_fund_occupation"
    raw = replace(row.quote, industry="supplier", execution_restrictions=(supplier, "history_data_degraded"))
    market = replace(row.quote, execution_restrictions=(supplier, "history_data_pending", "research_data_degraded", issuer))
    directed = raw if phase == "close_fallback" else replace(row.quote, execution_restrictions=(supplier,))
    refreshed: tuple[str, ...] = (supplier,)
    if phase == "close_fallback":
        refreshed += ("history_data_pending", "research_data_degraded")
    if strategy is Strategy.TOMORROW:
        refreshed += ("intraday_data_degraded",)
    refreshed = (*sorted(refreshed), issuer)
    scored = replace(row.quote, execution_restrictions=refreshed)
    input_type = TomorrowNativeInput if strategy is Strategy.TOMORROW else D25NativeInput
    native = input_type(
        at.date(), phase, "market:2", "config", at, (replace(row, quote=market),), (row.quote.code,),
        (replace(row, quote=scored),), 30.0, 30.0,
    )
    capture = ReplayCapture(native, 1, at, "market:1", None, None, (raw,), (directed,))
    quotes._verify_quotes(capture, lambda: None)
    for invalid in (
        (issuer,), (supplier, "invented"), (supplier, "issuer_risk:invented"),
        (supplier, "issuer_risk:historical_audited_loss"),
        (supplier, issuer, "issuer_risk:confirmed_major_illegal"),
    ):
        changed = replace(row, quote=replace(market, execution_restrictions=invalid))
        with pytest.raises(quotes.ReplayQuoteError, match="replay_market_quote_mismatch"):
            quotes._verify_quotes(replace(capture, native=replace(native, market_features=(changed,))), lambda: None)
    forbidden = ["cross_source_deviation"]
    if strategy is Strategy.D25:
        forbidden.append("intraday_data_degraded")
    if phase == "final_review":
        forbidden.extend(("research_data_degraded", "history_data_pending"))
    for reason in forbidden:
        changed = replace(row, quote=replace(scored, execution_restrictions=(*refreshed, reason)))
        with pytest.raises(quotes.ReplayQuoteError, match="replay_directed_quote_mismatch"):
            quotes._verify_quotes(replace(capture, native=replace(native, candidate_features=(changed,))), lambda: None)
