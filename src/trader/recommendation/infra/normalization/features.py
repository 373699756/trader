"""Convert normalized quotes and cached history into domain feature snapshots."""

from __future__ import annotations

import math
from collections import defaultdict
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import date, datetime
from typing import TYPE_CHECKING, Protocol, TypedDict, cast
from zoneinfo import ZoneInfo

if TYPE_CHECKING:
    from typing_extensions import Unpack

    from trader.recommendation.infra.settings.models import StrategySettings

from trader.infra.cache_contracts import BoundedCache, CacheIdentity, RequestKey
from trader.infra.serialization.canonical import ContentHash
from trader.recommendation.application.runtime.round_inputs import RoundFactorInputs, RoundFactors
from trader.recommendation.domain.candidate.filters import BoardForCode
from trader.recommendation.domain.market.factors import Clamp, WeightedScore
from trader.recommendation.domain.market.feature_contracts import (
    CalculateProfileQfqAlpha,
    QfqPriceAnchors,
)
from trader.recommendation.domain.market.history_alignment import ModelHistoryQuality
from trader.recommendation.domain.market.history_metrics import (
    DailyBar,
    HistoryContext,
    HistorySessionKind,
    RequireQfqHistory,
)
from trader.recommendation.domain.market.models import (
    Board,
    CrossSectionStats,
    FeatureSnapshot,
    MarketQuote,
)
from trader.recommendation.domain.market.news import DeriveNewsSignals, NewsSignalPolicy
from trader.recommendation.domain.market.price_basis import HistoryPriceBasis, ResolveHistoryPriceScale
from trader.recommendation.domain.market.research import (
    DeriveCorporateRiskFeatures,
    DeriveD25FinancialScores,
    DeriveLatestDisclosedReportLoss,
    DeriveLongResearchFeatures,
    DeriveMarketRegime,
    FeatureComponentWeightPolicy,
    LongResearchInputs,
    LongResearchPolicy,
    MarketRegimePolicy,
    ResearchComponentsFromObservation,
    ResearchObservation,
)
from trader.recommendation.domain.market.tail import (
    DeriveTailSignals,
    MinuteBar,
    TailSignalEvidence,
    TailSignalPolicy,
)
from trader.recommendation.domain.market.v3.tomorrow_features import V3_PRIOR_SESSIONS, V3_SIGNAL_KEYS, BuildV3Signals
from trader.recommendation.domain.publication.preview import PreviewContext
from trader.recommendation.domain.risk.downside import DeriveEntrySetupValues
from trader.recommendation.infra.normalization.factor_history import (
    BuildFactorHistory,
    CompletedHistoryClose,
    FactorHistory,
)
from trader.recommendation.infra.normalization.feature_cross_section import (
    BuildCrossSectionFeatures,
    CrossSectionReferences,
)
from trader.recommendation.infra.normalization.feature_math import (
    BuildStructuredEvidence,
    CalculateBreakoutScore,
    CalculateCloseLocation,
    CalculateMaDeviationInverse,
    CalculateMaPosition,
    CalculateOptionalBandScore,
    CalculatePriceVolumeConfirmation,
    CalculateSlopeScore,
    FindMissingQuoteFields,
)
from trader.recommendation.infra.normalization.feature_risks import ExtremeStructureRisks
from trader.recommendation.infra.normalization.history_price_basis import RebaseHistoryPrices

_SHANGHAI = ZoneInfo("Asia/Shanghai")
_LATEST_FACTOR_INPUTS = RequestKey({"inputs": "latest"})




class FeatureBuildOptions(TypedDict, total=False):
    collected_at: datetime | None
    round_factors: RoundFactors | None
    cross_section_reference: Mapping[str, Mapping[str, float | None]] | None
    cross_section_normalization_reference: Mapping[str, Mapping[str, CrossSectionStats]] | None
    research_observations: Mapping[str, ResearchObservation] | None
    intraday_minutes: Mapping[str, Sequence[MinuteBar]] | None
    history_summaries: Mapping[str, HistoryContext] | None
    history_price_bases: Mapping[str, HistoryPriceBasis] | None
    preview_context: PreviewContext | None
    check_budget: Callable[[], None] | None


class _FeatureGroupOptions(FeatureBuildOptions):
    data_version: str


class StandardizedFeatureBuilderPort(Protocol):
    def with_intraday(
        self,
        features: tuple[FeatureSnapshot, ...],
        minutes: Mapping[str, Sequence[MinuteBar]],
        observed_at: datetime,
    ) -> tuple[FeatureSnapshot, ...]: ...

    def build(
        self,
        quotes: Sequence[MarketQuote],
        histories: Mapping[str, tuple[DailyBar, ...]],
        observed_at: datetime,
        **options: Unpack[FeatureBuildOptions],
    ) -> tuple[FeatureSnapshot, ...]: ...




@dataclass(frozen=True)
class _QuoteFactorInputs:
    """Only quote facts read by base arithmetic; observation health stays outside."""

    code: str
    observation_date: str
    price: float | None
    high: float | None
    low: float | None
    pct_change: float | None
    amount: float | None
    amplitude: float | None
    volume: float | None
    exchange_limit_pct: float | None
    has_price_limit: bool | None

    @classmethod
    def from_quote(cls, quote: MarketQuote) -> _QuoteFactorInputs:
        return cls(
            quote.code,
            quote.source_time.astimezone(_SHANGHAI).date().isoformat(),
            quote.price,
            quote.high,
            quote.low,
            quote.pct_change,
            quote.amount,
            quote.amplitude,
            quote.volume,
            quote.exchange_limit_pct,
            quote.has_price_limit,
        )


@dataclass(frozen=True)
class _CachedQuoteFactors:
    inputs: _QuoteFactorInputs
    history: FactorHistory
    # Only callers without published summaries need to retain raw fallback inputs.
    raw_history: tuple[DailyBar, ...] | None
    values: tuple[tuple[str, float | None], ...]

    def matches(self, inputs: _QuoteFactorInputs, history: FactorHistory) -> bool:
        return self.inputs == inputs and self.history == history


class FeatureBuilder:
    @classmethod
    def from_settings(
        cls,
        strategy: StrategySettings,
        horizons: tuple[int, ...],
        cache: BoundedCache[object],
    ) -> FeatureBuilder:
        return cls(
            strategy.news_signal,
            strategy.tomorrow_tail_signal,
            strategy.market_regime,
            strategy.long_research,
            strategy.feature_component_weights,
            model_momentum_horizons=horizons,
            v3_tomorrow_signals=strategy.scoring_profile == "v3",
            cache=cache,
        )

    def __init__(  # noqa: PLR0913 - feature builder receives explicit policy owners at the composition boundary
        self,
        news_signal_policy: NewsSignalPolicy,
        tail_signal_policy: TailSignalPolicy,
        market_regime_policy: MarketRegimePolicy,
        long_research_policy: LongResearchPolicy,
        feature_component_weights: FeatureComponentWeightPolicy,
        *,
        model_momentum_horizons: tuple[int, ...] = (20, 40, 60),
        v3_tomorrow_signals: bool = False,
        cache: BoundedCache[object] | None = None,
    ) -> None:
        if (
            not model_momentum_horizons
            or any(horizon < 1 for horizon in model_momentum_horizons)
            or len(set(model_momentum_horizons)) != len(model_momentum_horizons)
        ):
            raise ValueError("model momentum horizons must be positive and unique")
        self._news_signal_policy = news_signal_policy
        self._tail_signal_policy = tail_signal_policy
        self._market_regime_policy = market_regime_policy
        self._long_research_policy = long_research_policy
        self._feature_component_weights = feature_component_weights
        self._model_momentum_horizons = tuple(model_momentum_horizons)
        self._v3_tomorrow_signals = v3_tomorrow_signals
        self._anchor_horizons = tuple(dict.fromkeys((1, 3, 5, *model_momentum_horizons)))
        self._cache = cache
        self._base_policy_identity = ContentHash(feature_component_weights)

    def build(
        self,
        quotes: Sequence[MarketQuote],
        histories: Mapping[str, tuple[DailyBar, ...]],
        observed_at: datetime,
        **options: Unpack[FeatureBuildOptions],
    ) -> tuple[FeatureSnapshot, ...]:
        check_budget = options.get("check_budget")
        if check_budget is not None:
            check_budget()
        RequireQfqHistory(histories)
        grouped: dict[str, list[MarketQuote]] = defaultdict(list)
        for quote in quotes:
            grouped[quote.data_version].append(quote)
        built: dict[str, FeatureSnapshot] = {}
        for data_version, group_quotes in grouped.items():
            if check_budget is not None:
                check_budget()
            for snapshot in self._build_group(
                tuple(group_quotes),
                histories,
                observed_at,
                data_version=data_version,
                collected_at=options.get("collected_at"),
                round_factors=options.get("round_factors"),
                cross_section_reference=options.get("cross_section_reference"),
                cross_section_normalization_reference=options.get("cross_section_normalization_reference"),
                research_observations=options.get("research_observations"),
                intraday_minutes=options.get("intraday_minutes"),
                history_summaries=options.get("history_summaries"),
                history_price_bases=options.get("history_price_bases"),
                preview_context=options.get("preview_context"),
                check_budget=check_budget,
            ):
                built[snapshot.quote.code] = snapshot
        if check_budget is not None:
            check_budget()
        return tuple(built[quote.code] for quote in quotes)

    def _build_group(
        self,
        quotes: Sequence[MarketQuote],
        histories: Mapping[str, tuple[DailyBar, ...]],
        observed_at: datetime,
        **options: Unpack[_FeatureGroupOptions],
    ) -> tuple[FeatureSnapshot, ...]:
        data_version = options["data_version"]
        cross_section_reference = options.get("cross_section_reference")
        cross_section_normalization_reference = options.get("cross_section_normalization_reference")
        research_observations = options.get("research_observations")
        intraday_minutes = options.get("intraday_minutes")
        history_summaries = options.get("history_summaries")
        history_price_bases = options.get("history_price_bases") or {}
        check_budget = options.get("check_budget")
        raw: dict[str, dict[str, float | None]] = {}
        v3_signals: dict[str, tuple[float | None, ...]] = {}
        basis_failures: set[str] = set()
        parsed_dates: dict[str, date] = {}
        collected_at = options.get("collected_at") if options.get("preview_context") is None else None
        if collected_at is not None and (
            collected_at.utcoffset() is None or observed_at.utcoffset() is None
            or collected_at.astimezone(_SHANGHAI).date() != observed_at.astimezone(_SHANGHAI).date()
        ):
            collected_at = None
        round_factors = options.get("round_factors") if options.get("preview_context") is None else None
        # A live wave already shares matching inputs. Serializing changing quotes
        # to the cross-round cache costs more than recomputing their arithmetic.
        use_cache = round_factors is None
        for quote in quotes:
            if check_budget is not None:
                check_budget()
            original_bars = histories.get(quote.code, ())
            original_context = (history_summaries or {}).get(quote.code)
            basis = history_price_bases.get(quote.code)
            historical_closes = _basis_closes(basis, original_bars, original_context, parsed_dates)
            # A quote may be produced while its request is in flight. Only its
            # own verified receipt can advance the cut for the price anchor.
            basis_at = observed_at
            if (
                collected_at is not None and quote.received_time.utcoffset() is not None
                and observed_at < quote.received_time <= collected_at
            ):
                basis_at = quote.received_time
            scale = ResolveHistoryPriceScale(
                quote, basis, observed_at=basis_at,
                historical_closes=historical_closes,
                preview_context=options.get("preview_context"),
            )
            bars: tuple[DailyBar, ...]
            context: HistoryContext | None
            if scale is None:
                basis_failures.add(quote.code)
            elif self._v3_tomorrow_signals and basis is not None:
                v3_signals[quote.code] = _v3_signals(
                    quote,
                    original_bars,
                    original_context,
                    basis,
                    scale,
                )
            inputs = None
            if round_factors is not None:
                inputs = RoundFactorInputs(
                    quote, original_bars, original_context, basis, scale,
                    self._model_momentum_horizons, self._base_policy_identity,
                )
                shared = round_factors.take(inputs)
                if shared is not None:
                    raw[quote.code] = shared
                    continue
            if scale is None:
                bars, context = (), None
            else:
                bars, context = RebaseHistoryPrices(
                    original_bars, original_context, scale,
                )
            raw[quote.code] = self._raw_features(quote, bars, context, use_cache)
            if round_factors is not None and inputs is not None:
                round_factors.offer(inputs, raw[quote.code])
        if check_budget is not None:
            check_budget()
        cross_sections = BuildCrossSectionFeatures(
            quotes,
            raw,
            data_version,
            CrossSectionReferences(cross_section_reference or {}, cross_section_normalization_reference or {}),
            cache=self._cache if use_cache else None,
        )
        if check_budget is not None:
            check_budget()

        snapshots: list[FeatureSnapshot] = []
        for quote in quotes:
            if check_budget is not None:
                check_budget()
            values = raw[quote.code]
            research_observation = (research_observations or {}).get(quote.code)
            candidate_evidence = tuple(research_observation.evidence if research_observation is not None else ())[:15]
            news_signals = DeriveNewsSignals(
                candidate_evidence,
                observed_at=observed_at,
                policy=self._news_signal_policy,
            )
            values.update(
                {
                    **cross_sections[quote.code].values,
                    "news_sentiment": news_signals.sentiment_score,
                    "evidence_freshness": news_signals.freshness_score,
                }
            )
            values["entry_quality"] = DeriveEntrySetupValues(quote, values).score
            market_regime = DeriveMarketRegime(values.get("market_breadth"), self._market_regime_policy)
            observation = research_observation or ResearchObservation()
            values.update(
                DeriveLongResearchFeatures(
                    observation,
                    LongResearchInputs(
                        price=quote.price,
                        industry_strength=values.get("industry_strength"),
                        low_volatility_score=values.get("low_volatility_score"),
                        low_drawdown_score=values.get("low_drawdown_score"),
                    ),
                    self._long_research_policy,
                    self._feature_component_weights,
                    observed_at=observed_at,
                )
            )
            values["latest_disclosed_report_loss"] = DeriveLatestDisclosedReportLoss(observation, observed_at)
            values.update(
                DeriveCorporateRiskFeatures(
                    observation.corporate_risk_facts,
                    observed_at,
                    window_complete=observation.corporate_risk_window_complete,
                )
            )
            values.update(
                ExtremeStructureRisks(
                    quote,
                    values,
                    observed_at,
                )
            )
            missing = tuple(
                sorted(
                    {
                        *(name for name, value in values.items() if value is None),
                        *FindMissingQuoteFields(quote),
                    }
                )
            )
            company_context = observation.company_context
            # Keep model-only inputs out of the shared factor cache, cross section
            # and missing-field penalties. Replay stores these values unchanged.
            if quote.code in v3_signals:
                values.update(zip(V3_SIGNAL_KEYS, v3_signals[quote.code], strict=True))
            financial_scores = None
            if company_context is not None:
                financial_scores = DeriveD25FinancialScores(
                    observation, quote.price, self._long_research_policy, observed_at=observed_at,
                )
            snapshots.append(
                FeatureSnapshot(
                    quote=quote,
                    values=values,
                    observed_at=observed_at,
                    history_days=(
                        history_summaries[quote.code].sample_count
                        if history_summaries is not None and quote.code in history_summaries
                        else len(histories.get(quote.code, ()))
                    ),
                    market_regime=market_regime,
                    missing_fields=missing,
                    evidence=(
                        BuildStructuredEvidence(quote, values, observed_at),
                        *candidate_evidence,
                    ),
                    normalization=cross_sections[quote.code].normalization,
                    research_components=ResearchComponentsFromObservation(research_observation, observed_at),
                    model_history_quality=(
                        ModelHistoryQuality("history_price_basis_unavailable") if quote.code in basis_failures else None
                    ),
                    missing_reasons=(
                        {"history_price_basis": "history_price_basis_unavailable"}
                        if quote.code in basis_failures else {}
                    ),
                    company_context=company_context,
                    d25_financial_scores=financial_scores,
                    preview_context=options.get("preview_context"),
                )
            )
        if check_budget is not None:
            check_budget()
        result = tuple(snapshots)
        return self.with_intraday(result, intraday_minutes, observed_at) if intraday_minutes is not None else result

    def with_intraday(
        self,
        features: tuple[FeatureSnapshot, ...],
        minutes: Mapping[str, Sequence[MinuteBar]],
        observed_at: datetime,
    ) -> tuple[FeatureSnapshot, ...]:
        """Extend accepted features without rebuilding history, research or cross sections."""
        result: list[FeatureSnapshot] = []
        for feature in features:
            signal = DeriveTailSignals(
                tuple(minutes.get(feature.quote.code, ())),
                observed_at=observed_at,
                policy=self._tail_signal_policy,
                preview_context=feature.preview_context,
            )
            values = {
                **feature.values,
                "tail_return_30m_pct": signal.return_pct,
                "tail_return_30m": signal.return_score,
                "tail_volume_ratio_raw": signal.volume_ratio,
                "tail_volume_ratio": signal.volume_score,
            }
            values.update(ExtremeStructureRisks(
                feature.quote, values, observed_at, valid_minute_count=signal.valid_bar_count,
            ))
            evidence = TailSignalEvidence(feature.quote.code, signal)
            result.append(replace(
                feature,
                values=values,
                missing_fields=tuple(sorted({
                    *(name for name in feature.missing_fields if name not in values),
                    *(name for name, value in values.items() if value is None and name not in V3_SIGNAL_KEYS),
                })),
                evidence=(
                    BuildStructuredEvidence(feature.quote, values, feature.observed_at),
                    *((evidence,) if evidence is not None else ()),
                    *(item for item in feature.evidence if item.evidence_type not in {
                        "structured_point_in_time", "intraday_tail",
                    }),
                ),
            ))
        return tuple(result)

    def _raw_features(
        self,
        quote: MarketQuote,
        bars: tuple[DailyBar, ...],
        history_summary: HistoryContext | None = None,
        use_cache: bool = True,
    ) -> dict[str, float | None]:
        inputs = _QuoteFactorInputs.from_quote(quote)
        observation_date = inputs.observation_date
        context = history_summary
        if context is not None and context.latest_trade_date > observation_date:
            context = None
            bars = tuple(bar for bar in bars if bar.trade_date < observation_date)
        history: FactorHistory | None = None

        def prepared_history(cached: _CachedQuoteFactors | None) -> FactorHistory:
            nonlocal history
            if history is None:
                history = (
                    cached.history
                    if context is None
                    and cached is not None
                    and cached.raw_history == bars
                    and cached.inputs.observation_date == observation_date
                    else BuildFactorHistory(bars, context, observation_date)
                )
            return history

        cache = self._cache if use_cache else None
        if cache is None:
            values = self._base_features(inputs, prepared_history(None))
        else:
            # Base factors depend on the same <=60-day facts in either profile.
            # Profile publication/model identities remain bound by DailyFeaturePack.
            identity = CacheIdentity(
                "quote_factor_inputs",
                "local_history",
                quote.code,
                _LATEST_FACTOR_INPUTS,
                observation_date,
                "quote_factors",
                "qfq",
                self._base_policy_identity,
            )

            def build() -> _CachedQuoteFactors:
                found = cache.get(identity)
                if found is not None and found.value is not None:
                    cached = cast(_CachedQuoteFactors, found.value)
                    if cached.matches(inputs, prepared_history(cached)):
                        return cached
                historical = prepared_history(None)
                result = _CachedQuoteFactors(
                    inputs,
                    historical,
                    bars if context is None else None,
                    tuple(sorted(self._base_features(inputs, historical).items())),
                )
                cache.put(
                    identity,
                    result,
                    data_version=quote.data_version,
                    source_time=quote.source_time,
                    received_at=quote.received_time,
                )
                return result

            found = cache.get(identity)
            cached = cast(_CachedQuoteFactors, found.value) if found is not None and found.value is not None else None
            if cached is None or not cached.matches(inputs, prepared_history(cached)):
                cached = cast(_CachedQuoteFactors, cache.coalesce(identity, build))
                # A concurrent owner may have different facts under the same
                # latest slot. Recheck its result before consuming it.
                if not cached.matches(inputs, prepared_history(cached)):
                    cached = build()
            values = dict(cached.values)
        qfq_alpha = {
            item.feature_id.value: item.value
            for item in CalculateProfileQfqAlpha(
                QfqPriceAnchors(
                    quote.price,
                    context.anchor_prices(self._anchor_horizons, observation_date) if context is not None
                    else tuple((days, CompletedHistoryClose(bars, days, observation_date)) for days in self._anchor_horizons),
                ),
                self._model_momentum_horizons,
            )
        }
        return {**values, **dict.fromkeys(_DEFERRED_FEATURES), **qfq_alpha}

    def _base_features(
        self,
        quote: _QuoteFactorInputs,
        history: FactorHistory,
    ) -> dict[str, float | None]:
        returns = history.returns(quote.price)
        ma5 = history.ma5
        ma10 = history.ma10
        ma20 = history.ma20
        ma60 = history.ma60
        volatility = history.volatility_20d
        drawdown = history.max_drawdown_20d
        amount_median = history.median_amount_20d
        volume_to_5d_average = _volume_to_5d_average(quote.volume, history.average_volume_5d)
        ma_position = CalculateMaPosition(quote.price, ma20, ma60)
        breakout = CalculateBreakoutScore(quote.price, history.breakout_high)
        slope = CalculateSlopeScore(ma5, ma20)
        capacity = (
            None
            if quote.amount is None
            or not math.isfinite(quote.amount)
            or amount_median is None
            or not math.isfinite(amount_median)
            or amount_median <= 0
            else Clamp(50.0 + 25.0 * quote.amount / amount_median)
        )
        limit = quote.exchange_limit_pct or (20.0 if BoardForCode(quote.code) in (Board.CHINEXT, Board.STAR) else 10.0)
        limit_proximity = (
            min(1.0, abs(quote.pct_change) / limit)
            if quote.has_price_limit is not False
            and quote.pct_change is not None
            and math.isfinite(quote.pct_change)
            and limit > 0
            else None
        )
        risk_adjusted = None
        if returns[20] is not None and volatility is not None and volatility > 0:
            risk_adjusted = Clamp(50.0 + returns[20] / volatility * 5.0)
        close_location = CalculateCloseLocation(quote.price, quote.high, quote.low)
        trend_score = (
            None
            if ma_position is None
            else WeightedScore(
                {"ma20_60_position": ma_position, "ma_slope": slope or 50.0},
                self._feature_component_weights.trend_score,
            )
        )
        ma20_deviation = (
            (quote.price / ma20 - 1.0) * 100.0
            if quote.price is not None and math.isfinite(quote.price) and ma20 is not None and ma20 > 0.0
            else None
        )
        prior_high = history.prior_high_20d
        breakout_deviation = (
            (quote.price / prior_high - 1.0) * 100.0
            if quote.price is not None and quote.price > 0.0 and prior_high is not None and prior_high > 0.0
            else None
        )
        return {
            "amount_median_20d": amount_median,
            "turnover_median_20d": history.median_turnover_20d,
            "return_3d": returns[3],
            "return_5d": returns[5],
            "return_10d": returns[10],
            "return_20d": returns[20],
            "return_60d": returns[60],
            "qfq_amihud_20d": history.amihud_20d,
            "qfq_average_amount_20d": history.average_amount_20d,
            "volatility_20d": volatility,
            "max_drawdown_20d": drawdown,
            "atr20_pct": history.atr20_pct,
            "ma5": ma5,
            "ma10": ma10,
            "ma20": ma20,
            "ma20_slope_pct": history.ma20_slope_pct,
            "volume_to_5d_average": volume_to_5d_average,
            "prior_high_20d": prior_high,
            "breakout_deviation_pct": breakout_deviation,
            "price_volume_confirmation": CalculatePriceVolumeConfirmation(returns[5], quote.amount, amount_median),
            "moderate_daily_return": CalculateOptionalBandScore(quote.pct_change, -2.0, 0.5, 5.0, 8.0),
            "ma20_60_position": ma_position,
            "ma20_60_structure": ma_position,
            "ma_slope": slope,
            "breakout_20d": breakout,
            "risk_adjusted_return_20d": risk_adjusted,
            "upward_consistency": history.upward_consistency_20d,
            "capacity_score": capacity,
            "moderate_amplitude": CalculateOptionalBandScore(quote.amplitude, 0.0, 1.0, 5.0, 12.0),
            "limit_distance_safety": None if limit_proximity is None else 100.0 * (1.0 - limit_proximity),
            "close_location": close_location,
            "price_executability": CalculateOptionalBandScore(quote.price, 1.0, 5.0, 100.0, 300.0),
            "ma20_deviation_inverse": CalculateMaDeviationInverse(quote.price, ma20),
            "trend_score": trend_score,
            "ma20_deviation_pct": ma20_deviation,
            "low_crowding_score": None if limit_proximity is None else 100.0 * (1.0 - limit_proximity),
            "limit_proximity": limit_proximity,
        }


def _v3_signals(
    quote: MarketQuote,
    bars: tuple[DailyBar, ...],
    context: HistoryContext | None,
    basis: HistoryPriceBasis,
    scale: float,
) -> tuple[float | None, ...]:
    day = basis.market_trade_date.isoformat()
    prior = tuple(bar for bar in bars if bar.trade_date < day)[-V3_PRIOR_SESSIONS:]
    if prior and prior[-1].trade_date != basis.previous_trade_date.isoformat():
        prior = ()
    # Keep calendar gaps in place. Reconstructing a price does not invalidate
    # the independently observed raw volume for that same trading session.
    closes = tuple(bar.close if bar.has_observed_qfq_close else None for bar in prior)
    # The 20 retained bars can include D. Only the matching context can supply
    # the omitted D-20 close, and a carried valuation must remain missing.
    if (
        len(closes) == V3_PRIOR_SESSIONS - 1 and bars[-1].trade_date == day
        and context is not None and context.latest_trade_date == day
        and V3_PRIOR_SESSIONS not in context.unobserved_close_offsets
    ):
        closes = (context.anchor_price(V3_PRIOR_SESSIONS, day), *closes)
    volumes = tuple(bar.volume if bar.session_kind is HistorySessionKind.TRADING else None for bar in prior[-5:])
    return BuildV3Signals(closes, volumes, quote.price / scale if quote.price is not None else None, quote.volume)


def _basis_closes(
    basis: HistoryPriceBasis | None, bars: tuple[DailyBar, ...], context: HistoryContext | None,
    parsed_dates: dict[str, date],
) -> dict[date, float]:
    needed = {anchor.trade_date for anchor in basis.anchors} if basis is not None else set()
    closes: dict[date, float] = {}
    for bar in bars:
        day = parsed_dates.get(bar.trade_date)
        if day is None:
            day = date.fromisoformat(bar.trade_date)
            parsed_dates[bar.trade_date] = day
        if day in needed:
            closes[day] = bar.close
    if context is not None and context.latest_trade_date:
        price = dict(context.return_anchors).get(0)
        if price is not None:
            latest = date.fromisoformat(context.latest_trade_date)
            if latest in needed:
                closes.setdefault(latest, price)
    return closes


_DEFERRED_FEATURES = (
    "price_volume_divergence",
    "latest_disclosed_report_loss",
    "financial_deterioration",
    "reduction_or_unlock",
    "shareholder_reduction_level",
    "unlock_risk",
    "pledge_risk",
    "negative_announcement_level",
    "major_shareholder_reduction",
    "financial_fraud_history",
    "official_investigation_history",
    "major_illegal_history",
    "fund_occupation_history",
    "illegal_guarantee_history",
    "forced_delisting_risk",
    "corporate_risk_window_unavailable",
    "news_sentiment",
    "evidence_freshness",
    "value_score",
    "growth_score",
    "quality_score",
    "industry_policy_score",
    "risk_protection_score",
    "short_term_overheat",
    "intraday_reversal",
    "liquidity_contraction",
    "trend_breakdown",
    "entry_quality",
)


def _volume_to_5d_average(volume: float | None, average_volume: float | None) -> float | None:
    if (
        volume is None
        or not math.isfinite(volume)
        or volume < 0.0
        or average_volume is None
        or not math.isfinite(average_volume)
        or average_volume <= 0.0
    ):
        return None
    return volume / average_volume


__all__ = [
    "FeatureBuilder",
    "StandardizedFeatureBuilderPort",
]
