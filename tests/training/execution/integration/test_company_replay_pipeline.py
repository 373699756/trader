"""Run the two-pass company replay on isolated publications and an actual formal freeze."""

from __future__ import annotations

import hashlib
import json
import shutil
import time
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Literal
from unittest.mock import patch

import pytest

from tests.helpers.download.published_history import PublishHistoryFixture
from tests.helpers.download.qfq import DailyPriceCell
from tests.helpers.shared.configuration import RuntimeSettingsFixture, SQLitePolicyFixture
from tests.helpers.training.company_replay import (
    REPLAY_CALENDAR,
    REPLAY_CLOSE,
    REPLAY_CODES,
    REPLAY_DATES,
    REPLAY_LISTED,
    CompanyReplayPublications,
    CompanyReplayReferences,
    ReplayCalendar,
    WriteReplayJson,
)
from tests.helpers.training.company_replay_models import PublishReplayModels
from trader import bootstrap
from trader.download.domain.baostock_daily import BaoStockCalendar, BaoStockSourceVersions
from trader.download.domain.history_reference import HistoryStEvidence
from trader.download.domain.history_sync import HistorySupplierContext
from trader.download.domain.security_master import ListedSecurity
from trader.download.infra.reference_index import SQLiteReferenceIndex
from trader.entrypoints.cli import Main
from trader.infra.process_lock import ProcessLock
from trader.infra.regular_file import OpenRegularFile
from trader.infra.settings import LoadRuntimeSettings
from trader.infra.settings.data_paths import DataPaths
from trader.infra.sqlite_connection import SQLiteConnectionOptions, SQLiteSession
from trader.recommendation.application.pipeline.final_selection.freeze_projection import BuildScoredLocal
from trader.recommendation.application.pipeline.freeze_publish.freeze_events import (
    BuildFreezeCommitted,
    FreezeObservation,
)
from trader.recommendation.application.ports.scoring import D25NativeInput, TomorrowNativeInput
from trader.recommendation.domain.evidence.review import RiskFact
from trader.recommendation.domain.market.history_metrics import DailyBar, PriceAdjustment
from trader.recommendation.domain.market.models import Board, FeatureSnapshot, ModelIndustryReference
from trader.recommendation.domain.market.price_basis import HistoryPriceAnchor, HistoryPriceBasis
from trader.recommendation.domain.market.v1.features import (
    LEARNED_RANK_FEATURE_IDS,
    CalculateLearnedRankFeatures,
    LearnedRankDailyPoint,
)
from trader.recommendation.domain.market.v5.features import CalculatePriceVolumeSequence, PriceVolumePoint
from trader.recommendation.domain.outcomes.prediction_target import PredictionTarget, PredictionTargets
from trader.recommendation.domain.publication.freeze_identity import CommittedFreezeRecord, FormalScoredFreeze
from trader.recommendation.domain.publication.model_use import ModelUse, PredictionDates
from trader.recommendation.domain.publication.models import Strategy
from trader.recommendation.domain.scoring.profile_identity import SCORING_PROFILE_IDS, ScoringProfileId
from trader.recommendation.infra.market_data.published_company_research import PublishedCompanyResearch
from trader.recommendation.infra.normalization.features import FeatureBuilder
from trader.recommendation.infra.persistence.freeze_records import SQLiteFreezeRecords
from trader.recommendation.infra.persistence.freeze_trace_index import SQLiteFreezeTraceIndex
from trader.recommendation.infra.scoring.company_replay_runtime import BuildCompanyReplayRuntime, _discovery
from trader.recommendation.infra.settings.loading import LoadPredictionTargets, LoadStrategySettings
from trader.recommendation.infra.settings.models import StrategySettings
from trader.training.application.company_replay import CompanyCaptureError, CompanyReplayReport, ExecuteCompanyReplay
from trader.training.application.daily_predictions import PredictionGroup, RunDailyPredictions
from trader.training.application.research_audit import PrepareResearchAuditFactory
from trader.training.application.research_commands import CompanyCaptureCommand
from trader.training.entrypoints.company_replay_projection import ProjectCompanyReplayReport
from trader.training.infra.d25.probability_model import ReadD25Metadata
from trader.training.infra.research import company_replay_evidence, company_replay_history, company_replay_quotes
from trader.training.infra.research.company_capture import CaptureCompanyInputs
from trader.training.infra.research.company_replay_evidence import CompanyReplayEvidenceReader
from trader.training.infra.research.daily_company_evidence import DailyCompanyEvidence
from trader.training.infra.research.prediction_journal import PredictionJournal
from trader.training.infra.tomorrow.probability_model import ReadTomorrowPublicationIdentity, TomorrowTrainingContract
from trader.training.infra.tomorrow.settings import LoadTomorrowFitSettings
from trader.training.infra.training_settings import LoadD25TrainingSettings

_DAY = REPLAY_CLOSE.date()
_Factory = Callable[[str, datetime], FeatureSnapshot]
_Change = Literal[
    "omit_directed", "shrink_population", "retime_loser", "sequence", "late_market_risk", "suspended",
    "market_industry", "directed_industry",
]


def _features(
    settings: StrategySettings, factory: _Factory, inputs: _CapturedInputs, *, received_at: datetime,
) -> tuple[FeatureSnapshot, ...]:
    closed_at = inputs.calendar.close
    previous = inputs.calendar.previous_at.date()
    builder = FeatureBuilder(
        settings.news_signal,
        settings.tomorrow_tail_signal,
        settings.market_regime,
        settings.long_research,
        settings.feature_component_weights,
        model_momentum_horizons=(
            LoadD25TrainingSettings(inputs.directory / closed_at.date().isoformat(), "v2").momentum_horizons
            if settings.scoring_profile == "v2" else (20, 40, 60)
        ),
    )
    quotes = tuple(
        replace(
            factory(code, closed_at).quote,
            source_time=closed_at if received_at == closed_at else closed_at + timedelta(seconds=1),
            received_time=received_at.astimezone(timezone.utc),
            volume=1_000_000.0,
            industry=inputs.industry.display_name,
            board=Board.MAIN if code.startswith("6") else Board.CHINEXT,
            exchange="SSE" if code.startswith("6") else "SZSE",
            listing_date=REPLAY_LISTED,
            cross_source_deviation_pct=0.1,
        )
        for code in REPLAY_CODES
    )
    bars = tuple(
        DailyBar(
            day.isoformat(), price, price, price + 0.1, price - 0.1, 1_000_000, 200_000_000, 0.1,
            adjustment=PriceAdjustment.QFQ, source="fixture",
        )
        for i, day in enumerate(previous - timedelta(days=j) for j in reversed(range(251)))
        for price in (9.15 + i / 100,)
    )
    basis = HistoryPriceBasis(closed_at.date(), previous, (HistoryPriceAnchor(previous, 11.65, 11.65),), "basis")
    features = builder.build(
        quotes,
        {code: bars for code in REPLAY_CODES},
        received_at,
        research_observations=inputs.research.cached(REPLAY_CODES, include_structured=True, as_of=closed_at),
        history_price_bases={code: basis for code in REPLAY_CODES},
    )
    if settings.scoring_profile == "v1":
        learned = CalculateLearnedRankFeatures(tuple(
            LearnedRankDailyPoint(datetime.fromisoformat(bar.trade_date).date(), bar.close, bar.amount) for bar in bars
        ))
        assert learned is not None
        features = tuple(replace(
            row, values={**row.values, **dict(zip(LEARNED_RANK_FEATURE_IDS, learned, strict=True))},
        ) for row in features)
    if settings.scoring_profile == "v5":
        history = inputs.calendar.dates[:61]
        prices = tuple(
            PriceVolumePoint(day, bar.open_price, bar.high, bar.low, bar.close, bar.volume, bar.amount)
            for day, bar in zip(history, bars[-61:], strict=True)
        )
        features = tuple(replace(
            row, model_sequence=CalculatePriceVolumeSequence(
                row.quote.code, prices, expected_dates=history, source_identity="fixture",
            ),
        ) for row in features)
    return tuple(replace(row, model_industry=inputs.industry) for row in features)


@dataclass(frozen=True)
class _CapturedInputs:
    calendar: ReplayCalendar
    directory: Path
    source: Path
    research: PublishedCompanyResearch
    reference: str
    industry: ModelIndustryReference
    proof: str


@pytest.fixture(scope="module")
def captured_inputs(tmp_path_factory: pytest.TempPathFactory) -> _CapturedInputs:
    pytest.importorskip("torch")
    root = tmp_path_factory.mktemp("company-replay")
    PublishReplayModels(DataPaths(root / "source").models, RuntimeSettingsFixture().project_root)
    return _capture(root, REPLAY_CALENDAR)


@pytest.fixture(scope="module")
def year_end_inputs(tmp_path_factory: pytest.TempPathFactory, captured_inputs: _CapturedInputs) -> _CapturedInputs:
    root = tmp_path_factory.mktemp("company-replay-year-end")
    shutil.copytree(captured_inputs.source, DataPaths(root / "source").models)
    return _capture(root, ReplayCalendar(
        REPLAY_CALENDAR.previous_at.replace(month=12, day=30), REPLAY_CLOSE.replace(month=12, day=31),
        tuple(date(2027, 1, day) for day in range(4, 9)),
    ))


def _capture(root: Path, calendar: ReplayCalendar) -> _CapturedInputs:
    # Sealing one signal day validates all eight heads, even for a single-profile replay.
    source = DataPaths(root / "source")
    runtime = RuntimeSettingsFixture()
    source.reference.mkdir(parents=True)
    reference, industry = CompanyReplayReferences(source.reference, calendar)
    (source.reference / "reference.sqlite3").rename(source.reference_database)
    settings = LoadStrategySettings(runtime.strategy_config_path, scoring_profile="v1")
    research, _, _ = CompanyReplayPublications(root, settings, calendar=calendar)
    shutil.copytree(root / "current", source.company.parent)
    report = CaptureCompanyInputs(
        CompanyCaptureCommand(source.root, root / "candidate" / source.company.name, root),
        runtime.config_path.parent,
        SQLitePolicyFixture(),
        lambda: calendar.close - timedelta(hours=1),
        time.monotonic,
        lambda: False,
    )
    assert report.tomorrow_dates == calendar.future[:1]
    assert report.d25_dates == (calendar.future[1:5] if len(calendar.future) >= 5 else ())
    return _CapturedInputs(
        calendar, root / "inputs", source.models, research, reference, industry, report.candidate_adoption_sha256,
    )


def _model(inputs: _CapturedInputs, profile: ScoringProfileId, target: PredictionTarget) -> ModelUse:
    source = inputs.source
    calendar = inputs.calendar
    if target.strategy is Strategy.TOMORROW:
        contract = TomorrowTrainingContract.from_settings(LoadTomorrowFitSettings(RuntimeSettingsFixture().project_root, profile))
        publication = ReadTomorrowPublicationIdentity(source, contract, target, cancel_requested=lambda: False)
    else:
        metadata = ReadD25Metadata(source, profile, cancel_requested=lambda: False)
        assert metadata is not None
        _, publication = metadata
    assert publication is not None and publication.quality is not None
    return ModelUse(
        publication.model_hash,
        publication.quality,
        calendar.close,
        calendar.previous_at,
        calendar.close,
        PredictionDates(target.strategy, calendar.close.date(), calendar.dates),
    )


def _outcomes(root: Path, target: PredictionTarget, signal: str) -> str:
    sessions = REPLAY_DATES[62:63] if target.strategy is Strategy.TOMORROW else REPLAY_DATES[62:]
    return WriteReplayJson(root / "outcomes.jsonl", {
        "trade_date": _DAY.isoformat(), "signal_identity": signal, "strategy": target.strategy.value,
        "prediction_target_bps": target.threshold_bps, "maturity_date": sessions[-1].isoformat(),
        "settled_at": datetime.combine(sessions[-1], REPLAY_CLOSE.timetz()).isoformat(), "source_identity": "paired-prices",
        "outcomes": [
            {
                "code": code,
                "entry": {
                    "trade_date": _DAY.isoformat(), "raw_close": 12, "qfq_close": 12,
                    "suspended": False, "buy_blocked": False,
                },
                "sessions": [
                    {
                        "trade_date": day.isoformat(), "raw_close": 12.60, "raw_reference": 12 if day == sessions[0] else 12.60,
                        "qfq_close": 12.60, "qfq_low": 12, "suspended": False, "sell_blocked": False,
                    }
                    for day in sessions
                ],
            }
            for code in REPLAY_CODES
        ],
    })


def _write_signal(
    tmp_path: Path,
    application_feature_factory: _Factory,
    captured_inputs: _CapturedInputs,
    profile: ScoringProfileId,
    strategy: Strategy,
    *,
    change: _Change | None = None,
    fallback_receipt: datetime | None = None,
    preloaded: Path | None = None,
) -> tuple[CompanyReplayEvidenceReader, PredictionTargets]:
    closed_at = captured_inputs.calendar.close
    day = closed_at.date()
    inputs = shutil.copytree(captured_inputs.directory, tmp_path / "inputs") if preloaded is None else preloaded / "inputs"
    directory = inputs / day.isoformat()
    runtime = LoadRuntimeSettings(directory / "config/runtime.json", offline=True)
    settings = LoadStrategySettings(runtime.strategy_config_path, scoring_profile=profile)
    target = settings.prediction_targets.for_profile(profile, strategy)
    use = _model(captured_inputs, profile, target)
    features = _features(settings, application_feature_factory, captured_inputs, received_at=closed_at)
    native = (TomorrowNativeInput if strategy is Strategy.TOMORROW else D25NativeInput)(
        day, "final_review", "market:2", f"{runtime.config_version}+{settings.strategy_version}",
        closed_at, features, (*REPLAY_CODES[2:], *REPLAY_CODES[:2]), features, 30.0, 30.0,
    )
    policy, scoring = BuildCompanyReplayRuntime(
        directory / "models", runtime.config_path, native, profile, target, use, closed_at, "market:1",
        cancel_requested=lambda: False,
    )
    discovery = closed_at
    if fallback_receipt is not None:
        discovery = closed_at + timedelta(seconds=35)
        features = _features(settings, application_feature_factory, captured_inputs, received_at=fallback_receipt)
        native = replace(
            native, phase="close_fallback", market_features=features, candidate_features=features,
            evaluated_at=discovery + timedelta(seconds=1),
        )
        if change == "suspended":
            features = tuple(replace(row, quote=replace(row.quote, is_suspended=True)) for row in features)
            native = replace(native, market_features=features, requested_codes=(), candidate_features=())
        use = replace(use, quote_as_of=features[0].quote.source_time, generated_at=discovery + timedelta(seconds=3))
        assert scoring.model_scoring is not None
        scoring = _discovery(native, policy, scoring.model_scoring, discovery, "market:1")
    projection = BuildScoredLocal(native, policy, sequence=1, runtime=scoring)
    assert projection.input_quality.publishable, projection.input_quality
    quotes = tuple(row.quote for row in features)
    local = replace(projection.local, model_use=use)
    directed = tuple(row.quote for row in native.candidate_features)
    if change == "omit_directed":
        winners = {seat.code for seat in local.items if seat.selected}
        directed = tuple(quote for quote in quotes if quote.code in winners)
        assert len(directed) == len(quotes) - 1
    projection = replace(
        projection, local=local, discovery_at=discovery, discovery_version="market:1",
        replay_market_quotes=quotes, replay_directed_quotes=directed,
    )
    build = PrepareResearchAuditFactory(
        projection, adoption=captured_inputs.research.replay_adoption, reference=lambda: captured_inputs.reference,
    )
    paths = DataPaths(tmp_path)
    traces = SQLiteFreezeTraceIndex(paths.research(profile), sqlite_policy=SQLitePolicyFixture())
    original = build(local)
    assert original is not None and original.replay_capture is not None
    capture = original.replay_capture
    if change in ("shrink_population", "retime_loser"):
        # Update both input and supplier records before sealing. Internal consistency alone is insufficient.
        winners = {seat.code for seat in local.items if seat.selected}
        loser, = set(REPLAY_CODES) - winners
        if change == "shrink_population":
            remaining = tuple(item for item in features if item.quote.code != loser)
            captured = replace(
                native,
                market_features=remaining,
                requested_codes=tuple(code for code in native.requested_codes if code != loser),
                candidate_features=remaining,
            )
            remaining_quotes = tuple(row.quote for row in remaining)
            capture = replace(capture, native=captured, market_quotes=remaining_quotes, directed_quotes=remaining_quotes)
        else:
            earlier = closed_at - timedelta(microseconds=1)
            changed = tuple(
                replace(row, quote=replace(row.quote, source_time=earlier, received_time=earlier))
                if row.quote.code == loser else row for row in features
            )
            capture = replace(
                capture, native=replace(native, candidate_features=changed), directed_quotes=tuple(row.quote for row in changed),
            )
    elif change == "sequence":
        capture = replace(capture, sequence=capture.sequence + 1)
    elif change == "late_market_risk":
        fact = RiskFact("review", "financial_deterioration", "high", 0, "deepseek", closed_at + timedelta(seconds=10))
        market = (replace(features[0], external_risk_facts=(fact,)), *features[1:])
        capture = replace(capture, native=replace(native, market_features=market))
    elif change in ("market_industry", "directed_industry"):
        # Preserve the supplier's quote and the actual reference, changing only the assembled label.
        mislabeled = (replace(features[0], quote=replace(features[0].quote, industry="I64")), *features[1:])
        altered = (
            replace(native, market_features=mislabeled) if change == "market_industry"
            else replace(native, candidate_features=mislabeled)
        )
        capture = replace(capture, native=altered)
    traces.record(FreezeObservation(BuildFreezeCommitted(local), replace(original, replay_capture=capture)))
    if strategy is Strategy.D25:
        # A hybrid retaining its local actions has its own event and only its parent owns the inputs.
        local = replace(local, stage="hybrid", parent_version=local.version, sequence=2)
        traces.record(FreezeObservation(BuildFreezeCommitted(local), build(local)))
    records = SQLiteFreezeRecords(paths.recommendation(profile) / "freeze.sqlite3", sqlite_policy=SQLitePolicyFixture())
    records.initialize()
    if fallback_receipt is None:
        records.commit(CommittedFreezeRecord(FormalScoredFreeze(local), closed_at, "scheduled"))
    else:
        close = dict(local.input_versions)[f"{strategy.value}_close_evidence"]
        formal = FormalScoredFreeze(local, input_versions=(("official_close", close),))
        records.commit(CommittedFreezeRecord(formal, discovery + timedelta(seconds=6), "close_fallback"))

    reader = CompanyReplayEvidenceReader(tmp_path, sqlite_policy=SQLitePolicyFixture(), cancel_requested=lambda: False)
    audit = reader.inspect_input(day, profile, target)
    assert audit.replay_digest and audit.seats == (0 if change == "suspended" else 6) and audit.population_count == 7, audit
    if preloaded is not None:
        return reader, settings.prediction_targets
    receipt = WriteReplayJson(tmp_path / "qualification.json", {
        "status": "qualified", "point_in_time_parity": True, "failure_reasons": [],
        "terminal_holdout_opened": False, "production_authority": False,
        "sessions": [{
            "trade_date": day.isoformat(), "record_sha256": audit.record_hash, "local_event_sha256": audit.local_event_hash,
            "capture_sha256": audit.replay_digest,
            "candidate_adoption_sha256": captured_inputs.proof,
            "benchmark_sha256": audit.benchmark_sha256,
        }],
    })
    WriteReplayJson(tmp_path / "plan.json", {
        "evidence_kind": "point_in_time", "profile": profile, "strategy": strategy.value,
        "prediction_target_bps": target.threshold_bps, "trade_dates": [day.isoformat()],
        "calendar_dates": [session.isoformat() for session in (day, *captured_inputs.calendar.future)],
        "qualification_sha256": receipt,
        "replays_sha256": None, "outcomes_sha256": None,
    })
    return reader, settings.prediction_targets


def _assert_rejected(reader: CompanyReplayEvidenceReader, targets: PredictionTargets, expected: str) -> None:
    mature = datetime.combine(REPLAY_DATES[-1], REPLAY_CLOSE.timetz())
    with patch.object(company_replay_evidence, "OpenRegularFile", wraps=OpenRegularFile) as opened:
        rejected = ExecuteCompanyReplay(reader, targets, evaluation_at=mature)
    assert rejected.status == "historical_data_insufficient" and rejected.metrics is None
    assert rejected.failure_reasons == (f"{_DAY.isoformat()}:{expected}",)
    assert opened.call_count and all(call.args[0].name != "outcomes.jsonl" for call in opened.call_args_list)


def test_provisional_market_blocks_new_and_existing_plans_before_prices(
    tmp_path: Path, application_feature_factory: _Factory, captured_inputs: _CapturedInputs,
    capsys: pytest.CaptureFixture[str],
) -> None:
    reader, targets = _write_signal(tmp_path, application_feature_factory, captured_inputs, "v1", Strategy.D25)
    args = [
        "--config", str(RuntimeSettingsFixture().project_root / "config/runtime.json"),
        "research-company-replay", "--evidence-dir", str(tmp_path),
    ]
    reason = "market_close_quote_provisional"
    audit = reader.inspect_input(_DAY, "v1", targets.for_profile("v1", Strategy.D25))
    assert audit.replay_quotes and audit.replay_quotes.provisional_market_features == 7
    assert reason in audit.strict_close_gaps
    plan_path = tmp_path / "plan.json"
    plan = json.loads(plan_path.read_bytes())
    pins = ["a" * 64, "b" * 64]
    with (
        patch.object(company_replay_history, "ReplayHistory", side_effect=AssertionError("read price history")),
        patch.object(CompanyReplayEvidenceReader, "_read_real_outcomes", side_effect=AssertionError("read outcomes")),
    ):
        for extra in ([], ["--prepare-outcomes", pins[0]], ["--evaluate-outcomes", *pins]):
            assert Main([*args, *extra]) == 1
            denied = json.loads(capsys.readouterr().out)
            assert reason in denied["failure_reasons"]
            assert denied["replays_sha256"] is denied["diagnostics"] is None
        WriteReplayJson(plan_path, {**plan, "replays_sha256": pins[0], "outcomes_sha256": pins[1]})
        assert Main(args) == 1
        assert reason in json.loads(capsys.readouterr().out)["failure_reasons"]
        # A caller with an incorrectly cleared audit cannot alter the attached market rows.
        altered = replace(audit, replay_quotes=replace(audit.replay_quotes, provisional_market_features=0))
        failed = reader.read_point_in_time(reader.inspect(), (altered,), evaluation_at=REPLAY_CLOSE)
        assert failed.failure_reasons == (f"{_DAY.isoformat()}:{reason}",)
        receipt = tmp_path / "qualification.json"
        for path in (plan_path, receipt):
            path.rename(path.with_suffix(".fixture"))
        assert Main([*args, "--prepare-plan", "v1", "d25", "--signal", _DAY.isoformat(), captured_inputs.proof]) == 1
        assert f"{_DAY.isoformat()}:{reason}" in json.loads(capsys.readouterr().out)["failure_reasons"]
        assert not receipt.exists() and not plan_path.exists() and not (tmp_path / "outcomes.jsonl").exists()


@pytest.fixture
def synthetic_market_admission(monkeypatch: pytest.MonkeyPatch) -> None:
    """Isolate downstream checks. The unmodified seven-quote batch fails live admission above."""
    monkeypatch.setattr(company_replay_quotes, "IsProvisionalClose", lambda quote, at: False)


def _history(tmp_path: Path, dates: tuple[date, ...], mature: datetime, *, prices: tuple[float, ...]) -> str:
    context = HistorySupplierContext(
        BaoStockCalendar(dates),
        tuple(ListedSecurity(
            code, "测试", "main" if code.startswith("6") else "chinext", REPLAY_LISTED, None, "fixture",
        ) for code in REPLAY_CODES),
        BaoStockSourceVersions("1", "3.10", ()),
        st_evidence=tuple(HistoryStEvidence(code, dates[0], "unknown") for code in REPLAY_CODES),
    )
    cells = tuple(
        DailyPriceCell(code, day, price=price) for day, price in zip(dates, prices, strict=True) for code in REPLAY_CODES
    )
    return PublishHistoryFixture(tmp_path / "history", context, cells, mature).content_hash


@pytest.mark.usefixtures("synthetic_market_admission")
def test_prepare_only_after_blind_verification_and_reopen_immutable_settlement(
    tmp_path: Path,
    application_feature_factory: _Factory,
    captured_inputs: _CapturedInputs,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    reader, targets = _write_signal(tmp_path, application_feature_factory, captured_inputs, "v1", Strategy.D25)
    digest = ExecuteCompanyReplay(reader, targets, evaluation_at=REPLAY_CLOSE).replays_sha256
    assert digest
    args = [
        "--config", str(RuntimeSettingsFixture().project_root / "config/runtime.json"),
        "research-company-replay", "--evidence-dir", str(tmp_path), "--prepare-outcomes",
    ]
    dates = REPLAY_DATES[61:]
    mature = datetime.combine(dates[-1], REPLAY_CLOSE.timetz())
    plan_path = tmp_path / "plan.json"
    receipt_path = tmp_path / "qualification.json"
    for source in (plan_path, receipt_path):
        source.rename(source.with_suffix(".fixture"))
    create = [*args[:-1], "--prepare-plan", "v1", "d25", "--signal", _DAY.isoformat()]
    monkeypatch.setattr(bootstrap, "_utc_now", lambda: REPLAY_CLOSE)
    assert Main([*create, "0" * 64]) == 1
    assert json.loads(capsys.readouterr().out)["failure_reasons"] == [f"{_DAY.isoformat()}:replay_company_evidence_mismatch"]
    assert not plan_path.exists() and not receipt_path.exists()
    for extra in (
        ["--audit-settlements", _DAY.isoformat()], ["--signal", _DAY.isoformat(), captured_inputs.proof],
        ["--audit-dates", _DAY.isoformat()], ["--evaluate-outcomes", digest, digest],
    ):
        assert Main([*create, captured_inputs.proof, *extra]) == 2
        capsys.readouterr()
    with patch.object(CompanyReplayEvidenceReader, "_read_real_outcomes", side_effect=AssertionError("opened settlement")):
        assert Main([*create, captured_inputs.proof]) == 0
    sealed = json.loads(capsys.readouterr().out)
    assert sealed["replays_sha256"] == digest and sealed["diagnostics"] is None
    assert sealed["plan_sha256"] == hashlib.sha256(plan_path.read_bytes()).hexdigest()
    assert sealed["qualification_sha256"] == hashlib.sha256(receipt_path.read_bytes()).hexdigest()
    assert sealed["input_audits"][0]["prediction_dates"] == [day.isoformat() for day in dates[2:]]
    assert sealed["input_audits"][0]["strict_close_gaps"] == []
    assert json.loads(plan_path.read_bytes())["calendar_dates"] == [day.isoformat() for day in dates]
    assert Main([*create, captured_inputs.proof]) == 2
    capsys.readouterr()
    monkeypatch.setattr(bootstrap, "_utc_now", lambda: mature - timedelta(microseconds=1))
    assert Main([*args, digest]) == 1
    assert json.loads(capsys.readouterr().out)["failure_reasons"] == ["replay_not_mature"]
    monkeypatch.setattr(bootstrap, "_utc_now", lambda: mature)
    assert Main([*args, "0" * 64]) == 1
    assert json.loads(capsys.readouterr().out)["failure_reasons"] == ["blind_replay_digest_mismatch"]
    for extra in (["--audit-dates", _DAY.isoformat()], ["--capture-candidate", "unused"]):
        assert Main([*args, digest, *extra]) == 2
        capsys.readouterr()
    path = tmp_path / "outcomes.jsonl"
    assert not path.exists()
    source_identity = _history(tmp_path, dates, mature, prices=(12.0, 12.6, 12.6, 12.6, 12.6, 12.6))
    indirect = tmp_path.parent / f"{tmp_path.name}-indirect"
    indirect.symlink_to(tmp_path, target_is_directory=True)
    previous_output = tmp_path.parent / f"{tmp_path.name}-blind.json"
    previous_output.write_text(json.dumps(sealed))
    assert Main([*args, digest, "--output", str(previous_output)]) == 2
    assert not path.exists() and json.loads(previous_output.read_bytes()) == sealed
    capsys.readouterr()
    assert Main([*args[:-2], str(indirect), "--prepare-outcomes", digest]) == 2
    assert not path.exists()
    capsys.readouterr()
    assert Main([*args, digest]) == 0
    prepared = json.loads(capsys.readouterr().out)
    content = path.read_bytes()
    assert prepared["status"] == "point_in_time_outcomes_prepared" and prepared["diagnostics"] is None
    assert prepared["outcomes_sha256"] == hashlib.sha256(content).hexdigest()
    raw = json.loads(content)
    assert raw["source_identity"] == source_identity
    assert tuple(row["code"] for row in raw["outcomes"]) == REPLAY_CODES
    assert all("atr20_qfq" not in row["entry"] and len(row["sessions"]) == 5 for row in raw["outcomes"])
    assert Main([*args, digest]) == 2 and path.read_bytes() == content
    capsys.readouterr()
    plan = json.loads((tmp_path / "plan.json").read_bytes())
    assert plan["replays_sha256"] is plan["outcomes_sha256"] is None
    evaluate = [*args[:-1], "--evaluate-outcomes"]
    with patch.object(CompanyReplayEvidenceReader, "_read_real_outcomes", side_effect=AssertionError("unverified replay")):
        assert Main([*evaluate, "0" * 64, prepared["outcomes_sha256"]]) == 1
        assert json.loads(capsys.readouterr().out)["failure_reasons"] == ["blind_replay_digest_mismatch"]
    assert Main([*evaluate, digest, "0" * 64]) == 2
    capsys.readouterr()
    assert Main([*evaluate, digest, prepared["outcomes_sha256"]]) == 0
    evaluated = json.loads(capsys.readouterr().out)
    assert evaluated["status"] == "point_in_time_diagnostics_completed" and evaluated["diagnostics"]
    assert evaluated["outcomes_sha256"] == prepared["outcomes_sha256"]
    assert hashlib.sha256(plan_path.read_bytes()).hexdigest() == sealed["plan_sha256"]
    assert hashlib.sha256(receipt_path.read_bytes()).hexdigest() == sealed["qualification_sha256"]
    plan.update(replays_sha256=digest, outcomes_sha256=prepared["outcomes_sha256"])
    WriteReplayJson(tmp_path / "plan.json", plan)
    report = ExecuteCompanyReplay(reader, targets, evaluation_at=mature)
    assert report.status == "point_in_time_diagnostics_completed" and report.metrics
    assert report.metrics.seats[0].mean_six_slot_net_excess_returns == pytest.approx((-0.002, -0.005, -0.01))


@pytest.mark.parametrize(
    ("change", "issue"),
    (
        ("omit_directed", "replay_directed_input_missing"),
        ("shrink_population", "replay_capture_population_mismatch"),
        ("retime_loser", "replay_capture_evaluation_mismatch"),
        ("sequence", "replay_capture_identity_mismatch"),
    ),
)
def test_inconsistent_capture_blocks_even_with_all_six_original_seats(
    tmp_path: Path,
    application_feature_factory: _Factory,
    captured_inputs: _CapturedInputs,
    change: _Change,
    issue: str,
) -> None:
    reader, targets = _write_signal(
        tmp_path, application_feature_factory, captured_inputs, "v3", Strategy.TOMORROW, change=change,
    )
    audit = ExecuteCompanyReplay(
        reader, targets, evaluation_at=REPLAY_CLOSE, audit_dates=(_DAY,), audit_population=("v3", Strategy.TOMORROW),
    )
    assert audit.input_audits[0].replay_issue == issue
    assert issue in audit.failure_reasons
    # A caller claiming a prior blind seal must still produce every required quote on the second pass.
    plan = json.loads((tmp_path / "plan.json").read_bytes())
    WriteReplayJson(tmp_path / "plan.json", {**plan, "replays_sha256": "a" * 64, "outcomes_sha256": "b" * 64})
    _assert_rejected(reader, targets, issue)


@pytest.mark.parametrize("profile", SCORING_PROFILE_IDS)
@pytest.mark.parametrize("strategy", (Strategy.TOMORROW, Strategy.D25))
def test_fallback_checks_actual_decisions_but_cannot_unlock_settlement(
    tmp_path: Path,
    application_feature_factory: _Factory,
    captured_inputs: _CapturedInputs,
    profile: ScoringProfileId,
    strategy: Strategy,
    capsys: pytest.CaptureFixture[str],
) -> None:
    reader, targets = _write_signal(
        tmp_path, application_feature_factory, captured_inputs, profile, strategy,
        fallback_receipt=REPLAY_CLOSE + timedelta(seconds=30),
    )
    args = [
        "--config", str(RuntimeSettingsFixture().project_root / "config/runtime.json"),
        "research-company-replay", "--evidence-dir", str(tmp_path),
        "--audit-dates", _DAY.isoformat(), "--audit-population", profile, strategy.value, "--verify-fallback",
    ]
    with (
        patch.object(CompanyReplayEvidenceReader, "_read_document", side_effect=AssertionError("opened plan")),
        patch.object(CompanyReplayEvidenceReader, "read_point_in_time", side_effect=AssertionError("opened settlement")),
    ):
        assert Main([*args, captured_inputs.proof]) == 1
        report = json.loads(capsys.readouterr().out)
        assert report["status"] == "historical_data_insufficient"
        assert report["diagnostics"] is report["replays_sha256"] is None and report["blind_days"] == []
        audit, = report["input_audits"]
        assert "fallback_record_not_strict" in audit["strict_close_gaps"]
        assert "supplier_batch_after_close" in audit["strict_close_gaps"]
        assert audit["live_market_collection"] == "no_provisional_quotes"
        assert "quotes_received_after_close" in audit["failure_reasons"]
        assert "model_quote_after_close" in audit["model_evidence_gaps"]
        verification = audit["fallback_check"]
        assert verification["status"] == "decisions_reproduced", verification
        assert verification["settlement_eligible"] is False and verification["prediction_dates"]
        baseline, risk, financial, combined = verification["selections"]
        assert "600001" in baseline["fixed"] and "600001" not in risk["fixed"]
        assert baseline["fixed"] == financial["fixed"] and risk["fixed"] == combined["fixed"]
        assert Main([*args, "0" * 64]) == 1
        mismatch = json.loads(capsys.readouterr().out)["input_audits"][0]["fallback_check"]
        assert mismatch["failure_reason"] == "replay_company_evidence_mismatch" and not mismatch["selections"]
        if profile == "v1":
            assert Main([
                *args[:5], "--prepare-plan", profile, strategy.value, "--signal", _DAY.isoformat(), captured_inputs.proof,
            ]) == 1
            denied = json.loads(capsys.readouterr().out)
            assert f"{_DAY.isoformat()}:fallback_record_not_strict" in denied["failure_reasons"]
            assert denied["replays_sha256"] is None
            future = ExecuteCompanyReplay(
                reader, targets, evaluation_at=REPLAY_CLOSE, audit_dates=(_DAY,),
                audit_population=(profile, strategy), fallback_adoption_sha256=captured_inputs.proof,
            )
            check = future.input_audits[0].fallback_check
            assert check and check.failure_reason == "fallback_commit_in_future"
            adoption_path = tmp_path / "inputs" / _DAY.isoformat() / "candidate/adoption.json"
            adoption = json.loads(adoption_path.read_bytes())
            adoption["adopted_at"] = REPLAY_CLOSE.isoformat()
            assert Main([*args, WriteReplayJson(adoption_path, adoption)]) == 1
            late = json.loads(capsys.readouterr().out)["input_audits"][0]["fallback_check"]
            assert late["failure_reason"] == "replay_company_evidence_mismatch" and not late["selections"]
    with patch.object(reader, "read_point_in_time", side_effect=AssertionError("late input admitted")):
        strict = ExecuteCompanyReplay(reader, targets, evaluation_at=REPLAY_CLOSE + timedelta(days=10))
    assert strict.status == "historical_data_insufficient" and strict.input_audits[0].fallback_check is None
    assert strict.replays_sha256 is None and strict.metrics is None and not strict.blind_days


@pytest.mark.usefixtures("synthetic_market_admission")
def test_blind_replay_verifies_industry_even_when_a_directed_quote_replaces_the_market_row(
    tmp_path: Path, application_feature_factory: _Factory, captured_inputs: _CapturedInputs,
) -> None:
    reader, targets = _write_signal(
        tmp_path, application_feature_factory, captured_inputs, "v1", Strategy.TOMORROW, change="market_industry",
    )
    _assert_rejected(reader, targets, "replay_reference_mismatch")


@pytest.mark.parametrize("change", ("late_market_risk", "directed_industry", "suspended"))
def test_fallback_checks_all_original_market_rows(
    tmp_path: Path, application_feature_factory: _Factory, captured_inputs: _CapturedInputs, change: _Change,
) -> None:
    reader, targets = _write_signal(
        tmp_path, application_feature_factory, captured_inputs, "v1", Strategy.TOMORROW, change=change,
        fallback_receipt=REPLAY_CLOSE + timedelta(seconds=30),
    )
    report = ExecuteCompanyReplay(
        reader, targets, evaluation_at=REPLAY_CLOSE + timedelta(minutes=1), audit_dates=(_DAY,),
        audit_population=("v1", Strategy.TOMORROW), fallback_adoption_sha256=captured_inputs.proof,
    )
    audit, = report.input_audits
    check = audit.fallback_check
    assert check is not None
    if change == "late_market_risk":
        assert "risk_facts_after_close" not in audit.failure_reasons
        assert check.failure_reason == "replay_risk_fact_after_cut"
        assert not check.selections
    elif change == "directed_industry":
        assert check.failure_reason == "replay_reference_mismatch" and not check.selections
    else:
        assert check.failure_reason is None, audit
        assert len(check.selections) == 4 and all(not arm.fixed for arm in check.selections)
    assert not report.blind_days and report.replays_sha256 is None


@pytest.mark.parametrize("strategy", (Strategy.TOMORROW, Strategy.D25))
def test_lock_actual_fallback_lists_before_checking_mature_predictions_only(
    tmp_path: Path, application_feature_factory: _Factory, captured_inputs: _CapturedInputs,
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, strategy: Strategy,
) -> None:
    _write_signal(
        tmp_path, application_feature_factory, captured_inputs, "v1", strategy,
        fallback_receipt=REPLAY_CLOSE + timedelta(seconds=30),
    )
    args = [
        "--config", str(RuntimeSettingsFixture().project_root / "config/runtime.json"),
        "research-company-replay", "--evidence-dir", str(tmp_path),
        "--audit-dates", _DAY.isoformat(), "--audit-population", "v1", strategy.value,
        "--verify-fallback", captured_inputs.proof,
    ]
    lock = [*args, "--lock-predictions"]
    at = REPLAY_CLOSE + timedelta(minutes=1)
    dates = REPLAY_DATES[61:63] if strategy is Strategy.TOMORROW else REPLAY_DATES[61:]
    mature = datetime.combine(dates[-1], REPLAY_CLOSE.timetz())
    monkeypatch.setattr(bootstrap, "_utc_now", lambda: at)
    path = tmp_path / f"predictions-{_DAY.isoformat()}-v1-{strategy.value}.json"
    with (
        patch.object(company_replay_history, "ReplayHistory", side_effect=AssertionError("opened prices too early")),
        patch.object(CompanyReplayEvidenceReader, "read_point_in_time", side_effect=AssertionError("strict admission")),
    ):
        for invalid in (lock[:-3] + ["--lock-predictions"], [*lock, "--check-predictions", "0" * 64]):
            assert Main(invalid) == 2
            capsys.readouterr()
        assert not path.exists()
        assert Main(lock) == 0
        locked = json.loads(capsys.readouterr().out)
        assert locked["status"] == "fallback_predictions_locked"
        first = locked["input_audits"][0]
        assert "fallback_record_not_strict" in first["strict_close_gaps"]
        review = first["fallback_check"]["prediction_review"]
        assert review["source_identity"] is None and "groups" not in review
        content = path.read_bytes()
        digest = hashlib.sha256(content).hexdigest()
        assert review["lock_sha256"] == digest
        assert json.loads(content)["committed_at"] == first["committed_at"]
        at += timedelta(minutes=1)
        assert Main(lock) == 0 and path.read_bytes() == content
        capsys.readouterr()
        check = [*args, "--check-predictions", digest]
        at = mature - timedelta(microseconds=1)
        assert Main(check) == 1
        assert "prediction_window_not_mature" in capsys.readouterr().out
        at = mature
        assert Main(lock) == 1
        assert "prediction_lock_outside_signal_day" in capsys.readouterr().out
        assert Main([*check[:-1], "0" * 64]) == 1
        assert "prediction_lock_mismatch" in capsys.readouterr().out
        altered = json.loads(content)
        altered["selections"][0]["fixed"].reverse()
        forged = WriteReplayJson(path, altered)
        assert Main([*check[:-1], forged]) == 1
        assert "prediction_lock_mismatch" in capsys.readouterr().out
        path.write_bytes(content)
    prices = (12.0, 11.4) if strategy is Strategy.TOMORROW else (12.0, 12.6, 12.6, 12.6, 12.6, 12.6)
    identity = _history(tmp_path, dates, mature, prices=prices)
    with patch.object(CompanyReplayEvidenceReader, "read_point_in_time", side_effect=AssertionError("strict admission")):
        assert Main(check) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["status"] == "fallback_predictions_checked"
    assert report["diagnostics"] is report["replays_sha256"] is None and not report["quality_accepted"]
    result = report["input_audits"][0]["fallback_check"]
    assert not result["settlement_eligible"] and result["selections"] == first["fallback_check"]["selections"]
    assert result["prediction_review"]["source_identity"] == identity
    groups = result["prediction_review"]["groups"]
    assert len(groups) == 4
    for group, original in zip(groups, result["selections"], strict=True):
        assert [seat["code"] for seat in group["seats"]] == original["fixed"]
        assert group["unknown_hits"] == group["unknown_changes"] == 0
        assert group["hits"] == (len(original["fixed"]) if strategy is Strategy.D25 else 0)
        assert group["down_five"] == (len(original["fixed"]) if strategy is Strategy.TOMORROW else 0)
    assert path.read_bytes() == content and not (tmp_path / "outcomes.jsonl").exists()


@pytest.mark.parametrize("profile", SCORING_PROFILE_IDS)
@pytest.mark.parametrize("strategy", (Strategy.TOMORROW, Strategy.D25))
def test_year_end_fallback_prediction_window_reads_both_price_partitions_at_maturity(
    tmp_path: Path, application_feature_factory: _Factory, year_end_inputs: _CapturedInputs,
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, profile: ScoringProfileId, strategy: Strategy,
) -> None:
    close = year_end_inputs.calendar.close
    _write_signal(
        tmp_path, application_feature_factory, year_end_inputs, profile, strategy,
        fallback_receipt=close + timedelta(seconds=30),
    )
    args = [
        "--config", str(RuntimeSettingsFixture().project_root / "config/runtime.json"),
        "research-company-replay", "--evidence-dir", str(tmp_path),
        "--audit-dates", "2026-12-31", "--audit-population", profile, strategy.value,
        "--verify-fallback", year_end_inputs.proof,
    ]
    tomorrow = strategy is Strategy.TOMORROW
    future = tuple(date(2027, 1, day) for day in range(4, 5 if tomorrow else 9))
    mature = datetime.combine(future[-1], close.timetz())
    at = close + timedelta(minutes=1)
    monkeypatch.setattr(bootstrap, "_utc_now", lambda: at)
    path = tmp_path / f"predictions-2026-12-31-{profile}-{strategy.value}.json"
    with patch.object(company_replay_history, "ReplayHistory", side_effect=AssertionError("opened prices too early")):
        assert Main([*args, "--lock-predictions"]) == 0
        locked = json.loads(capsys.readouterr().out)
        assert locked["status"] == "fallback_predictions_locked"
        content = path.read_bytes()
        seal = json.loads(content)
        assert seal["calendar_window"] == [day.isoformat() for day in future]
        assert seal["prediction_dates"] == (["2027-01-04"] if tomorrow else seal["calendar_window"][1:])
        check = [*args, "--check-predictions", hashlib.sha256(content).hexdigest()]
        at = mature - timedelta(microseconds=1)
        assert Main(check) == 1
        assert "prediction_window_not_mature" in capsys.readouterr().out

    # Day one loses 5% and day five is flat. The four D25 closes average exactly 1% above the December anchor.
    prices = (12.0, 11.4, 12.24, 12.12, 12.12, 12.0)
    dates = (close.date(), *future)
    identity = _history(tmp_path, dates, mature, prices=prices[:len(dates)])
    assert all((tmp_path / "history" / f"prices_{year}.sqlite3").is_file() for year in (2026, 2027))
    at = mature
    assert Main(check) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["status"] == "fallback_predictions_checked"
    assert report["diagnostics"] is report["replays_sha256"] is None
    result = report["input_audits"][0]["fallback_check"]
    assert not result["settlement_eligible"] and result["prediction_dates"] == seal["prediction_dates"]
    review = result["prediction_review"]
    assert review["source_identity"] == identity and review["lock_sha256"] == check[-1]
    assert len(review["groups"]) == 4
    for group, original in zip(review["groups"], seal["selections"], strict=True):
        assert group["arm"] == original["arm"] and group["seats"]
        assert [seat["code"] for seat in group["seats"]] == original["fixed"]
        for seat in group["seats"]:
            assert seat["close_return_pct"] == (-5 if tomorrow else 1)
            assert seat["hit"] is (not tomorrow) and seat["down_five"] is tomorrow
    assert path.read_bytes() == content and not (tmp_path / "outcomes.jsonl").exists()


def test_daily_capture_locks_each_arriving_fallback_and_checks_from_saved_copies(
    tmp_path: Path, application_feature_factory: _Factory, year_end_inputs: _CapturedInputs,
) -> None:
    calendar = year_end_inputs.calendar
    day = calendar.close.date()
    at = calendar.close - timedelta(hours=1)
    source = DataPaths(shutil.copytree(year_end_inputs.source.parent, tmp_path / "source"))
    directory = tmp_path / "daily"
    history = tmp_path / "isolated-history"
    evidence = DailyCompanyEvidence(
        source.root, year_end_inputs.directory.parent / "candidate" / source.company.name,
        RuntimeSettingsFixture().config_path.parent, history_root=history, sqlite_policy=SQLitePolicyFixture(),
        now=lambda: at, monotonic=time.monotonic, cancel_requested=lambda: False,
    )
    assert evidence.is_trading_day(day) and not evidence.is_trading_day(date(2027, 1, 2))
    with pytest.raises(CompanyCaptureError, match="calendar_unavailable"):
        evidence.is_trading_day(date(2027, 1, 11))
    directory.mkdir()
    captured = PredictionJournal(directory, lambda: at, LoadPredictionTargets).capture(day, evidence.capture)
    directory = captured.directory
    assert captured.day == day and captured.adoption == year_end_inputs.proof
    assert captured.tomorrow == calendar.future[:1] and captured.d25 == calendar.future[1:]
    at = calendar.close + timedelta(minutes=1)
    receipt = calendar.close + timedelta(seconds=30)
    reader, targets = _write_signal(
        source.root, application_feature_factory, year_end_inputs, "v1", Strategy.TOMORROW,
        fallback_receipt=receipt, preloaded=directory,
    )
    tomorrow = targets.for_profile("v1", Strategy.TOMORROW)
    d25 = targets.for_profile("v1", Strategy.D25)
    first = directory / "signals" / "2026-12-31-v1-tomorrow"
    second = first.with_name("2026-12-31-v1-d25")
    near = PredictionGroup(captured, "v1", tomorrow)
    far = PredictionGroup(captured, "v1", d25)
    assert evidence.lock(far).failure_reason == "freeze_missing"
    assert not second.exists()
    audit = reader.inspect_input(day, "v1", tomorrow)
    attachment = source.research("v1") / "replay" / f"{day.isoformat()}-{audit.replay_digest}.bin"
    pending = attachment.rename(attachment.with_suffix(".pending"))
    assert evidence.lock(near).failure_reason == "replay_capture_missing"
    assert not first.exists()
    pending.rename(attachment)
    with ProcessLock(first.with_name(f".{first.name}.lock")):
        assert evidence.lock(near).failure_reason == "prediction_lock_busy"
    with patch.object(company_replay_history, "ReplayHistory", side_effect=AssertionError("opened prices before maturity")):
        # The complete, valid files reproduce today's freeze. They must also match the earlier receipt.
        for prior in (replace(near.publication, model_hash="1" * 64), replace(near.publication, metadata_hash="2" * 64)):
            models = tuple(prior if m == near.publication else m for m in captured.models)
            substituted = replace(near, session=replace(captured, models=models))
            assert evidence.lock(substituted).failure_reason == "replay_model_or_configuration_mismatch"
            assert not first.exists()
        for prior_session, issue in (
            (replace(captured, reference_identity="a" * 64), "replay_reference_mismatch"),
            (replace(captured, current_company="b" * 64), "replay_company_evidence_mismatch"),
            (replace(captured, candidate_company="c" * 64), "replay_company_evidence_mismatch"),
        ):
            assert evidence.lock(replace(near, session=prior_session)).failure_reason == issue
            assert not first.exists()
        locked = evidence.lock(near)
        review = locked.prediction_review
        assert review is not None and not review.predictions, locked.failure_reason
        path = first / "predictions-2026-12-31-v1-tomorrow.json"
        content = path.read_bytes()
        assert hashlib.sha256(content).hexdigest() == review.lock_sha256
        # Keep the WAL open while the other strategy commits to this same profile.
        freeze = source.recommendation("v1") / "freeze.sqlite3"
        with SQLiteSession(freeze, SQLiteConnectionOptions(journal_mode="WAL"), sqlite_policy=SQLitePolicyFixture()):
            _write_signal(
                source.root, application_feature_factory, year_end_inputs, "v1", Strategy.D25,
                fallback_receipt=receipt, preloaded=directory,
            )
            assert Path(f"{freeze}-wal").stat().st_size > 0
            later = evidence.lock(far)
        d25_review = later.prediction_review
        assert d25_review is not None and second.exists(), later.failure_reason
        source.root.rename(tmp_path / "retired")
        assert evidence.lock(near) == locked
        assert path.read_bytes() == content
        assert evidence.check(near, "0" * 64).failure_reason == "prediction_lock_mismatch"
        at = datetime.combine(calendar.future[0], calendar.close.timetz())
        premature = evidence.check(far, d25_review.lock_sha256)
        assert premature.failure_reason == "prediction_window_not_mature"
    at = datetime.combine(calendar.future[-1], calendar.close.timetz())
    identity = _history(history, (day, *calendar.future), at, prices=(12.0, 11.4, 12.24, 12.12, 12.12, 12.0))
    for group, pin, gain in ((near, review.lock_sha256, -5), (far, d25_review.lock_sha256, 1)):
        verified = evidence.check(group, pin)
        result = verified.prediction_review
        assert result is not None and result.source_identity == identity, verified.failure_reason
        assert result.predictions and all(item.close_return_pct == gain for item in result.predictions)
    assert path.read_bytes() == content and not (directory / "outcomes.jsonl").exists()
    at = datetime.combine(calendar.future[0], calendar.close.timetz()) - timedelta(hours=1)
    with pytest.raises(CompanyCaptureError, match="calendar_unavailable"):
        evidence.is_trading_day(at.date())
    (tmp_path / "retired").rename(source.root)
    assert evidence.is_trading_day(at.date())
    with pytest.raises(CompanyCaptureError, match="candidate_capture_reference_missing"):
        evidence.capture(tmp_path / "next-day")


def test_only_tomorrow_locks_when_the_original_d25_calendar_is_short(
    tmp_path: Path, application_feature_factory: _Factory, captured_inputs: _CapturedInputs,
) -> None:
    calendar = ReplayCalendar(
        REPLAY_CALENDAR.previous_at.replace(month=12, day=25), REPLAY_CLOSE.replace(month=12, day=28),
        tuple(date(2026, 12, n) for n in (29, 30, 31)),
    )
    day = calendar.close.date()
    at = calendar.close - timedelta(hours=1)
    source = DataPaths(tmp_path / "source")
    shutil.copytree(captured_inputs.source, source.models)
    inputs = _capture(tmp_path, calendar)
    journal = tmp_path / "daily"
    journal.mkdir()
    history = tmp_path / "independent"
    evidence = DailyCompanyEvidence(
        source.root, tmp_path / "candidate" / source.company.name, RuntimeSettingsFixture().config_path.parent,
        history_root=history, sqlite_policy=SQLitePolicyFixture(), now=lambda: at, monotonic=time.monotonic,
        cancel_requested=lambda: False,
    )

    def run(tomorrow_status: str, d25_status: str) -> None:
        report = RunDailyPredictions(
            evidence, PredictionJournal(journal, lambda: at, LoadPredictionTargets),
            now=lambda: at, cancel_requested=lambda: False,
        )
        rows = [row for row in report.progress if row.day == day and row.profile is not None]
        assert len(rows) == 8
        for row in rows:
            if row.strategy is Strategy.TOMORROW:
                assert row.status == tomorrow_status and row.reason is None and row.maturity == calendar.future[0]
            else:
                assert row.strategy is Strategy.D25 and row.status == d25_status
                assert row.reason == "prediction_window_missing" and row.digest is None and row.maturity is None

    run("awaiting_close", "blocked")
    session = PredictionJournal(journal, lambda: at, LoadPredictionTargets).read(day)
    assert session is not None and session.tomorrow == calendar.future[:1] and session.d25 == ()
    at = calendar.close + timedelta(minutes=1)
    for profile in SCORING_PROFILE_IDS:
        for strategy in (Strategy.TOMORROW, Strategy.D25):
            reader, targets = _write_signal(
                source.root, application_feature_factory, inputs, profile, strategy,
                fallback_receipt=calendar.close + timedelta(seconds=30), preloaded=session.directory,
            )
            audit = reader.inspect_input(day, profile, targets.for_profile(profile, strategy))
            assert audit.prediction_dates == (calendar.future[:1] if strategy is Strategy.TOMORROW else ())
            assert ("frozen_prediction_dates_missing" in audit.strict_close_gaps) is (strategy is Strategy.D25)
    run("locked", "blocked")
    group = PredictionGroup(session, "v1", session.targets.v1.d25)
    assert evidence.lock(group).failure_reason == "prediction_window_missing"

    # A later publication is available in the source, but the journal must still use the original capture.
    reference = SQLiteReferenceIndex(source.reference_database, sqlite_policy=SQLitePolicyFixture())
    old = reference.read()
    assert old is not None
    january = date(2027, 1, 4), date(2027, 1, 5)
    extended = replace(old, open_dates=(*calendar.dates, *january), checked_at=at)
    reference.publish(extended, old.st_evidence, completion_clock=lambda: at)
    assert reference.read() == extended
    assert PredictionDates(Strategy.D25, day, extended.open_dates) == (*calendar.future[1:], *january)
    run("awaiting_maturity", "blocked")
    at = datetime.combine(calendar.future[1], calendar.close.timetz())
    _history(history, (day, calendar.future[0]), at, prices=(12.0, 11.4))
    run("checked", "missed")
    assert PredictionJournal(journal, lambda: at, LoadPredictionTargets).read(day) == session
    for profile in SCORING_PROFILE_IDS:
        # The process guard may exist even though no D25 prediction was sealed.
        assert not (session.directory / "signals" / f"{day}-{profile}-d25").exists()
        for subdirectory in ("pins", "checks"):
            root = session.directory / subdirectory
            assert (root / f"{day}-{profile}-tomorrow.json").is_file()
            assert not list(root.glob(f"{day}-{profile}-d25*.json"))


def test_daily_predictions_cli_resumes_a_late_group_and_checks_both_maturities(
    tmp_path: Path, application_feature_factory: _Factory, year_end_inputs: _CapturedInputs,
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    calendar = year_end_inputs.calendar
    day = calendar.close.date().isoformat()
    project = tmp_path / "project"
    config = shutil.copytree(year_end_inputs.directory / day / "config", project / "config")
    (config / "private.json").write_bytes(b"{}")
    source = shutil.copytree(year_end_inputs.source.parent, project / "data")
    candidate = year_end_inputs.directory.parent / "candidate" / "company_published.sqlite3"
    evidence, history = tmp_path / "daily", tmp_path / "history-copy"
    history.mkdir()
    directory = evidence / day
    args = [
        "--config", str(config / "runtime.json"), "research-predictions", "--evidence-dir", str(evidence),
        "--candidate", str(candidate), "--history-root", str(history),
    ]
    at = calendar.close - timedelta(hours=1)
    monkeypatch.setattr(bootstrap, "_utc_now", lambda: at)

    def run(code: int) -> list[dict[str, object]]:
        assert Main(args) == code
        report = json.loads(capsys.readouterr().out)
        assert report["status"] == ("daily_predictions_ready" if code == 0 else "daily_predictions_incomplete")
        return [row for row in report["progress"] if row["day"] == day and row["profile"] is not None]

    def freeze(profile: ScoringProfileId, strategy: Strategy) -> None:
        _write_signal(
            source, application_feature_factory, year_end_inputs, profile, strategy,
            fallback_receipt=calendar.close + timedelta(seconds=30), preloaded=directory,
        )

    with patch.object(company_replay_history, "ReplayHistory", side_effect=AssertionError("opened prices before maturity")):
        waiting = run(0)
        assert len(waiting) == 8 and all(row["status"] == "awaiting_close" for row in waiting)
        at = calendar.close + timedelta(minutes=1)
        for profile in SCORING_PROFILE_IDS:
            freeze(profile, Strategy.TOMORROW)
            if profile != "v5":
                freeze(profile, Strategy.D25)
        partial = run(1)
        assert len(partial) == 8 and sum(row["status"] == "locked" for row in partial) == 7
        late, = (row for row in partial if row["status"] == "blocked")
        assert (late["profile"], late["strategy"], late["reason"]) == ("v5", "d25", "freeze_missing")
        freeze("v5", Strategy.D25)
        at += timedelta(minutes=1)
        resumed = run(0)
        assert len(resumed) == 8 and sum(row["status"] == "awaiting_maturity" for row in resumed) == 7
        assert [row["profile"] for row in resumed if row["status"] == "locked"] == ["v5"]
        assert {row["maturity"] for row in resumed} == {"2027-01-04", "2027-01-08"}
    pins = {(row["profile"], row["strategy"]): row["digest"] for row in resumed}
    assert len(set(pins.values())) == 8 and None not in pins.values()
    (source / "recommendation").rename(tmp_path / "original-freezes")
    (source / "research").rename(tmp_path / "original-traces")

    # Today's pre-close capture was missed. Earlier sessions must still advance from their saved copies.
    at = datetime.combine(calendar.future[0], calendar.close.timetz())
    first_source = _history(history, (calendar.close.date(), calendar.future[0]), at, prices=(12.0, 11.4))
    first = run(1)
    assert len(first) == 8
    for row in first:
        assert row["status"] == ("checked" if row["strategy"] == "tomorrow" else "awaiting_maturity")
        assert row["digest"] == pins[row["profile"], row["strategy"]]
    history.rename(tmp_path / "earlier-publication")
    at = datetime.combine(calendar.future[-1], calendar.close.timetz())
    last_source = _history(history, (calendar.close.date(), *calendar.future), at, prices=(12.0, 11.4, 12.24, 12.12, 12.12, 12.0))
    last = run(1)
    assert len(last) == 4
    for row in last:
        assert row["strategy"] == "d25" and row["status"] == "checked"
        assert row["digest"] == pins[row["profile"], row["strategy"]]
    with patch.object(company_replay_history, "ReplayHistory", side_effect=AssertionError("reopened completed prices")):
        assert not run(1)
    for (pinned_profile, strategy), digest in pins.items():
        check = directory / "checks" / f"{day}-{pinned_profile}-{strategy}.json"
        payload = json.loads(check.read_bytes())["payload"]
        tomorrow = strategy == "tomorrow"
        assert payload["identity"]["lock_sha256"] == digest
        assert payload["complete"] and not payload["settlement_eligible"]
        assert payload["history"] == (first_source if tomorrow else last_source)
        assert len(payload["groups"]) == 4 and payload["predictions"]
        for prediction in payload["predictions"]:
            assert prediction["close_return_pct"] == (-5 if tomorrow else 1)
            assert prediction["hit"] is (not tomorrow) and prediction["down_five"] is tomorrow
    assert not (directory / "outcomes.jsonl").exists()
    models = json.loads((directory / "capture.json").read_bytes())["payload"]["models"]
    assert len(models) == 8
    for model in models:
        assert date.fromisoformat(model["label_cutoff"]) <= calendar.close.date()
        assert len(model["training_history_hash"]) == len(model["training_run_hash"]) == 64

    # A fresh envelope digest cannot turn missing prices or a changed list of seats into a completed check.
    def canonical(value: object) -> bytes:
        return json.dumps(value, sort_keys=True, separators=(",", ":")).encode()

    for damaged in SCORING_PROFILE_IDS:
        path = directory / "checks" / f"{day}-{damaged}-d25.json"
        data = json.loads(path.read_bytes())["payload"]
        if damaged == "v1":
            data["predictions"][0].update(hit=None, down_five=None, close_return_pct=None)
        elif damaged == "v2":
            data["groups"][0]["fixed"].reverse()
        elif damaged == "v3":
            data["predictions"][0]["down_five"] = True
        else:
            data["predictions"][0] = data["predictions"][1]
        path.write_bytes(canonical({"payload": data, "sha256": hashlib.sha256(canonical(data)).hexdigest()}))
    with patch.object(company_replay_history, "ReplayHistory", side_effect=AssertionError("reopened completed prices")):
        rejected = run(1)
        assert [row["profile"] for row in rejected] == list(SCORING_PROFILE_IDS)
        assert all(row["reason"] == "prediction_receipt_invalid" for row in rejected)


def test_fallback_rejects_a_provisional_batch_even_with_a_later_commit(
    tmp_path: Path, application_feature_factory: _Factory, captured_inputs: _CapturedInputs,
) -> None:
    reader, targets = _write_signal(
        tmp_path, application_feature_factory, captured_inputs, "v1", Strategy.TOMORROW,
        fallback_receipt=REPLAY_CLOSE + timedelta(seconds=30, microseconds=-1),
    )
    report = ExecuteCompanyReplay(
        reader, targets, evaluation_at=REPLAY_CLOSE + timedelta(minutes=1), audit_dates=(_DAY,),
        audit_population=("v1", Strategy.TOMORROW), fallback_adoption_sha256=captured_inputs.proof,
    )
    check = report.input_audits[0].fallback_check
    assert check and check.failure_reason == "fallback_market_quote_provisional"
    assert not check.selections and not report.blind_days and report.replays_sha256 is None


def test_audit_checks_parent_attachment_and_blind_rechecks_after_admission(
    tmp_path: Path, application_feature_factory: _Factory, captured_inputs: _CapturedInputs,
) -> None:
    reader, targets = _write_signal(tmp_path, application_feature_factory, captured_inputs, "v1", Strategy.D25)

    def inspect() -> CompanyReplayReport:
        with patch.object(reader, "_read_document", side_effect=AssertionError("opened replay plan")):
            return ExecuteCompanyReplay(
                reader, targets, evaluation_at=REPLAY_CLOSE, audit_dates=(_DAY,), audit_population=("v1", Strategy.D25),
            )

    report = inspect()
    audit, = report.input_audits
    assert report.status == "historical_data_insufficient" and report.metrics is None
    assert audit.replay_issue is None and audit.replay_digest and audit.replay_quotes is not None
    projected, = json.loads(json.dumps(ProjectCompanyReplayReport(report)))["input_audits"]
    batches = projected["replay_quotes"]
    assert batches["market"]["source_at_close"] == batches["directed"]["source_at_close"] == 7
    assert batches["market"]["first_receipt"] == REPLAY_CLOSE.astimezone(timezone.utc).isoformat()
    assert batches["provisional_market_features"] == 7
    assert projected["selection"]["selected_quotes"]["source_at_close"] == 6
    assert projected["selection"]["unselected_quotes"]["source_at_close"] == 1

    readiness = reader.inspect()
    attachment = DataPaths(tmp_path).research("v1") / "replay" / f"{_DAY.isoformat()}-{audit.replay_digest}.bin"
    attachment.rename(attachment.with_suffix(".absent"))
    missing = inspect()
    assert missing.input_audits[0].replay_issue == "replay_capture_missing"
    assert missing.input_audits[0].replay_quotes is None and "replay_capture_missing" in missing.failure_reasons
    attachment.write_bytes(b"broken")
    corrupt = inspect()
    assert corrupt.input_audits[0].replay_issue == "replay_capture_invalid"
    assert corrupt.input_audits[0].replay_digest == audit.replay_digest
    admitted = replace(audit, replay_quotes=replace(audit.replay_quotes, provisional_market_features=0))
    changed = reader.read_point_in_time(readiness, (admitted,), evaluation_at=REPLAY_CLOSE)
    assert changed.failure_reasons == (f"{_DAY.isoformat()}:replay_capture_invalid",)
    _assert_rejected(reader, targets, "replay_capture_invalid")


@pytest.mark.parametrize("profile", SCORING_PROFILE_IDS)
@pytest.mark.parametrize("strategy", (Strategy.TOMORROW, Strategy.D25))
@pytest.mark.usefixtures("synthetic_market_admission")
def test_original_freeze_to_four_arm_settlement(
    tmp_path: Path,
    application_feature_factory: _Factory,
    captured_inputs: _CapturedInputs,
    profile: ScoringProfileId,
    strategy: Strategy,
) -> None:
    reader, targets = _write_signal(tmp_path, application_feature_factory, captured_inputs, profile, strategy)
    target = targets.for_profile(profile, strategy)
    blind = ExecuteCompanyReplay(reader, targets, evaluation_at=REPLAY_CLOSE)
    assert blind.status == "point_in_time_blind_completed", blind.failure_reasons
    assert blind.metrics is None and blind.replays_sha256
    assert ProjectCompanyReplayReport(blind)["diagnostics"] is None
    day, = blind.blind_days
    assert len(day.selections) == 4 and day.benchmark_count == 7
    plan = json.loads((tmp_path / "plan.json").read_bytes())
    plan["replays_sha256"] = blind.replays_sha256
    plan["outcomes_sha256"] = _outcomes(tmp_path, target, day.signal_identity)
    WriteReplayJson(tmp_path / "plan.json", plan)
    mature = datetime.combine(REPLAY_DATES[62] if strategy is Strategy.TOMORROW else REPLAY_DATES[-1], REPLAY_CLOSE.timetz())
    report = ExecuteCompanyReplay(reader, targets, evaluation_at=mature)
    assert report.status == "point_in_time_diagnostics_completed", report.failure_reasons
    assert report.metrics is not None and report.metrics.seats[0].hits == 6
    stages = report.metrics.baseline_stages
    assert sum(stage.count for stage in stages) == sum(stage.hits for stage in stages) == 7
    assert sum(stage.count for stage in stages if stage.stage == "fixed") == 6
    assert sum(stage.hits for stage in stages if stage.stage in {"board_cap", "below_top_six"}) == 1
    assert all(stage.unknown_targets == stage.unknown_close_returns == stage.losses_at_least_five_percent == 0 for stage in stages)
    diagnostics = json.loads(json.dumps(ProjectCompanyReplayReport(report)))["diagnostics"]
    public = diagnostics["baseline_stages"]
    bands = {band["group"]: band for band in diagnostics["baseline_rank_bands"]}
    assert bands["first_six"]["count"] == 6 and bands["seven_to_twenty"]["count"] == 1
    assert bands["first_six"]["fixed"] + bands["seven_to_twenty"]["fixed"] == 6
    assert bands["fixed"]["known_targets"] == bands["fixed"]["hits"] == 6
    assert bands["executable"]["count"] == len(day.selections[0].executable)
    assert bands["fixed"]["mean_net_excess_returns"] == pytest.approx(report.metrics.seats[0].mean_selected_net_excess_returns)
    missed, = diagnostics["baseline_cases"]
    assert missed["kind"] == "missed_hit" and missed["hit"] is True
    assert missed["code"] in set(REPLAY_CODES) - set(day.selections[0].fixed)
    assert missed["stage"] in {"board_cap", "below_top_six"} and missed["rank"] is None
    assert 1 <= missed["rank_before_board"] <= 7 and missed["board"] and missed["industry"]
    assert 0 <= missed["target_probability"] <= 1 and missed["close_return_pct"] == 5
    assert missed["trade_date"] == _DAY.isoformat() and missed["entry_tradable"] is True
    assert sum(row["count"] for row in public if row["detail"] == "executable") == len(day.selections[0].executable)
    assert {row["trade_date"] for row in public} == {_DAY.isoformat()}
    assert report.blind_days == blind.blind_days
    assert report.replays_sha256 == blind.replays_sha256
    baseline, risk, financial, combined = day.selections
    assert "600001" in baseline.fixed and "600001" not in risk.fixed
    assert risk.fixed == combined.fixed and financial.fixed == baseline.fixed
    assert all(item.hits == 6 for item in report.metrics.seats if item.seat_group == "fixed")

    # Alter only the isolated copy after the successful replay. No outcome may be opened on the failed repeat.
    directory = tmp_path / "inputs" / _DAY.isoformat()
    if profile == "v1":
        (directory / "candidate/adoption.json").rename(directory / "candidate/unavailable.json")
        expected = "replay_company_evidence_mismatch"
    elif profile == "v2":
        model = directory / "models" / profile / strategy.value / "model.json"
        model.write_bytes((directory / "models" / "v3" / strategy.value / model.name).read_bytes())
        expected = "replay_model_or_configuration_mismatch"
    elif profile == "v3":
        adoption_path = directory / "candidate/adoption.json"
        adoption = json.loads(adoption_path.read_bytes())
        if strategy is Strategy.TOMORROW:
            adoption["adopted_at"] = (REPLAY_CLOSE + timedelta(microseconds=1)).isoformat()
        else:
            previous = REPLAY_CLOSE - timedelta(days=1, hours=1)
            adoption["observed_at"] = previous.isoformat()
            adoption["adopted_at"] = previous.isoformat()
        qualification = json.loads((tmp_path / "qualification.json").read_bytes())
        qualification["sessions"][0]["candidate_adoption_sha256"] = WriteReplayJson(adoption_path, adoption)
        plan["qualification_sha256"] = WriteReplayJson(tmp_path / "qualification.json", qualification)
        WriteReplayJson(tmp_path / "plan.json", plan)
        expected = "replay_company_evidence_mismatch"
    else:
        (directory / "industry.sqlite3").rename(directory / "unavailable.sqlite3")
        expected = "replay_reference_mismatch"
    _assert_rejected(reader, targets, expected)
