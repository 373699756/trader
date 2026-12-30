"""Bind V6 to its published model decisions, without rerunning predictors."""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import date, datetime, time
from itertools import combinations
from zoneinfo import ZoneInfo

from trader.infra.serialization.fields import IsSha256Text
from trader.infra.settings.data_paths import DataPaths
from trader.infra.sqlite_policy import SQLiteIoPolicy
from trader.recommendation.application.pipeline.freeze_publish.freeze_events import (
    FreezeCommitted,
    FreezeObservation,
    HistoricalFreezeCommitted,
    HistoricalFreezeObservation,
    ProjectCommittedFreezeItem,
)
from trader.recommendation.application.ports.freeze_records import FreezeRecordUnavailableError
from trader.recommendation.application.research_boards import V8Result
from trader.recommendation.domain.market.models import Board, MarketQuote
from trader.recommendation.domain.market.return_probabilities import ValidReturnProbabilities
from trader.recommendation.domain.outcomes.prediction_target import PredictionTarget
from trader.recommendation.domain.publication.freeze_identity import ScoredFreeze
from trader.recommendation.domain.publication.historical_freeze import HistoricalFreezeRecord, HistoricalFreezeSnapshot
from trader.recommendation.domain.publication.models import ScoredDisposition, Strategy
from trader.recommendation.domain.scoring.profile_identity import (
    D25_MODEL_IDS,
    D25ScoreScale,
    ScoringProfileId,
    TomorrowScoreScale,
)
from trader.recommendation.domain.v6_ranking import (
    RankV6Candidates,
    V6Candidate,
    V6Comparison,
    V6Ranking,
    V6Selection,
    V6SourceError,
    V6Weights,
)
from trader.recommendation.infra.persistence.freeze_records import SQLiteFreezeRecords
from trader.recommendation.infra.persistence.freeze_trace_index import (
    ResearchTraceConflictError,
    SQLiteFreezeTraceIndex,
)
from trader.recommendation.infra.persistence.replay_capture import ReadReplayCapture, ReadReplayQuotes
from trader.training.application.research_audit import (
    CommittedResearchAudit,
    HistoricalResearchAudit,
    MatchesResearchAuditParent,
    ReplayCapture,
    ResearchPopulationAudit,
)

_SHANGHAI = ZoneInfo("Asia/Shanghai")
_BOARDS = frozenset((Board.MAIN.value, Board.CHINEXT.value, Board.STAR.value))
_ALLOWED = frozenset((ScoredDisposition.PASS.value, ScoredDisposition.OBSERVE_ONLY.value))


@dataclass(frozen=True, slots=True)
class _Source:
    version: str
    visible_at: datetime
    population: tuple[ResearchPopulationAudit, ...]
    valid_codes: frozenset[str]


def _check_event(
    event: FreezeCommitted | HistoricalFreezeCommitted,
    profile: ScoringProfileId,
    target: PredictionTarget,
    trade_date: date,
    as_of: datetime,
) -> None:
    versions = dict(event.input_versions)
    if (
        event.strategy is not target.strategy
        or event.trade_date != trade_date
        or event.freeze_hash is None
        or event.event_id != f"freeze-committed:{event.freeze_version}"
        or event.observed_at.utcoffset() is None
        or as_of.utcoffset() is None
        or event.observed_at.astimezone(_SHANGHAI).date() != trade_date
        or event.observed_at > as_of
        or len(versions) != len(event.input_versions)
        or versions.get("prediction_target") != target.identity
        or versions.get("execution_mode") != "production"
        or versions.get("production_authority") != "true"
        or not versions.get("native")
    ):
        raise V6SourceError("v6_event_mismatch")
    model = versions.get("score_model", "")
    model_id = versions.get("score_model_id")
    contract = versions.get("score_contract_hash")
    if target.strategy is Strategy.TOMORROW:
        valid = (
            versions.get("scoring_profile") == profile
            and versions.get("score_scale") == TomorrowScoreScale(profile)
            and model_id == model == contract
            and IsSha256Text(model)
        )
    else:
        name, _, digest = model.partition(":")
        valid = (
            versions.get("scoring_profile", profile) == profile
            and versions.get("score_scale") == D25ScoreScale(profile)
            and model_id == name == D25_MODEL_IDS[profile]
            and IsSha256Text(contract)
            and IsSha256Text(digest)
            and (profile == "v1" or bool(versions.get("rank_population")))
        )
    if not valid:
        raise V6SourceError("v6_model_mismatch")


def _bind_formal(
    record: HistoricalFreezeRecord,
    event: HistoricalFreezeCommitted,
    as_of: datetime,
) -> None:
    freeze = record.freeze
    close = datetime.combine(freeze.trade_date, time(15), tzinfo=_SHANGHAI)
    versions = dict(event.input_versions)
    evidence = versions.get(f"{freeze.strategy.value}_close_evidence")
    if not evidence or evidence != f"official-close:{versions['native']}":
        raise V6SourceError("v6_close_evidence_missing")
    if record.commit_kind == "close_fallback":
        versions["official_close"] = evidence
    elif record.commit_kind != "scheduled" or record.committed_at != close or event.observed_at != close:
        raise V6SourceError("v6_close_time_invalid")
    if (
        freeze.is_formal is not True
        or not close <= event.observed_at <= record.committed_at <= as_of
        or freeze.version != f"{event.freeze_version}:formal"
        or freeze.observed_at != event.observed_at
        or freeze.strategy is not event.strategy
        or freeze.trade_date != event.trade_date
        or freeze.stage != event.stage
        or freeze.parent_version != event.parent_version
        or freeze.config_version != event.config_version
        or freeze.strategy_version != event.strategy_version
        or freeze.filter_aggregates != event.filter_aggregates
        or freeze.input_versions != tuple(sorted(versions.items()))
        or tuple(sorted((item for item in event.items if item.selected), key=lambda item: item.code))
        != tuple(ProjectCommittedFreezeItem(item) for item in sorted(freeze.items, key=lambda item: item.code))
    ):
        raise V6SourceError("v6_formal_trace_mismatch")


def _local_observation(
    observation: HistoricalFreezeObservation, traces: SQLiteFreezeTraceIndex,
) -> HistoricalFreezeObservation:
    event = observation.event
    if event.stage == "local":
        return observation
    if not event.parent_version or not isinstance(observation.research_audit, HistoricalResearchAudit):
        raise V6SourceError("v6_parent_missing")
    parent = traces.get(event.parent_version, trade_date=event.trade_date)
    if (
        parent is None
        or not isinstance(parent.research_audit, HistoricalResearchAudit)
        or not MatchesResearchAuditParent(observation.research_audit, parent.research_audit)
        or parent.event.input_versions != event.input_versions
        or parent.event.strategy is not event.strategy
        or parent.event.observed_at > event.observed_at
    ):
        raise V6SourceError("v6_parent_mismatch")
    return parent


def _source(
    observation: FreezeObservation | HistoricalFreezeObservation,
    profile: ScoringProfileId,
    freeze: ScoredFreeze | HistoricalFreezeSnapshot,
    visible_at: datetime,
) -> _Source:
    event, audit = observation.event, observation.research_audit
    # The trace codec and the live audit constructor both authenticate the
    # sorted population and its hard-filter pairing before this projection.
    if (
        event.stage != "local"
        or not isinstance(audit, (CommittedResearchAudit, HistoricalResearchAudit))
        or audit.shadow_mode != "control_copy"
        or not audit.point_in_time_population
        or audit.freeze_version != event.freeze_version
        or audit.freeze_hash != event.freeze_hash
        or audit.input_version != dict(event.input_versions)["native"]
        or audit.input_observed_at is None
        or audit.input_observed_at > event.observed_at
        or len(audit.point_in_time_population) != freeze.population_count
        or len(audit.point_in_time_population) - len(audit.passed_candidates) != freeze.rejected_count
    ):
        raise V6SourceError("v6_population_mismatch")
    use = freeze.model_use
    if (
        use is None
        or not use.quality.trained_at <= use.adopted_at <= use.generated_at <= visible_at
        or use.quality.source_cutoff > event.trade_date
        or use.quote_as_of > use.generated_at
        or use.model_hash != dict(event.input_versions)["score_model"].rsplit(":", 1)[-1]
    ):
        raise V6SourceError("v6_model_not_visible")
    valid: set[str] = set()
    seats = {item.code: item for item in freeze.items if item.selected}
    for row in audit.point_in_time_population:
        decision = row.decision
        if decision is None or decision.received_at > audit.input_observed_at:
            raise V6SourceError("v6_decision_missing_or_late")
        if row.disposition == ScoredDisposition.REJECT.value:
            continue
        if row.disposition not in _ALLOWED or row.is_st or row.has_delisting_name:
            raise V6SourceError("v6_invalid_eligibility")
        if decision.local_score is None or decision.skip_reason is not None:
            continue
        probability = decision.target_probability
        if (
            probability is None
            or decision.price is None or decision.price <= 0
            or decision.amount is None or decision.amount < 0
            or row.board not in _BOARDS
            or row.quote_source_time.astimezone(_SHANGHAI).date() != event.trade_date
            or row.quote_source_time > use.quote_as_of
            or (profile != "v1" and decision.ranking_score is None)
            or (profile != "v1" and event.strategy is Strategy.TOMORROW
                and decision.ranking_score != probability * 100.0)
        ):
            raise V6SourceError("v6_score_incomplete")
        if (seat := seats.get(row.code)) is not None:
            selected_probability = (
                seat.tomorrow_probability if event.strategy is Strategy.TOMORROW else seat.d25_probability
            )
            if (
                selected_probability != probability
                or seat.downside_probability != decision.downside_probability
                or seat.neutral_probability != decision.neutral_probability
                or seat.local_score != decision.local_score
                or seat.board.value != row.board
                or seat.final_score != (decision.local_score if profile == "v1" else decision.ranking_score)
            ):
                raise V6SourceError("v6_selection_mismatch")
        valid.add(row.code)
    if not valid.issuperset(seats):
        raise V6SourceError("v6_selected_stock_unscored")
    return _Source(event.freeze_version, visible_at, audit.point_in_time_population, frozenset(valid))


def _same_quote(left: ResearchPopulationAudit, right: ResearchPopulationAudit, *, common: bool) -> bool:
    if left.code != right.code or left.board != right.board or left.industry != right.industry:
        return False
    # A profile that did not request a directed refresh keeps the discovery
    # quote. This difference is allowed only outside the scored intersection.
    if not common and left.requested_for_refresh != right.requested_for_refresh:
        return True
    first, second = left.decision, right.decision
    return (
        first is not None and second is not None
        and left.data_version == right.data_version
        and left.quote_source == right.quote_source
        and left.quote_source_time == right.quote_source_time
        and first.received_at == second.received_at
        and first.price == second.price
        and first.amount == second.amount
    )


def _candidate(rows: tuple[ResearchPopulationAudit, ...]) -> V6Candidate:
    first = rows[0]
    decisions = tuple(row.decision for row in rows if row.decision is not None)
    if len(decisions) != len(rows):
        raise V6SourceError("v6_common_scores_mismatch")
    a, b, c = decisions[:3]
    tcn = decisions[3] if len(decisions) == 4 else None
    if (
        a.local_score is None or any(item.local_score != a.local_score for item in decisions)
        or a.target_probability is None or b.target_probability is None or c.target_probability is None
        or c.ranking_score is None or a.price is None or a.amount is None
    ):
        raise V6SourceError("v6_common_scores_mismatch")
    if tcn is not None and not ValidReturnProbabilities(
        tcn.downside_probability, tcn.neutral_probability, tcn.target_probability,
    ):
        raise V6SourceError("v6_invalid_return_probabilities")
    restrictions = sorted({item.execution_gate for item in decisions if item.execution_gate})
    observe = any(item.disposition == ScoredDisposition.OBSERVE_ONLY.value for item in rows)
    return V6Candidate(
        code=first.code, board=first.board, industry=first.industry, price=a.price, amount=a.amount,
        quote_source_time=first.quote_source_time, local_score=a.local_score, v1_probability=a.target_probability,
        v2_probability=b.target_probability, v3_probability=c.target_probability, v3_ranking_score=c.ranking_score,
        v5_probability=tcn.target_probability if tcn is not None else None,
        voter_downside=tuple(item.downside_probability for item in decisions[:3] if item.downside_probability is not None),
        voter_neutral=tuple(item.neutral_probability for item in decisions[:3] if item.neutral_probability is not None),
        disposition=ScoredDisposition.OBSERVE_ONLY.value if observe else ScoredDisposition.PASS.value,
        execution_gate=",".join(restrictions) if restrictions else None,
    )


@dataclass(frozen=True, slots=True)
class _Population:
    candidates: tuple[V6Candidate, ...]
    strategy: Strategy
    trade_date: date
    sources: tuple[_Source, ...]
    weights: V6Weights

    def rank(self, selection: V6Selection = V6Selection.FIXED) -> V6Ranking:
        return RankV6Candidates(
            self.candidates,
            strategy=self.strategy,
            trade_date=self.trade_date,
            observed_at=max(source.visible_at for source in self.sources),
            population_count=len(self.sources[0].population),
            source_counts=tuple(len(source.valid_codes) for source in self.sources),
            source_versions=tuple(source.version for source in self.sources),
            weights=self.weights,
            selection=selection,
        )


def _population(
    sources: tuple[_Source, ...], target: PredictionTarget, trade_date: date, weights: V6Weights,
) -> _Population:
    if len(sources) != len(weights.profiles) or len({len(source.population) for source in sources}) != 1:
        raise V6SourceError("v6_population_size_mismatch")
    common = sources[0].valid_codes.intersection(*(source.valid_codes for source in sources[1:]))
    candidates: list[V6Candidate] = []
    for rows in zip(*(source.population for source in sources), strict=True):
        included = rows[0].code in common
        if any(not _same_quote(left, right, common=included) for left, right in combinations(rows, 2)):
            raise V6SourceError("v6_market_batch_mismatch")
        if included:
            candidates.append(_candidate(rows))
    return _Population(tuple(candidates), target.strategy, trade_date, sources, weights)


def _live_source(
    observation: FreezeObservation, profile: ScoringProfileId, target: PredictionTarget, trade_date: date, as_of: datetime,
) -> _Source:
    source = observation.materialize()
    event = source.event
    _check_event(event, profile, target, trade_date, as_of)
    freeze = event.projection
    if (
        freeze is None or freeze.is_formal or freeze.preview_context is not None
        or event.freeze_hash != freeze.content_hash or event.freeze_version != freeze.version
        or event.input_versions != freeze.input_versions or event.observed_at != freeze.observed_at
        or freeze.trade_date != trade_date or freeze.strategy is not target.strategy
    ):
        raise V6SourceError("v6_live_projection_mismatch")
    if freeze.model_use is None or freeze.model_use.generated_at > as_of:
        raise V6SourceError("v6_model_not_visible")
    return _source(source, profile, freeze, max(event.observed_at, freeze.model_use.generated_at))


def LiveV1Industries(
    observation: FreezeObservation, target: PredictionTarget, as_of: datetime,
) -> tuple[tuple[str, str], ...]:
    population = LiveV1Population(observation, target, as_of)
    return tuple((item.code, item.industry) for item in population if item.disposition in _ALLOWED)


def LiveV1Population(
    observation: FreezeObservation, target: PredictionTarget, as_of: datetime,
) -> tuple[ResearchPopulationAudit, ...]:
    return _live_source(observation, "v1", target, as_of.date(), as_of).population


def RankV6Observations(
    v1: FreezeObservation, v2: FreezeObservation, v3: FreezeObservation,
    *, target: PredictionTarget, trade_date: date, as_of: datetime, weights: V6Weights,
    v5: FreezeObservation | None = None,
) -> V6Ranking:
    """Live snapshots must all carry the same market batch, including unselected rows."""
    def live(observation: FreezeObservation, profile: ScoringProfileId) -> _Source:
        return _live_source(observation, profile, target, trade_date, as_of)

    try:
        sources: tuple[_Source, ...] = (live(v1, "v1"), live(v2, "v2"), live(v3, "v3"))
        if weights.tcn > 0:
            if v5 is None:
                raise V6SourceError("v6_waiting_sources")
            sources = (*sources, live(v5, "v5"))
        return _population(sources, target, trade_date, weights).rank()
    except V6SourceError:
        raise
    except (TypeError, ValueError) as exc:
        raise V6SourceError("v6_invalid_live_observation") from exc


def _match_quotes(
    result: V6Ranking | V8Result, market: tuple[MarketQuote, ...], directed: tuple[MarketQuote, ...],
) -> tuple[MarketQuote, ...]:
    expected: dict[str, tuple[datetime, float, float | None]]
    if isinstance(result, V6Ranking):
        expected = {row.code: (row.quote_source_time, row.price, row.amount) for row in result.seats}
    elif result.close is not None:
        expected = {
            position.code: (anchor.source_time, position.price, None)
            for position, anchor in zip(result.basket.positions, result.close.anchors, strict=True)
        }
    else:
        raise ValueError("v8_close_capture_missing")
    matched: dict[str, MarketQuote] = {}
    for quote in (*market, *directed):
        key = expected.get(quote.code)
        if key is None:
            continue
        stamp, price, amount = key
        if (
            quote.source_time == stamp and quote.price == price
            and stamp <= quote.received_time <= result.observed_at
            and (amount is None or quote.amount == amount)
        ):
            matched[quote.code] = quote
    return tuple(matched.values())


def LiveV6Quotes(observation: FreezeObservation, ranking: V6Ranking) -> tuple[MarketQuote, ...]:
    audit = observation.research_audit
    if not isinstance(audit, CommittedResearchAudit) or audit.freeze_version != ranking.source_versions[0]:
        return ()
    capture = audit.replay_capture
    if capture is None:
        return ()
    return _match_quotes(ranking, capture.market_quotes, capture.directed_quotes)


class V6SourceReader:
    """Read matched immutable daily records and their local research traces only."""

    def __init__(self, paths: DataPaths, *, sqlite_policy: SQLiteIoPolicy) -> None:
        self._paths = paths
        self._sqlite_policy = sqlite_policy

    def _formal(
        self, profile: ScoringProfileId, target: PredictionTarget, day: date, as_of: datetime,
    ) -> tuple[_Source, HistoricalFreezeObservation]:
        records = SQLiteFreezeRecords(
            self._paths.recommendation(profile) / "freeze.sqlite3", sqlite_policy=self._sqlite_policy,
        )
        traces = SQLiteFreezeTraceIndex(self._paths.research(profile), sqlite_policy=self._sqlite_policy)
        try:
            record = records.load_history(target.strategy, day)
            if record is None:
                raise V6SourceError("v6_freeze_missing")
            observation = traces.get(record.freeze.version.removesuffix(":formal"), trade_date=day)
            if observation is None:
                raise V6SourceError("v6_trace_missing")
            _check_event(observation.event, profile, target, day, as_of)
            _bind_formal(record, observation.event, as_of)
            local = _local_observation(observation, traces)
            return _source(local, profile, record.freeze, record.committed_at), local
        except (V6SourceError, InterruptedError):
            raise
        except (FreezeRecordUnavailableError, ResearchTraceConflictError, sqlite3.Error, OSError, ValueError, TypeError) as exc:
            raise V6SourceError("v6_source_unavailable") from exc

    def _closed_population(
        self,
        target: PredictionTarget,
        trade_date: date,
        as_of: datetime,
        weights: V6Weights,
    ) -> _Population:
        sources = tuple(self._formal(profile, target, trade_date, as_of)[0] for profile in weights.profiles)
        return _population(sources, target, trade_date, weights)

    def rank(self, target: PredictionTarget, trade_date: date, *, as_of: datetime, weights: V6Weights) -> V6Ranking:
        return self._closed_population(target, trade_date, as_of, weights).rank()

    def compare(
        self,
        target: PredictionTarget,
        trade_date: date,
        *,
        as_of: datetime,
        weights: V6Weights,
    ) -> V6Comparison:
        pool = self._closed_population(target, trade_date, as_of, weights)
        return V6Comparison(
            original=pool.rank(V6Selection.ORIGINAL),
            fixed=pool.rank(),
            continuous=pool.rank(V6Selection.CONTINUOUS),
            industry_limited=pool.rank(V6Selection.INDUSTRY_LIMITED),
        )

    def closing_quotes(self, result: V6Ranking | V8Result) -> tuple[MarketQuote, ...]:
        """Bind display fields to the exact V1 quotation used by each frozen seat."""
        root = self._paths.research("v1")
        day = result.trade_date
        if isinstance(result, V6Ranking):
            traces = SQLiteFreezeTraceIndex(root, sqlite_policy=self._sqlite_policy)
            version = result.source_versions[0]
            observation = traces.get(version, trade_date=day)
            if (
                observation is None or not observation.replay_digest or observation.event.freeze_version != version
                or observation.event.strategy is not result.strategy or observation.event.stage != "local"
                or observation.event.observed_at > result.observed_at
            ):
                raise V6SourceError("v6_trace_missing")
            digest = observation.replay_digest
        else:
            if result.close is None:
                raise ValueError("v8_close_capture_missing")
            digest = result.close.capture_digest
        market, directed = ReadReplayQuotes(root, day, digest)
        return _match_quotes(result, market, directed)

    def eligible_industries(
        self, target: PredictionTarget, trade_date: date, *, as_of: datetime,
    ) -> tuple[tuple[str, str], ...]:
        """V1 hard-filter survivors include stocks that lack a model score."""
        source, _ = self._formal("v1", target, trade_date, as_of)
        return tuple((item.code, item.industry) for item in source.population if item.disposition in _ALLOWED)

    def v9_close(
        self, target: PredictionTarget, day: date, as_of: datetime,
    ) -> tuple[tuple[ResearchPopulationAudit, ...], tuple[MarketQuote, ...], str, datetime]:
        source, local = self._formal("v1", target, day, as_of)
        digest = local.replay_digest
        if not digest:
            raise ValueError("v9_close_capture_missing")
        market, directed = ReadReplayQuotes(self._paths.research("v1"), day, digest)
        return source.population, (*market, *directed), digest, source.visible_at

    def v8_close(
        self, target: PredictionTarget, day: date, as_of: datetime,
    ) -> tuple[ReplayCapture, str, tuple[tuple[str, str], ...]]:
        source, local = self._formal("v1", target, day, as_of)
        audit, digest = local.research_audit, local.replay_digest
        if not digest or not isinstance(audit, HistoricalResearchAudit):
            raise ValueError("v8_close_capture_missing")
        capture = ReadReplayCapture(self._paths.research("v1"), day, digest)
        native = capture.native
        if (
            native.strategy is not Strategy.TOMORROW or native.input_version != audit.input_version
            or native.config_version != local.event.config_version or native.evaluated_at != audit.input_observed_at
            or str(capture.sequence) != local.event.freeze_version.partition(":local:")[2].partition(":")[0]
        ):
            raise ValueError("v8_close_capture_mismatch")
        features = {item.quote.code: item for item in native.market_features}
        features.update((item.quote.code, item) for item in native.candidate_features)
        industries = []
        for row in source.population:
            if row.disposition not in _ALLOWED:
                continue
            feature = features.get(row.code)
            if (
                feature is None or row.decision is None or row.data_version != feature.quote.data_version
                or row.quote_source_time != feature.quote.source_time or row.decision.price != feature.quote.price
                or row.decision.received_at != feature.quote.received_time or row.decision.amount != feature.quote.amount
            ):
                raise ValueError("v8_close_capture_mismatch")
            industries.append((row.code, row.industry))
        return capture, digest, tuple(industries)


__all__ = ["LiveV1Industries", "LiveV1Population", "LiveV6Quotes", "RankV6Observations", "V6SourceReader"]
