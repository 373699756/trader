"""The complete read-only HTTP product surface."""

from __future__ import annotations

from datetime import date
from functools import partial

from flask import Blueprint, Flask, Response, jsonify, render_template, request

from trader.http_api.freeze_sse import FreezeEventResponse
from trader.http_api.response.freeze_projection import SerializeError, SerializeFreezeView, SerializeOutcomeSummary
from trader.http_api.response.model_quality import ProjectModelOverview
from trader.http_api.response.research import SerializeHotspots, SerializeResearchCurrent, SerializeResearchStatus
from trader.http_api.response.status_projection import SerializeRuntimeStatus
from trader.http_api.route_services import ProfiledWebServices, UnifiedWebServices, WebServices
from trader.recommendation.application.history_quotes import HistoryQuoteMonth
from trader.recommendation.application.pipeline.freeze_publish.event_stream import UnifiedSubscriberLimitError
from trader.recommendation.application.pipeline.freeze_publish.read_only_queries import (
    FreezeView,
    HistoryPendingError,
    UnifiedFreezeQueries,
)
from trader.recommendation.domain.evidence.hotspots import HOTSPOT_SOURCE_DOMAINS
from trader.recommendation.domain.outcomes.prediction_target import PredictionTarget
from trader.recommendation.domain.publication.models import Strategy

RouteResponse = Response | tuple[Response, int]
def RegisterRoutes(app: Flask, services: WebServices | None) -> None:
    app.register_blueprint(_create_product_blueprint(services))


def _create_product_blueprint(services: WebServices | None) -> Blueprint:
    blueprint = Blueprint("product", __name__)
    blueprint.before_request(partial(_invalid_profile_response, services))

    @blueprint.after_request
    def prevent_outcome_caching(response: Response) -> Response:
        if request.endpoint == "product.freeze_outcomes":
            response.headers["Cache-Control"] = "no-store"
        return response

    blueprint.add_url_rule("/api/freezes/history/watches/<viewer>", "history_watch",
                           partial(_history_watch, services), methods=["PUT", "DELETE"])
    blueprint.add_url_rule("/", "root", partial(_root, services))
    for surface in ("hotspots", "current"):
        blueprint.add_url_rule(f"/api/research/{surface}", f"research_{surface}", partial(_research, services, surface))
    blueprint.add_url_rule("/api/freezes/current", "freeze_current_batch", partial(_current_batch, services))
    blueprint.add_url_rule(
        "/api/freezes/<strategy_name>/current",
        "freeze_current",
        partial(_current, services),
    )
    blueprint.add_url_rule(
        "/api/freezes/<strategy_name>/history",
        "freeze_history",
        partial(_history, services),
    )
    blueprint.add_url_rule(
        "/api/freezes/<strategy_name>/outcomes",
        "freeze_outcomes",
        partial(_outcomes, services),
    )
    blueprint.add_url_rule(
        "/api/freezes/<strategy_name>/dates",
        "freeze_dates",
        partial(_dates, services),
    )
    blueprint.add_url_rule("/api/status", "status", partial(_status, services))
    blueprint.add_url_rule("/api/company/<code>/documents", "company_documents", partial(_company_documents, services))
    blueprint.add_url_rule("/api/events", "events", partial(_events, services))
    return blueprint


def _root(services: WebServices | None) -> str:
    retention_seconds = services.config.snapshot_retention_seconds if services is not None else 0.0
    profiles = (
        tuple(services.profiles)
        if isinstance(services, ProfiledWebServices)
        else (services.profile_id,)
        if isinstance(services, UnifiedWebServices)
        else ()
    )
    default_profile = (
        services.default_profile
        if isinstance(services, ProfiledWebServices)
        else services.profile_id
        if isinstance(services, UnifiedWebServices)
        else ""
    )
    long_profile = services.long_profile if isinstance(services, ProfiledWebServices) else default_profile
    return render_template(
        "index.html",
        web_snapshot_retention_ms=round(retention_seconds * 1000),
        scoring_profiles=profiles,
        default_scoring_profile=default_profile,
        long_scoring_profile=long_profile,
        hotspot_source_domains=HOTSPOT_SOURCE_DOMAINS,
    )


def _research(services: WebServices | None, surface: str) -> RouteResponse:
    if request.args:
        return _error("invalid_research_query", "market research is shared across profiles and strategies", 400)
    lane = services.select(None)[1] if isinstance(services, ProfiledWebServices) else services
    if lane is None:
        return _not_ready()
    try:
        if surface == "hotspots":
            payload = SerializeHotspots(lane.read_hotspots() if lane.read_hotspots else None)
        elif lane.read_research is None:
            return _error("research_unavailable", "current market research is unavailable", 503)
        else:
            payload = SerializeResearchCurrent(lane.read_research())
    except (RuntimeError, ValueError, TypeError):
        return _error("research_unavailable", "market research is temporarily unavailable", 503)
    response = jsonify(payload)
    response.headers["Cache-Control"] = "private, no-cache"
    response.add_etag()
    response.make_conditional(request)
    return response


def _history_watch(services: WebServices | None, viewer: str) -> RouteResponse:
    owner = services.history_quotes if isinstance(services, ProfiledWebServices) else None
    if owner is None:
        return _not_ready()
    if not viewer.isascii() or not viewer.replace("-", "").isalnum() or len(viewer) > 64:
        return _error("invalid_viewer", "invalid history viewer", 400)
    if request.method == "DELETE":
        owner.release(viewer)
        return jsonify({"released": True})
    body = request.get_json(silent=True)
    if (not isinstance(body, dict) or set(body) != {"months"} or not isinstance(body["months"], list)
            or not 1 <= len(body["months"]) <= 2):
        return _error("invalid_months", "months required", 400)
    months = []
    for item in body["months"]:
        if (not isinstance(item, dict) or set(item) != {"year", "month"}
                or type(item["year"]) is not int or type(item["month"]) is not int):
            return _error("invalid_months", "integer year and month required", 400)
        try:
            months.append(HistoryQuoteMonth(item["year"], item["month"]))
        except ValueError:
            return _error("invalid_months", "invalid calendar month", 400)
    try:
        owner.watch(viewer, tuple(months))
    except ValueError:
        return _error("invalid_months", "one or two months required", 400)
    except OverflowError:
        return _error("history_watch_limit", "history viewer capacity reached", 429)
    error, viewers, quotes = owner.diagnostic()
    return jsonify({"accepted": True, "error": error, "viewers": viewers, "quotes": quotes}), 202


def _profile_queries(services: WebServices) -> tuple[tuple[str, UnifiedFreezeQueries], ...]:
    if isinstance(services, ProfiledWebServices):
        return tuple((profile, lane.queries) for profile, lane in services.profiles.items())
    return ((services.profile_id, services.queries),)


def _current_batch(services: WebServices | None) -> RouteResponse:
    if services is None:
        return _not_ready()
    batch = UnifiedFreezeQueries.current_batch(_profile_queries(services))
    response = jsonify({

        "profiles": {
            profile: {
                view.strategy.value: {
                    **SerializeFreezeView(
                        view,
                        configured_target=_configured_target(services, profile, view.strategy),
                    ),
                    "scoring_profile": profile,
                }
                for view in pair
            }
            for profile, pair in batch
        },
    })
    response.headers["Cache-Control"] = "no-store"
    return response


def _current(services: WebServices | None, strategy_name: str) -> RouteResponse:
    strategy = _strategy(strategy_name)
    if strategy is None:
        return _error("invalid_strategy", "strategy must be tomorrow, d25 or long", 400)
    selected = _select_services(services, strategy=strategy)
    if selected is None:
        return _not_ready()
    profile_id, lane = selected
    view = _current_view(services, lane, strategy)
    return _view_response(view, profile_id=profile_id, configured_target=_configured_target(services, profile_id, strategy))


def _history(services: WebServices | None, strategy_name: str) -> RouteResponse:
    strategy = _strategy(strategy_name)
    if strategy is None:
        return _error("invalid_strategy", "strategy must be tomorrow, d25 or long", 400)
    raw_date = request.args.get("date", "")
    trade_date = _strict_date(raw_date)
    if trade_date is None:
        return _error("invalid_date", "date must use YYYY-MM-DD", 400)
    summary = request.args.getlist("include_summary")
    if summary and summary not in (["0"], ["1"]):
        return _error("invalid_include_summary", "include_summary must be 0 or 1 and supplied only once", 400)
    selected = _select_services(services, strategy=strategy)
    if selected is None:
        return _not_ready()
    profile_id, lane = selected
    view = lane.queries.history(strategy, trade_date, include_summary=summary != ["0"])
    return _view_response(view, profile_id=profile_id)


def _outcomes(services: WebServices | None, strategy_name: str) -> RouteResponse:
    strategy = _strategy(strategy_name)
    if strategy is None or strategy is Strategy.LONG:
        return _error("invalid_strategy", "outcomes require tomorrow or d25", 400)
    if set(request.args) - {"profile"}:
        return _error("invalid_outcome_query", "only profile is supported for recent outcomes", 400)
    selected = _select_services(services, strategy=strategy)
    if selected is None or services is None:
        return _not_ready()
    profile_id, lane = selected
    try:
        analysis = lane.queries.outcome_analysis(strategy, _profile_queries(services))
    except HistoryPendingError:
        return _error("outcome_summary_pending", "Recent outcomes are not ready.", 503)
    except (OSError, RuntimeError, ValueError):
        return _error("outcome_summary_unavailable", "Recent outcomes are unavailable.", 503)
    response = jsonify({
        "strategy": strategy.value,
        "scoring_profile": profile_id,
        "previous_trade_date": analysis.previous_trade_date.isoformat() if analysis.previous_trade_date else None,
        "previous_selected": SerializeOutcomeSummary(analysis.previous_selected) if analysis.previous_selected else None,
        "comparison_status": analysis.comparison_status,
        "return_leaders": [
            {
                "prediction_target": leader.prediction_target,
                "scope": leader.scope,
                "profiles": leader.profiles,
                "mean_return_pct": leader.mean_return_pct,
                "freeze_dates": [day.isoformat() for day in leader.freeze_dates],
            }
            for leader in analysis.leaders
        ],
        "outcome_summaries": [
            SerializeOutcomeSummary(item) for item in analysis.summaries if item.prediction_target is not None
        ],
    })
    return response


def _dates(services: WebServices | None, strategy_name: str) -> RouteResponse:
    strategy = _strategy(strategy_name)
    if strategy is None:
        return _error("invalid_strategy", "strategy must be tomorrow, d25 or long", 400)
    selected_month = None
    if "year" in request.args or "month" in request.args:
        years, months = request.args.getlist("year"), request.args.getlist("month")
        if len(years) != 1 or len(months) != 1:
            return _error("invalid_month", "year and month must be supplied together once", 400)
        selected_month = _strict_month(years[0], months[0])
        if selected_month is None:
            return _error("invalid_month", "year and month must use YYYY and 1–12", 400)
    selected = _select_services(services, strategy=strategy)
    if selected is None:
        return _not_ready()
    profile_id, lane = selected
    try:
        dates = lane.queries.dates(
            strategy,
            year=selected_month[0] if selected_month is not None else None,
            month=selected_month[1] if selected_month is not None else None,
        )
    except HistoryPendingError:
        return _error("history_dates_pending", "Historical freeze dates are not ready.", 503)
    if dates is None:
        return _error("history_dates_unavailable", "Historical freeze dates are unavailable.", 503)
    response = jsonify(
        {

            "strategy": strategy.value,
            "scoring_profile": profile_id,
            "dates": [value.isoformat() for value in dates],
        }
    )
    response.headers["Cache-Control"] = "no-store"
    return response


def _company_documents(services: WebServices | None, code: str) -> RouteResponse:
    selected = _select_services(services)
    if selected is None:
        return _not_ready()
    try:
        documents = selected[1].queries.company_documents(code, tuple(request.args.getlist("evidence_id")))
    except ValueError:
        return _error("invalid_company_evidence_query", "code and 1–32 evidence IDs are required", 400)
    except (OSError, RuntimeError):
        return _error("company_evidence_unavailable", "company evidence is temporarily unavailable", 503)
    return jsonify(
        {

            "code": code,
            "documents": [
                {
                    "evidence_id": item.evidence_id,
                    "title": item.title,
                    "url": item.url,
                    "published_at": item.disclosed_at.isoformat(),
                    "body_checked": item.text_status == "extracted",
                }
                for item in documents
            ],
        }
    )


def _status(services: WebServices | None) -> RouteResponse:
    selected = _select_services(services)
    if selected is None:
        return _not_ready()
    profile_id, lane = selected
    try:
        runtime = lane.status_provider()
    except (OSError, RuntimeError, TypeError, ValueError):
        runtime = {"status": "degraded", "degraded_reasons": ("runtime_status_unavailable",)}
    stream = lane.events.status()
    # A publication between two separate reads could expose a pair that never existed.
    ((_, scored_views),) = UnifiedFreezeQueries.current_batch(((profile_id, lane.queries),))
    views = {view.strategy: view for view in scored_views}
    views[Strategy.LONG] = _current_view(services, lane, Strategy.LONG)
    profiles = tuple(services.profiles) if isinstance(services, ProfiledWebServices) else (profile_id,)
    payload = SerializeRuntimeStatus(runtime, profile_id, profiles, views, stream)
    primary = services.select(None)[1] if isinstance(services, ProfiledWebServices) else lane
    if primary.research_status is not None:
        try:
            payload["research"] = SerializeResearchStatus(primary.research_status())
        except (RuntimeError, TypeError, ValueError):
            payload["research"] = {"status": "unavailable"}
    lanes = services.profiles.values() if isinstance(services, ProfiledWebServices) else (lane,)
    payload["model_overview"] = [
        ProjectModelOverview(row) for profile_lane in lanes if profile_lane.model_overview is not None
        for row in profile_lane.model_overview()
    ]
    return jsonify(payload)


def _events(services: WebServices | None) -> RouteResponse:
    selected = _select_services(services)
    if selected is None:
        return _not_ready()
    _, lane = selected
    raw_cursor = request.headers.get("Last-Event-ID")
    if raw_cursor is None:
        raw_cursor = request.args.get("cursor")
    cursor = _cursor(raw_cursor)
    if raw_cursor is not None and cursor is None:
        return _error("invalid_cursor", "event cursor must be a non-negative integer", 400)
    if request.method == "HEAD":
        response = Response(mimetype="text/event-stream")
        response.headers["Cache-Control"] = "no-cache, no-transform"
        return response
    try:
        subscription = lane.events.open_subscription(cursor)
    except UnifiedSubscriberLimitError:
        return _error("stream_capacity", "event stream connection limit reached", 503)

    def event_queries(profile: str | None) -> UnifiedFreezeQueries:
        if profile is not None and isinstance(services, ProfiledWebServices):
            return services.profiles[profile].queries
        return lane.queries

    return FreezeEventResponse(
        lane.events,
        subscription,
        event_queries=event_queries,
        heartbeat_seconds=lane.config.heartbeat_seconds,
    )


def _view_response(
    view: FreezeView, *, profile_id: str | None = None, configured_target: PredictionTarget | None = None,
) -> Response:
    etag = view.etag
    if etag is not None and configured_target is not None:
        etag = f"{profile_id}:{configured_target.identity}:{etag}"
    if etag is not None and request.if_none_match.contains(etag):
        response = Response(status=304)
        response.set_etag(etag)
        return response
    payload = SerializeFreezeView(view, configured_target=configured_target)
    if profile_id is not None:
        payload["scoring_profile"] = profile_id
    response = jsonify(payload)
    if etag is not None:
        response.set_etag(etag)
    response.headers["Cache-Control"] = "no-cache"
    return response


def _select_services(
    services: WebServices | None,
    *,
    strategy: Strategy | None = None,
) -> tuple[str, UnifiedWebServices] | None:
    if services is None:
        return None
    if isinstance(services, ProfiledWebServices):
        if strategy is Strategy.LONG:
            return services.select_long()
        return services.select(request.args.get("profile"))
    return services.profile_id, services


def _current_view(
    services: WebServices | None,
    selected: UnifiedWebServices,
    strategy: Strategy,
) -> FreezeView:
    if strategy is Strategy.LONG and isinstance(services, ProfiledWebServices):
        return services.select_long()[1].queries.current(strategy)
    return selected.queries.current(strategy)


def _configured_target(services: WebServices | None, profile: str, strategy: Strategy) -> PredictionTarget | None:
    return services.configured_target(profile, strategy) if isinstance(services, ProfiledWebServices) else None


def _invalid_profile_response(services: WebServices | None) -> RouteResponse | None:
    if request.endpoint == "product.root" or "profile" not in request.args:
        return None
    requested = request.args.getlist("profile")
    if len(requested) != 1:
        return _error("invalid_profile", "profile must be supplied only once", 400)
    if services is None:
        return None
    profiles = tuple(services.profiles) if isinstance(services, ProfiledWebServices) else (services.profile_id,)
    if requested[0] in profiles:
        return None
    return _error("invalid_profile", f"profile must be one of {', '.join(profiles)}", 400)


def _strategy(raw: str) -> Strategy | None:
    try:
        return Strategy(raw)
    except ValueError:
        return None


def _strict_date(raw: str) -> date | None:
    if len(raw) != 10:
        return None
    try:
        parsed = date.fromisoformat(raw)
    except ValueError:
        return None
    return parsed if parsed.isoformat() == raw else None


def _strict_month(raw_year: str, raw_month: str) -> tuple[int, int] | None:
    if len(raw_year) != 4 or not raw_year.isascii() or not raw_year.isdigit():
        return None
    if not raw_month.isascii() or not raw_month.isdigit() or len(raw_month) not in (1, 2):
        return None
    year = int(raw_year)
    month = int(raw_month)
    if year < 1 or not 1 <= month <= 12:
        return None
    return year, month


def _cursor(raw: str | None) -> int | None:
    if raw is None or len(raw) > 19 or not raw.isascii() or not raw.isdigit():
        return None
    value = int(raw)
    return value if value <= 9_223_372_036_854_775_807 else None


def _not_ready() -> tuple[Response, int]:
    return _error("freeze_not_ready", "Read services are not ready", 503)


def _error(code: str, message: str, status_code: int) -> tuple[Response, int]:
    return jsonify(SerializeError(code, message)), status_code


__all__ = ["RegisterRoutes"]
