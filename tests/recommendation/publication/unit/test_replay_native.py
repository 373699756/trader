"""The persisted replay must recover both cuts without filling missing evidence."""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import replace
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from trader.download.domain.company_events import (
    CompanyDataState,
    CompanyLevelMilestone,
    CompanyPositiveEvent,
    CompanyPositiveStatus,
    CompanyPositiveType,
    CompanySubject,
    IncreaseMeasurements,
)
from trader.download.domain.company_evidence import CompanyFinancial
from trader.download.domain.company_facts import CompanyFacts
from trader.download.domain.company_source_records import (
    CompanyFinancialMissingField,
    CompanyFinancialScoringObservation,
    CompanyFinancialSourceObservation,
    CompanyFinancialSourceRecordHash,
)
from trader.recommendation.application.ports.scoring import D25NativeInput, ScoredNativeInput, TomorrowNativeInput
from trader.recommendation.domain.evidence.review import RiskFact
from trader.recommendation.domain.market.history_alignment import ModelHistoryQuality
from trader.recommendation.domain.market.models import (
    Board,
    BoardPopulation,
    CrossSectionStats,
    Evidence,
    FeatureSnapshot,
)
from trader.recommendation.domain.market.research import ResearchComponentCoverage
from trader.recommendation.domain.market.v5.features import ModelPriceVolumeSequence
from trader.recommendation.domain.publication.preview import PreviewContext
from trader.recommendation.domain.scoring.company import CompanyEventWindow, CompanyScoringContext, D25FinancialScores
from trader.recommendation.infra.persistence.replay_native import DecodeReplayNative, EncodeReplayNative

_AT = datetime(2026, 12, 22, 15, tzinfo=ZoneInfo("Asia/Shanghai"))
_CODE = "600001"
_Factory = Callable[[str, datetime], FeatureSnapshot]


def _directed(feature: FeatureSnapshot) -> FeatureSnapshot:
    published = _AT - timedelta(days=30)
    financial = CompanyFinancial(_CODE, date(2026, 9, 30), published, 0.5, 2, 15, 10, None, 5, 1000, 950)
    source = CompanyFinancialSourceObservation(
        financial, "600001.SH", published, None, published, "CNY",
        CompanyFinancialSourceRecordHash(financial, "600001.SH", published, None, "CNY"),
        (CompanyFinancialMissingField("core_profit_growth_pct"),),
    )
    event = CompanyPositiveEvent(
        "event", CompanyPositiveType.SHAREHOLDER_INCREASE, CompanySubject.MAJOR_SHAREHOLDER,
        CompanyPositiveStatus.COMPLETED, published, published, None, 1, "增持", ("evidence",),
        IncreaseMeasurements(1.5), (CompanyLevelMilestone(1, published, 1.5, "evidence"),),
    )
    facts = CompanyFacts(
        _CODE, financial, CompanyDataState.COMPLETE, None, CompanyDataState.UNAVAILABLE,
        (), None, None, CompanyDataState.UNAVAILABLE, (), (event,), (), 0, published.date(), _AT.date(),
        CompanyDataState.COMPLETE, _AT, _AT, latest_financial=financial,
    )
    return replace(
        feature, quote=replace(
            feature.quote, price=12.1, volume=300000, board=Board.MAIN, source="directed",
            source_time=_AT - timedelta(microseconds=231), received_time=_AT - timedelta(microseconds=73),
        ),
        values={"real": -0.0, "count": 2, "unknown": None}, missing_fields=("unknown",),
        missing_reasons={"unknown": "stale"},
        board_population=BoardPopulation("2026-12-22", "final_review", Board.MAIN, "data", "base", 100, 10, 1, 2),
        evidence=(Evidence("evidence", "announcement", "增持", "fixture", published, _AT, "record"),),
        external_risk_facts=(RiskFact("fact", "risk", "low", 1.5, "fixture", _AT, actual=False),),
        normalization={"real": CrossSectionStats(-1, 1, 100, 1, 0.05, 0.95, "base")},
        model_history_quality=ModelHistoryQuality(estimated_sessions=1),
        model_sequence=ModelPriceVolumeSequence(
            _CODE, tuple(_AT.date() - timedelta(days=day) for day in range(61, 0, -1)), (0.01,) * 360, "market",
        ),
        research_components=ResearchComponentCoverage("known_clear", "known_risk", "unknown", "stale"),
        company_context=CompanyScoringContext(facts, (CompanyEventWindow("event", 1, published, None, _AT),), True),
        d25_financial_scores=D25FinancialScores(CompanyFinancialScoringObservation(source, published), 20, None, 25, _AT),
    )


@pytest.mark.parametrize("create", (TomorrowNativeInput, D25NativeInput))
def test_replay_recovers_distinct_market_and_directed_inputs(
    application_feature_factory: _Factory, create: type[ScoredNativeInput],
) -> None:
    first = application_feature_factory(_CODE, _AT)
    second = application_feature_factory("000001", _AT)
    native = create(
        _AT.date(), "final_review", "market", "config", _AT, (second, first), (_CODE, "000001"),
        (_directed(first),), 60, 30.5,
    )
    payload = EncodeReplayNative(native)
    restored = DecodeReplayNative(payload)
    assert restored == native
    (directed,) = restored.candidate_features
    assert type(directed.quote.volume) is int and type(directed.quote.price) is float
    assert type(directed.values["count"]) is int and type(directed.values["real"]) is float
    assert directed.quote.source == "directed" and directed.quote.source_time < directed.quote.received_time
    assert EncodeReplayNative(restored) == payload


def test_replay_rejects_preview_missing_unknown_malformed_or_future_evidence(application_feature_factory: _Factory) -> None:
    feature = application_feature_factory(_CODE, _AT)
    native = TomorrowNativeInput(
        _AT.date(), "final_review", "market", "config", _AT, (feature,), (_CODE,), (_directed(feature),), 60, 30,
    )
    preview = PreviewContext("preview", _AT.date(), _AT)
    with pytest.raises(ValueError, match="preview"):
        EncodeReplayNative(replace(native, preview_context=preview))
    with pytest.raises(ValueError, match="preview"):
        EncodeReplayNative(replace(native, market_features=(replace(feature, preview_context=preview),)))

    payload = EncodeReplayNative(native)
    with pytest.raises(ValueError, match="duplicate"):
        DecodeReplayNative(b'{"strategy":"tomorrow",' + payload[1:])
    for key, value in (
        ("volume", True), ("price", float("inf")), ("suspended", False), ("received_time", "2026-12-22T15:00:01+08:00"),
    ):
        raw = json.loads(payload)
        raw["market_features"][0]["quote"][key] = value
        with pytest.raises(ValueError):
            DecodeReplayNative(json.dumps(raw).encode())
    raw = json.loads(payload)
    del raw["candidate_features"][0]["values"]
    with pytest.raises(ValueError, match="missing_field"):
        DecodeReplayNative(json.dumps(raw).encode())
    raw = json.loads(payload)
    raw["candidate_features"][0]["d25_financial_scores"]["adopted_at"] = "2026-12-22T15:00:01+08:00"
    with pytest.raises(ValueError, match="future_financial"):
        DecodeReplayNative(json.dumps(raw).encode())
