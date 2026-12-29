"""Isolated company replay must use the recorded model, publication and discovery cut."""

from __future__ import annotations

import json
import shutil
import time
from dataclasses import replace
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from tests.helpers.download.company.company_startup import _AT, _DATES, _snapshot
from tests.helpers.shared.configuration import RuntimeSettingsFixture, SQLitePolicyFixture
from tests.helpers.training.profiles.v3.profile import TreeModelFixture
from tests.helpers.training.tomorrow_probability import TomorrowV3ModelFixture
from trader.download.domain.company_facts import CompileCompanyFacts
from trader.download.infra.company_facts_index import SQLiteCompanyFactsIndex
from trader.download.infra.company_facts_reader import SQLiteCompanyEvidenceReader
from trader.infra.settings import LoadRuntimeSettings
from trader.recommendation.application.ports.scoring import D25NativeInput, TomorrowNativeInput
from trader.recommendation.domain.candidate.filters import QuoteFreshnessBasis
from trader.recommendation.domain.publication.model_use import ModelUse
from trader.recommendation.domain.publication.models import Strategy
from trader.recommendation.infra.market_data.published_company_research import PublishedCompanyResearch
from trader.recommendation.infra.normalization.features import FeatureBuilder
from trader.recommendation.infra.policy_settings import BuildRecommendationPolicy
from trader.recommendation.infra.scoring.company_replay_publications import BuildCompanyReplayPublications
from trader.recommendation.infra.scoring.company_replay_runtime import (
    BuildCompanyReplayRuntime,
    LoadCompanyReplaySettings,
)
from trader.recommendation.infra.settings.loading import LoadStrategySettings
from trader.training.infra.d25.contracts import StandardD25Profile
from trader.training.infra.d25.probability_model import PublishD25Probability, ReadD25Metadata
from trader.training.infra.tomorrow.probability_model import (
    PublishTomorrowProbabilityModel,
    ReadTomorrowPublicationIdentity,
    TomorrowTrainingContract,
)
from trader.training.infra.tomorrow.settings import LoadTomorrowFitSettings

_CLOSE = datetime(2026, 10, 8, 15, tzinfo=ZoneInfo("Asia/Shanghai"))


@pytest.fixture
def replay_settings(tmp_path):
    config = shutil.copytree(RuntimeSettingsFixture().config_path.parent, tmp_path / "config")
    runtime = LoadRuntimeSettings(config / "runtime.json")
    strategy = LoadStrategySettings(runtime.strategy_config_path, scoring_profile="v3")
    return runtime, strategy


def _native(settings, strategy, row):
    runtime, profile = settings
    return (TomorrowNativeInput if strategy is Strategy.TOMORROW else D25NativeInput)(
        trade_date=_CLOSE.date(),
        phase="close_fallback",
        data_version="frozen",
        config_version=f"{runtime.config_version}+{profile.strategy_version}",
        evaluated_at=_CLOSE,
        market_features=(row,),
        requested_codes=(),
        candidate_features=(),
        preselect_max_age_seconds=30.0,
        score_max_age_seconds=30.0,
    )


def test_replay_settings_ignore_local_secrets_and_environment_overrides(replay_settings, monkeypatch, tmp_path):
    runtime, strategy = replay_settings
    monkeypatch.setenv("TRADER_PORT", "invalid")
    monkeypatch.setenv("TUSHARE_TOKEN_FILE", str(tmp_path / "missing"))
    monkeypatch.setenv("DEEPSEEK_API_KEY_FILE", str(tmp_path / "missing"))
    captured, selected = LoadCompanyReplaySettings(
        runtime.config_path, f"{runtime.config_version}+{strategy.strategy_version}",
    )
    assert captured.config_version == runtime.config_version and selected == strategy
    assert captured.market_data.tushare.token == captured.deepseek.api_key == ""
    assert captured.market_data.tushare.token_file is None


@pytest.mark.parametrize("strategy", (Strategy.TOMORROW, Strategy.D25))
def test_replay_loads_only_frozen_json_and_rejects_wrong_generation(
    tmp_path, replay_settings, application_feature_factory, strategy,
):
    runtime, profile = replay_settings
    target = profile.prediction_targets.for_profile("v3", strategy)
    source = tmp_path / "source"
    if strategy is Strategy.TOMORROW:
        PublishTomorrowProbabilityModel(source, TomorrowV3ModelFixture(tmp_path))
        contract = TomorrowTrainingContract.from_settings(LoadTomorrowFitSettings(tmp_path, "v3"))
        publication = ReadTomorrowPublicationIdentity(source, contract, target, cancel_requested=lambda: False)
    else:
        PublishD25Probability(source, TreeModelFixture(StandardD25Profile("v3")))
        _, publication = ReadD25Metadata(source, "v3", cancel_requested=lambda: False)
    assert publication is not None and publication.quality is not None
    directory = tmp_path / "models" / "v3" / strategy.value
    shutil.copytree(source / "v3" / strategy.value, directory)
    row = application_feature_factory("600001", _CLOSE)
    native = _native(replay_settings, strategy, replace(row, quote=replace(row.quote, is_st=True)))
    use = ModelUse(
        publication.model_hash,
        publication.quality,
        _CLOSE + timedelta(seconds=1),
        _CLOSE - timedelta(minutes=1),
        _CLOSE,
        (),
    )

    def build(proof):
        return BuildCompanyReplayRuntime(
            tmp_path / "models",
            runtime.config_path,
            native,
            "v3",
            target,
            proof,
            _CLOSE,
            "market:9",
            cancel_requested=lambda: False,
        )

    before = set((tmp_path / "models").rglob("*"))
    policy, replay = build(use)
    assert policy.strategy_version == profile.strategy_version
    assert replay.model_scoring.status().heads[strategy].model_hash == publication.model_hash
    discovery = replay.population_qualifications.request
    assert discovery.data_version == discovery.merge_epoch == "market:9"
    assert discovery.population_quote_freshness_basis is QuoteFreshnessBasis.RECEIPT
    assert discovery.minimum_history_sessions == 20 and discovery.model_input_eligible_codes is None
    assert set((tmp_path / "models").rglob("*")) == before
    with pytest.raises(ValueError, match="publication_mismatch"):
        build(replace(use, model_hash="1" * 64))
    with pytest.raises(ValueError, match="publication_mismatch"):
        build(replace(use, quality=replace(use.quality, scored_rows=use.quality.scored_rows + 1)))
    with pytest.raises(ValueError, match="cut_invalid"):
        build(replace(use, adopted_at=use.generated_at))
    (directory / "model.json").write_bytes(b"{}")
    with pytest.raises(ValueError):
        build(use)


def test_replay_reproduces_original_company_rows_and_bounds_the_paired_adoption(
    tmp_path, replay_settings, application_feature_factory,
):
    runtime, profile = replay_settings
    policy = BuildRecommendationPolicy(profile)
    sqlite = SQLitePolicyFixture()
    events = policy.company_scoring.events
    snapshot = replace(_snapshot(), announcements=())
    original = CompileCompanyFacts(snapshot, events)
    changed = CompileCompanyFacts(replace(snapshot, pledge=replace(snapshot.pledge, ratio_pct=90.0)), events)
    original_path = tmp_path / "current" / "company_published.sqlite3"
    candidate_path = tmp_path / "candidate" / "company_published.sqlite3"

    def publish(path, facts):
        index = SQLiteCompanyFactsIndex(path, event_policy=events, sqlite_policy=sqlite)
        index.initialize()
        return index.publish((facts,), {}, None, _AT).identity.content_hash.hex()

    initial_id = publish(original_path, original)
    paired_id = publish(candidate_path, changed)
    reader = SQLiteCompanyEvidenceReader(original_path, event_policy=events, sqlite_policy=sqlite)
    research = PublishedCompanyResearch(
        reader,
        wall_clock=lambda: _AT,
        open_dates=lambda: _DATES,
        monotonic=time.monotonic,
        company_policy=policy.company_scoring,
        preload_settings=runtime.pipeline.company_preload,
        financial_max_age_days=profile.long_research.financial_max_age_days,
        financial_scoring_reader=reader,
    )
    research.initialize((original.code,), cancelled=lambda: False)
    observations = research.cached((original.code,), include_structured=True, as_of=_CLOSE)
    builder = FeatureBuilder(
        profile.news_signal,
        profile.tomorrow_tail_signal,
        profile.market_regime,
        profile.long_research,
        profile.feature_component_weights,
    )
    quote = application_feature_factory(original.code, _CLOSE).quote
    suspended = replace(quote, code="600002", is_suspended=True)
    row, unqueried = builder.build((quote, suspended), {}, _CLOSE, research_observations=observations)
    native = replace(
        _native(replay_settings, Strategy.D25, row),
        market_features=(row, unqueried),
        requested_codes=(original.code,),
        candidate_features=(row,),
    )

    preload = _CLOSE - timedelta(hours=1)

    def replay(source, adopted_at=preload, identity=paired_id):
        candidate_path.with_name("adoption.json").write_text(json.dumps({
            "publication": identity, "observed_at": preload.isoformat(), "adopted_at": adopted_at.isoformat(),
        }), encoding="utf-8")
        return BuildCompanyReplayPublications(
            tmp_path,
            source,
            policy,
            _CLOSE,
            observed_at=_AT,
            adopted_at=_AT,
            config_path=runtime.config_path,
            open_dates=_DATES,
            sqlite_policy=sqlite,
            cancel_requested=lambda: False,
        )

    variant, first, second = replay(native)
    assert (first.identity, second.identity) == (initial_id, paired_id)
    assert variant.market_features[0].quote == row.quote
    assert variant.market_features[0].values["pledge_risk"] != row.values["pledge_risk"]
    assert variant.market_features[1] == unqueried
    assert variant.candidate_features == (variant.market_features[0],)
    cached = replace(row, quote=replace(quote, is_suspended=True))
    cached_variant, _, _ = replay(replace(
        native, market_features=(cached, unqueried), requested_codes=(), candidate_features=(),
    ))
    assert cached_variant.market_features[0].company_context == variant.market_features[0].company_context
    modified = replace(row, values={**row.values, "pledge_risk": 999.0})
    with pytest.raises(ValueError, match="original_company_features_mismatch"):
        replay(replace(native, market_features=(modified, unqueried)))
    with pytest.raises(ValueError, match="original_company_features_mismatch"):
        replay(replace(native, market_features=(row, replace(unqueried, values=row.values))))
    with pytest.raises(ValueError, match="population_incomplete"):
        replay(replace(native, market_features=(row, replace(unqueried, quote=replace(suspended, is_suspended=False)))))
    with pytest.raises(ValueError, match="candidate_publication_mismatch"):
        replay(native, identity=initial_id)
    with pytest.raises(ValueError, match="adoption_invalid"):
        replay(native, adopted_at=_CLOSE)
    with pytest.raises(ValueError, match="adoption_invalid"):
        replay(native, adopted_at=_CLOSE + timedelta(microseconds=1))
