"""Build recommendation policy from validated strategy settings."""

from __future__ import annotations

from trader.infra.settings.models import GptScheduleSettings, MarketSessionSettings, PipelineSettings
from trader.recommendation.application.pipeline.policy import RecommendationPolicy, RecommendationSelectionSettings
from trader.recommendation.application.runtime.cadence import CadencePolicy
from trader.recommendation.application.runtime.gpt_schedule import GptDayPolicy
from trader.recommendation.domain.candidate.filters import HardFilterPolicy
from trader.recommendation.domain.evidence.review import RiskRule
from trader.recommendation.domain.market.models import Board
from trader.recommendation.domain.market.quote_freshness import DEFAULT_QUOTE_SESSION_TIMES, QuoteSessionTimes
from trader.recommendation.domain.publication.long_groups import (
    LongGroupDefinition,
    LongGroupSectionDefinition,
    LongWatchItemDefinition,
)
from trader.recommendation.domain.publication.models import Strategy
from trader.recommendation.domain.risk.fusion import FusionPolicy
from trader.recommendation.infra.settings.models import LongWatchlist, StrategySettings


def _sessions(settings: MarketSessionSettings) -> QuoteSessionTimes:
    return QuoteSessionTimes(
        settings.morning_open, settings.morning_close, settings.afternoon_open, settings.afternoon_close,
    )


def BuildCadencePolicy(settings: PipelineSettings) -> CadencePolicy:
    return CadencePolicy.from_seconds(settings.cadence_seconds, sessions=_sessions(settings.market_sessions))


def BuildGptDayPolicy(settings: GptScheduleSettings) -> GptDayPolicy:
    return GptDayPolicy(
        sessions=_sessions(settings.sessions),
        prepare_time=settings.prepare_time, news_times=settings.news_times,
        market_scan_time=settings.market_scan_time, first_review_time=settings.first_review_time,
        final_selection_time=settings.final_selection_time, publish_time=settings.publish_time,
        second_review_time=settings.second_review_time, request_cutoff=settings.request_cutoff,
        event_search_limit=settings.event_search_limit, hotspot_stock_limit=settings.hotspot_stock_limit,
    )


def BuildRecommendationPolicy(
    settings: StrategySettings, *, quote_sessions: QuoteSessionTimes = DEFAULT_QUOTE_SESSION_TIMES,
) -> RecommendationPolicy:
    return RecommendationPolicy(
        strategy_version=settings.strategy_version,
        company_scoring=settings.company_scoring,

        fusion=FusionPolicy(
            local_risk_cap=settings.fusion.local_risk_cap,
        ),
        selection=RecommendationSelectionSettings(
            default_top_k=settings.selection.default_top_k,
            maximum_top_k=settings.selection.maximum_top_k,
            observation_margin=settings.selection.observation_margin,
            thresholds=settings.selection.thresholds,
            maximum_board_fraction=settings.selection.maximum_board_fraction,
            competition_group_limits={
                Board(name): limit for name, limit in settings.selection.competition_group_limits.items()
            },
            minimum_board_reliability=settings.selection.minimum_board_reliability,
            review_candidate_limit=settings.selection.review_candidate_limit,
        ),
        dimension_weights={Strategy(name): weights for name, weights in settings.dimension_weights.items()},
        board_policy_version=settings.board_policy_version,
        board_local_strategy_weights={
            Strategy(strategy): {Board(board): weights for board, weights in boards.items()}
            for strategy, boards in settings.board_local_strategy_weights.items()
        },
        local_component_weights={
            Strategy(strategy): weights for strategy, weights in settings.local_component_weights.items()
        },
        risk_rules={
            rule.risk_code: RiskRule(
                risk_code=rule.risk_code,
                severity=rule.severity,
                penalty=rule.penalty,
                minimum_confidence=rule.minimum_confidence,
                group=rule.group,
                evidence_ttl_hours=rule.evidence_ttl_hours,
                veto=rule.veto,
                allowed_evidence_types=rule.allowed_evidence_types,
                strategies=rule.strategies,
                trigger_factor=rule.trigger_factor,
                trigger_operator=rule.trigger_operator,
                trigger_thresholds=rule.trigger_thresholds,
                combination_mode=rule.combination_mode,
                risk_fact_id_fields=rule.risk_fact_id_fields,
                local_trigger_enabled=rule.local_trigger_enabled,
            )
            for rule in settings.risk_rules
        },
        hard_filter=HardFilterPolicy(
            quote_sessions=quote_sessions,
            blacklist_codes=frozenset(settings.hard_filters.blacklist_codes),
            structured_risk_thresholds=settings.hard_filters.structured_risk_thresholds,
        ),
    )


def BuildLongItemDefinitions(watchlist: LongWatchlist) -> tuple[LongWatchItemDefinition, ...]:
    return tuple(
        LongWatchItemDefinition(item.code, item.name, item.industry, item.selected_on, item.selection_price, item.filing)
        for item in watchlist.items
    )


def BuildLongGroupDefinitions(watchlist: LongWatchlist) -> tuple[LongGroupDefinition, ...]:
    return tuple(
        LongGroupDefinition(
            name=group.name,
            category=group.category,
            codes=group.codes,
            source=group.source,
            source_section=group.source_section,
            sections=tuple(
                LongGroupSectionDefinition(section.source_section, section.codes) for section in group.sections
            ),
        )
        for group in watchlist.groups
    )


__all__ = [
    "BuildCadencePolicy",
    "BuildGptDayPolicy",
    "BuildLongGroupDefinitions",
    "BuildLongItemDefinitions",
    "BuildRecommendationPolicy",
]
