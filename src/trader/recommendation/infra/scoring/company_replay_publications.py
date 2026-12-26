"""Resolve both company cuts from sealed publications before comparing any decisions."""

from __future__ import annotations

import json
import sqlite3
from bisect import bisect_left
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from datetime import date, datetime, time
from itertools import chain
from pathlib import Path
from types import MappingProxyType
from zoneinfo import ZoneInfo

from trader.download.domain.company_events import CompanyEventPolicy
from trader.download.domain.company_facts import CompanyFacts
from trader.download.infra.company_evidence_adoption import ProjectCompanyEvidenceAdoptions
from trader.download.infra.company_fact_rows import ReadCompanyFactRows
from trader.download.infra.company_facts_index import CompanyPublicationIdentity, ReadCompanyPublicationIdentity
from trader.download.infra.company_facts_protocol import CompanyExtractionHash
from trader.download.infra.company_facts_schema import COMPANY_FACTS_SCHEMA
from trader.download.infra.company_financial_observations import ReadCompanyFinancialScoringSelection
from trader.infra.regular_file import ReadRegularFile
from trader.infra.serialization.fields import IsSha256Text
from trader.infra.settings.parser import RequireExactKeys, RequireMapping, Text
from trader.infra.sqlite_connection import EnsureSQLiteSchema, SQLiteConnection, SQLiteConnectionOptions, SQLiteSession
from trader.infra.sqlite_policy import SQLiteIoPolicy
from trader.infra.sqlite_publication import VerifySQLiteFile
from trader.recommendation.application.pipeline.final_selection.company_replay import CompanyReplayPublication
from trader.recommendation.application.pipeline.policy import RecommendationPolicy
from trader.recommendation.application.ports.scoring import ScoredNativeInput
from trader.recommendation.domain.market.epochs import CompanyAdoption
from trader.recommendation.domain.market.models import FeatureSnapshot
from trader.recommendation.domain.market.news import DeriveNewsSignals
from trader.recommendation.domain.market.research import (
    DeriveCorporateRiskFeatures,
    DeriveD25FinancialScores,
    DeriveLatestDisclosedReportLoss,
    DeriveLongResearchFeatures,
    LongResearchInputs,
    ResearchComponentsFromObservation,
    ResearchObservation,
)
from trader.recommendation.domain.scoring.company import CompanyScoringCalendar
from trader.recommendation.infra.market_data import published_company_research
from trader.recommendation.infra.market_data.market_cache_identity import SelectHistoryPopulationCodes
from trader.recommendation.infra.scoring.company_replay_runtime import LoadCompanyReplaySettings
from trader.recommendation.infra.settings.models import StrategySettings
from trader.training.application.terminal_holdout_execution import ResearchCancelledError

_SHANGHAI = ZoneInfo("Asia/Shanghai")


@dataclass(frozen=True, slots=True)
class _CompanyCut:
    publication: CompanyReplayPublication
    adopted_at: datetime
    observations: Mapping[str, ResearchObservation]


@dataclass(frozen=True, slots=True)
class _ReplayScope:
    codes: tuple[str, ...]
    calendar: CompanyScoringCalendar
    cutoff: datetime
    settings: StrategySettings
    sqlite_policy: SQLiteIoPolicy
    cancel_requested: Callable[[], bool]

    def check(self) -> None:
        if self.cancel_requested():
            raise ResearchCancelledError("research_cancelled")


def BuildCompanyReplayPublications(
    root: Path,
    native: ScoredNativeInput,
    policy: RecommendationPolicy,
    discovery_at: datetime,
    *,
    observed_at: datetime,
    adopted_at: datetime,
    config_path: Path,
    open_dates: tuple[date, ...],
    sqlite_policy: SQLiteIoPolicy,
    cancel_requested: Callable[[], bool],
) -> tuple[ScoredNativeInput, CompanyReplayPublication, CompanyReplayPublication]:
    """Reproduce the original company fields and project only the paired publication onto the same rows."""
    if cancel_requested():
        raise ResearchCancelledError("research_cancelled")
    if (
        native.preview_context is not None or native.evaluated_at != datetime.combine(native.trade_date, time(15), _SHANGHAI)
        or discovery_at.utcoffset() != native.evaluated_at.utcoffset()
        or discovery_at.date() != native.trade_date or discovery_at > native.evaluated_at
        or open_dates != tuple(sorted(set(open_dates))) or native.trade_date not in open_dates
        or open_dates[0] >= native.trade_date or len(native.market_features) > 12_000
    ):
        raise ValueError("company_replay_publication_cut_invalid")
    _, settings = LoadCompanyReplaySettings(config_path, native.config_version)
    if settings.strategy_version != policy.strategy_version or settings.company_scoring != policy.company_scoring:
        raise ValueError("company_replay_publication_policy_mismatch")
    oldest = min(row.observed_at for row in chain(native.market_features, native.candidate_features))
    # A fresh market fetch only queries research for the history population. A cached fetch can
    # reproject a broader set, in which case its recorded company context still needs proof.
    requested = frozenset(SelectHistoryPopulationCodes(tuple(row.quote for row in native.market_features)))
    excluded = frozenset(
        row.quote.code for row in native.market_features
        if row.quote.code not in requested and row.company_context is None
    )
    directed = frozenset(row.quote.code for row in native.candidate_features)
    scope = _ReplayScope(
        codes=tuple(
            row.quote.code for row in native.market_features
            if row.quote.code not in excluded or row.quote.code in directed
        ),
        calendar=CompanyScoringCalendar(open_dates),
        cutoff=min(oldest, discovery_at),
        settings=settings,
        sqlite_policy=sqlite_policy,
        cancel_requested=cancel_requested,
    )
    original_path = root / "current" / "company_published.sqlite3"
    candidate_path = root / "candidate" / "company_published.sqlite3"
    if original_path.samefile(candidate_path):
        raise ValueError("company_replay_publications_not_independent")
    original = _read_cut(original_path, scope, observed_at, adopted_at)
    for row in native.market_features:
        if _project(row, original, scope, unqueried=row.quote.code in excluded) != row:
            raise ValueError("company_replay_original_company_features_mismatch")
    for row in native.candidate_features:
        if _project(row, original, scope, unqueried=False) != row:
            raise ValueError("company_replay_original_company_features_mismatch")
    scope.check()
    adoption = _read_adoption(candidate_path.with_name("adoption.json"))
    # Unlike a continuously running original, the isolated candidate must be observed on this signal day.
    if adoption.observed_at.date() != native.trade_date or adoption.adopted_at.time() >= native.evaluated_at.time():
        raise ValueError("company_replay_candidate_adoption_invalid")
    candidate = _read_cut(candidate_path, scope, adoption.observed_at, adoption.adopted_at)
    _require_pair(original.publication, candidate.publication, adoption)
    variant = replace(
        native,
        market_features=tuple(
            _project(row, candidate, scope, unqueried=row.quote.code in excluded) for row in native.market_features
        ),
        candidate_features=tuple(_project(row, candidate, scope, unqueried=False) for row in native.candidate_features),
    )
    scope.check()
    return variant, original.publication, candidate.publication


def _require_pair(
    original: CompanyReplayPublication, candidate: CompanyReplayPublication, adoption: CompanyAdoption,
) -> None:
    if (
        candidate.identity != adoption.publication or candidate.published_at < original.published_at
        or candidate.identity == original.identity and candidate.published_at != original.published_at
    ):
        raise ValueError("company_replay_candidate_publication_mismatch")


def _publication_identity(
    connection: SQLiteConnection, observed_at: datetime, events: CompanyEventPolicy,
) -> CompanyPublicationIdentity:
    EnsureSQLiteSchema(connection, COMPANY_FACTS_SCHEMA, exact=True)
    identity = ReadCompanyPublicationIdentity(connection)
    if (
        identity is None or identity.published_at > observed_at
        or identity.extraction_hash != CompanyExtractionHash(events)
    ):
        raise ValueError("company_replay_publication_identity_invalid")
    return identity


def VerifyCapturedCompanyPair(
    root: Path, adoption: CompanyAdoption, events: CompanyEventPolicy, sqlite_policy: SQLiteIoPolicy,
    cancel_requested: Callable[[], bool],
) -> None:
    """Check both sealed copies at preload time. Original adoption still requires the actual freeze."""
    def read(group: str) -> CompanyReplayPublication:
        path = root / group / "company_published.sqlite3"
        options = SQLiteConnectionOptions(read_only=True, immutable=True)
        with SQLiteSession(path, options, sqlite_policy=sqlite_policy, cancel_requested=cancel_requested) as connection:
            identity = _publication_identity(connection, adoption.observed_at, events)
            return CompanyReplayPublication(identity.content_hash.hex(), identity.published_at)

    _require_pair(read("current"), read("candidate"), adoption)


def _unique_fields(items: list[tuple[str, object]]) -> dict[str, object]:
    fields = dict(items)
    if len(fields) != len(items):
        raise ValueError("company_replay_adoption_duplicate_field")
    return fields


def _read_adoption(path: Path) -> CompanyAdoption:
    if path.absolute() != path.resolve(strict=True):
        raise ValueError("company_replay_adoption_outside_copy")
    payload = ReadRegularFile(path, maximum_bytes=4096)
    decoded: object = json.loads(payload.decode("utf-8"), object_pairs_hook=_unique_fields)
    fields = RequireMapping({"adoption": decoded}, "adoption")
    RequireExactKeys(fields, {"publication", "observed_at", "adopted_at"}, "adoption")
    identity = fields["publication"]
    if not IsSha256Text(identity):
        raise ValueError("company_replay_adoption_identity_invalid")
    return CompanyAdoption(
        identity,
        datetime.fromisoformat(Text(fields, "observed_at")),
        datetime.fromisoformat(Text(fields, "adopted_at")),
    )


def _read_cut(path: Path, scope: _ReplayScope, observed_at: datetime, adopted_at: datetime) -> _CompanyCut:
    scope.check()
    if (
        observed_at.utcoffset() != scope.cutoff.utcoffset() or adopted_at.utcoffset() != scope.cutoff.utcoffset()
        or not observed_at <= adopted_at <= scope.cutoff or path.absolute() != path.resolve(strict=True)
        or Path(f"{path}.sha256").is_symlink()
        or Path(f"{path}-journal").exists()
    ):
        raise ValueError("company_replay_publication_or_adoption_invalid")
    # Immutable SQLite ignores WAL. Only a fully checkpointed publication can establish the recorded cut.
    seal = VerifySQLiteFile(path, sqlite_policy=scope.sqlite_policy, check=scope.check, file_only=True)
    if seal.wal is not None:
        raise ValueError("company_replay_uncheckpointed_publication")
    options = SQLiteConnectionOptions(read_only=True, immutable=True)
    settings = scope.settings
    observations: dict[str, ResearchObservation] = {}
    try:
        with SQLiteSession(
            path, options, sqlite_policy=scope.sqlite_policy, cancel_requested=scope.cancel_requested,
        ) as connection:
            identity = _publication_identity(connection, observed_at, settings.company_scoring.events)
            publication = CompanyReplayPublication(identity.content_hash.hex(), identity.published_at)
            rows: list[CompanyFacts] = []
            for start in range(0, len(scope.codes), 512):
                scope.check()
                rows.extend(ReadCompanyFactRows(connection, scope.codes[start:start + 512]))
            if len(rows) != len(scope.codes) or {row.code for row in rows} != set(scope.codes):
                raise ValueError("company_replay_publication_population_incomplete")
            visible = ProjectCompanyEvidenceAdoptions(connection, rows, identity.extraction_hash)
            scope.check()
            financial = ReadCompanyFinancialScoringSelection(connection, scope.codes, observed_at, identity.extraction_hash)
            scores = {item.observation.financial.code: item for item in financial.readable}
            for facts in visible:
                scope.check()
                _require_visible(facts, observed_at)
                # Match the live loader: initial observation at preload, coverage refreshed at the feature cut.
                observations[facts.code] = published_company_research._observation(
                    facts,
                    observed_at,
                    publication.identity,
                    scope.calendar,
                    settings.company_scoring,
                    financial_max_age_days=settings.long_research.financial_max_age_days,
                    financial_scoring_observation=scores.get(facts.code),
                )
    except sqlite3.Error as exc:
        scope.check()
        raise ValueError("company_replay_publication_unreadable") from exc
    if VerifySQLiteFile(
        path,
        sqlite_policy=scope.sqlite_policy,
        check=scope.check,
        file_only=True,
        previous=seal,
    ) != seal:
        raise ValueError("company_replay_publication_changed")
    return _CompanyCut(publication, adopted_at, MappingProxyType(observations))


def _require_visible(facts: CompanyFacts, observed_at: datetime) -> None:
    if (
        max(facts.checked_at, facts.published_at) > observed_at
        or facts.unlock_checked_at is not None and facts.unlock_checked_at > observed_at
        or facts.pledge is not None and facts.pledge.day > observed_at.date()
        or any(
            risk.last_disclosed_at > observed_at or risk.resolved_at is not None and risk.resolved_at > observed_at
            for risk in facts.risk_events
        )
        or any(
            event.last_disclosed_at > observed_at or event.cancelled_at is not None and event.cancelled_at > observed_at
            for event in facts.positive_events
        )
        or any(item.qualified_at > observed_at for event in facts.positive_events for item in event.level_milestones)
        or any(item.detected_at > observed_at for item in facts.review_reasons)
        or any(report is not None and report.published_at > observed_at for report in (facts.financial, facts.latest_financial))
    ):
        raise ValueError("company_replay_future_company_facts")


def _project(row: FeatureSnapshot, cut: _CompanyCut, scope: _ReplayScope, *, unqueried: bool) -> FeatureSnapshot:
    scope.check()
    settings = scope.settings
    at = row.observed_at
    days = scope.calendar.open_dates
    index = bisect_left(days, at.date())
    if index == 0 or index == len(days) or days[index] != at.date():
        raise ValueError("company_replay_publication_calendar_mismatch")
    # Match FeatureBuilder's exact unqueried projection, including unknown coverage and missing
    # financial fields. Never infer an absent observation from a missing database row.
    observation = ResearchObservation() if unqueried else published_company_research._qualified(
        cut.observations[row.quote.code],
        at,
        days[index - 1],
        settings.company_scoring.events.unlock_days,
        settings.long_research.financial_max_age_days,
        cut.adopted_at,
    )
    evidence = observation.evidence[:15]
    news = DeriveNewsSignals(evidence, observed_at=at, policy=settings.news_signal)
    values = DeriveLongResearchFeatures(
        observation,
        LongResearchInputs(
            price=row.quote.price,
            industry_strength=row.values.get("industry_strength"),
            low_volatility_score=row.values.get("low_volatility_score"),
            low_drawdown_score=row.values.get("low_drawdown_score"),
        ),
        settings.long_research,
        settings.feature_component_weights,
        observed_at=at,
    )
    values["news_sentiment"] = news.sentiment_score
    values["evidence_freshness"] = news.freshness_score
    values["latest_disclosed_report_loss"] = DeriveLatestDisclosedReportLoss(observation, at)
    values.update(DeriveCorporateRiskFeatures(
        observation.corporate_risk_facts, at, window_complete=observation.corporate_risk_window_complete,
    ))
    missing = set(row.missing_fields).difference(values)
    missing.update(key for key, value in values.items() if value is None)
    preserved = tuple(item for item in row.evidence if item.evidence_type in {"structured_point_in_time", "intraday_tail"})
    if tuple(item.evidence_type for item in preserved) not in {
        ("structured_point_in_time",), ("structured_point_in_time", "intraday_tail"),
    }:
        raise ValueError("company_replay_market_evidence_invalid")
    return replace(
        row,
        values={**row.values, **values},
        missing_fields=tuple(sorted(missing)),
        missing_reasons={key: value for key, value in row.missing_reasons.items() if key not in values},
        evidence=(*preserved, *evidence),
        company_context=observation.company_context,
        research_components=ResearchComponentsFromObservation(None if unqueried else observation, at),
        d25_financial_scores=None if unqueried else DeriveD25FinancialScores(
            observation, row.quote.price, settings.long_research, observed_at=at,
        ),
    )


__all__ = ["BuildCompanyReplayPublications", "VerifyCapturedCompanyPair"]
