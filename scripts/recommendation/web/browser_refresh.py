#!/usr/bin/env python3
"""Measure local snapshot, freeze event and Firefox paint latency with deterministic publications."""

from __future__ import annotations

from scripts.core.paths import PROJECT_ROOT as TOOL_ROOT

import argparse
import json
import math
import os
import shutil
import socket
import statistics
import subprocess
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from dataclasses import replace
from datetime import date, datetime, timedelta
from typing import Any, Literal, Protocol

from werkzeug.serving import WSGIRequestHandler, make_server

from scripts.core.reporting import EmitReport, SummarizeLatencyMs
from scripts.recommendation.web.browser_session import ChromeSession
from trader.recommendation.domain.publication.historical_freeze import HistoricalFreezeRecord

PROJECT_ROOT = TOOL_ROOT

from trader.http_api.route_services import UnifiedWebServices, WebApiConfig  # noqa: E402
from trader.infra.http_contracts import HttpRequest, HttpStatusError  # noqa: E402
from trader.infra.settings import LoadRuntimeSettings  # noqa: E402
from trader.infra.shutdown import ShutdownDeadline, ShutdownStep  # noqa: E402
from trader.infra.workers import BoundedExecutor  # noqa: E402
from trader.recommendation.application.pipeline.freeze_publish.draft_index import (  # noqa: E402
    UnifiedFreezeDraftIndex,
)
from trader.recommendation.application.pipeline.freeze_publish.event_stream import (  # noqa: E402
    UnifiedFreezeEventStream,
)
from trader.recommendation.application.pipeline.freeze_publish.freeze_observers import (  # noqa: E402
    AsyncFreezeObserver,
)
from trader.recommendation.application.pipeline.freeze_publish.read_only_queries import (  # noqa: E402
    UnifiedFreezeQueries,
)
from trader.recommendation.application.pipeline.freeze_publish.snapshot_publisher import (  # noqa: E402
    UnifiedFreezeIndex,
)
from trader.recommendation.application.ports.read_only_queries import InputQualityStatus  # noqa: E402
from trader.recommendation.application.ports.runtime import (  # noqa: E402
    CycleRequest,
    FreezeUnavailableError,
    HeadInputFailure,
    PipelineTaskRequest,
    RefreshOutcome,
    ResearchIntent,
    ResearchRuntimeStatus,
    SharedDeepSeekRuntimeContract,
)
from trader.recommendation.application.runtime.cadence import CadencePlanner, CadencePolicy  # noqa: E402
from trader.recommendation.application.runtime.runtime_dependencies import RuntimeDependencies  # noqa: E402
from trader.recommendation.application.runtime.schedule import PhaseAt, ShanghaiNow  # noqa: E402
from trader.recommendation.application.runtime.scheduler_runtime import SchedulerRuntime  # noqa: E402
from trader.recommendation.application.runtime.supervisor import (  # noqa: E402
    RuntimeSupervisor,
    RuntimeSupervisorConfig,
    SchedulerIntervalSeconds,
)
from trader.recommendation.domain.market.models import Board  # noqa: E402
from trader.recommendation.domain.publication.freeze_identity import (  # noqa: E402
    FreezeIdentity,
    FreezeItem,
    FreezeOverlay,
    FreezeQuote,
    ScoredFreeze,
)
from trader.recommendation.domain.publication.models import RecommendationAction, Strategy  # noqa: E402
from trader.recommendation.domain.publication.preview import PreviewContext  # noqa: E402
from trader.training.application.research_audit import CommittedResearchAudit  # noqa: E402
from trader.web import CreateApp  # noqa: E402


class _QuietRequestHandler(WSGIRequestHandler):
    def log(self, request_type: str, message: str, *args: object) -> None:
        del request_type, message, args


class _AdvancingClock:
    def __init__(self, start: datetime) -> None:
        self._start = start
        self._started: float | None = None

    def start(self) -> None:
        self._started = time.monotonic()

    def now(self) -> datetime:
        if self._started is None:
            return self._start
        return self._start + timedelta(seconds=time.monotonic() - self._started)


class _TradingCalendar:
    def is_trading_day(self, day: date) -> bool:
        del day
        return True

    def session_distance(self, start: str, end: str) -> int:
        return (date.fromisoformat(end) - date.fromisoformat(start)).days


class _History:
    def load_history(self, strategy: Strategy, trade_date: date) -> HistoricalFreezeRecord | None:
        del strategy, trade_date
        return None

    def list_dates(self, strategy: Strategy, *, limit: int = 31, year: int | None = None, month: int | None = None) -> tuple[date, ...]:
        del strategy, limit, year, month
        return ()


class _RecordingMarketRefresh:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._calls: list[dict[str, object]] = []

    def prepare_preview(self, context: PreviewContext) -> None:
        del context

    def refresh(self, request: CycleRequest) -> None:
        strategy = request.strategy
        observed_at = request.observed_at
        with self._lock:
            self._calls.append(
                {
                    "wall": time.monotonic(),
                    "strategy": strategy.value,
                    "observed_at": observed_at.isoformat(),
                }
            )

    def refresh_task(self, request: PipelineTaskRequest) -> RefreshOutcome:
        return RefreshOutcome(
            request.task,
            True,
            f"measurement:{request.task.value}:{request.observed_at:%H%M%S%f}",
            request.selected_codes,
            request.observed_at,
            False,
        )

    def refresh_pair(self, requests: tuple[CycleRequest, CycleRequest]) -> None:
        for request in requests:
            self.refresh(request)

    def refresh_round_heads(self, requests: tuple[CycleRequest, ...]) -> tuple[HeadInputFailure, ...]:
        for request in requests:
            self.refresh(request)
        return ()

    def release_scoring_input(self, request: CycleRequest) -> None:
        del request

    def snapshot(self) -> list[dict[str, object]]:
        with self._lock:
            return [dict(call) for call in self._calls]


class _OverlayOnlyFreezes:
    def input_quality_status(self) -> tuple[InputQualityStatus, ...]:
        return ()

    def has_local_draft(self, strategy: Strategy, trade_date: date) -> bool:
        del strategy, trade_date
        return False

    def build_local(self, request: CycleRequest) -> FreezeIdentity | None:
        del request
        raise FreezeUnavailableError("measurement_score_disabled")

    def initial_overlay(self, freeze: ScoredFreeze) -> FreezeOverlay:
        quotes = tuple(item.quote for item in freeze.items if item.quote is not None)
        return FreezeOverlay(freeze.strategy, freeze.trade_date, freeze.version, freeze.observed_at, quotes, sequence=1)

    def refreshed_overlay(
        self,
        freeze: ScoredFreeze,
        request: CycleRequest,
        previous: FreezeOverlay | None,
    ) -> FreezeOverlay | None:
        observed_at = request.observed_at
        input_version = request.input_version
        if previous is None or previous.observed_at >= observed_at:
            return None
        quotes = tuple(
            replace(
                quote,
                price=round((quote.price or 0.0) + 0.01, 2),
                source_time=observed_at,
                data_version=input_version,
            )
            for quote in previous.quotes
        )
        return FreezeOverlay(
            freeze.strategy,
            freeze.trade_date,
            freeze.version,
            observed_at,
            quotes,
            sequence=previous.sequence + 1,
        )

    def research_audit_factory(self, version: str) -> Callable[[], CommittedResearchAudit | None]:
        del version
        return lambda: None

    def research_intent(self, freeze: ScoredFreeze) -> ResearchIntent:
        raise AssertionError(f"measurement does not build research intents: {freeze.version}")


class _Reviews:
    runtime_contract = SharedDeepSeekRuntimeContract(
        daily_physical_limit=168,
        shared_cache=True,
        shared_single_flight=True,
    )

    def build_hybrid(self, local: ScoredFreeze, request: CycleRequest) -> ScoredFreeze:
        del local, request
        raise AssertionError("measurement disables scoring and DeepSeek review")


class _NoopResearchRuntime:
    def start(self) -> bool:
        return True

    def stop(self, *, wait: bool, deadline: ShutdownDeadline | None = None) -> ShutdownStep:
        del wait, deadline
        return ShutdownStep("research", completed=True, timed_out=False)

    def observe(self, intent: object, request: object) -> bool:
        del intent, request
        return False

    def wait_until_idle(self, timeout_seconds: float) -> bool:
        del timeout_seconds
        return True

    def status(self) -> ResearchRuntimeStatus:
        return ResearchRuntimeStatus(state="idle")


class _Sealing:
    def retry_pending_restores(self, trade_date: date) -> tuple[Strategy, ...]:
        return ()

    def freeze(self, strategy: Strategy, at: datetime, current: object) -> bool:
        raise AssertionError(f"unexpected freeze during interval measurement: {strategy.value}:{at}:{current}")

    def freeze_close_fallback(
        self,
        strategy: Strategy,
        at: datetime,
        current: object,
        *,
        recovery_path: str,
        official_close_version: str,
    ) -> bool:
        raise AssertionError(
            f"unexpected close fallback: {strategy.value}:{at}:{current}:{recovery_path}:{official_close_version}"
        )


class _Settlement:
    def settle(self, at: datetime) -> None:
        raise AssertionError(f"unexpected settlement during interval measurement: {at}")


def _research_factory() -> _NoopResearchRuntime:
    return _NoopResearchRuntime()


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live-url", help="read-only Chrome or Firefox check of an already-running service, without fixtures")
    parser.add_argument("--duration-seconds", type=float, default=65.0, help="measurement duration (default: 65)")
    parser.add_argument("--minimum-updates", type=int, default=3, help="minimum DOM price changes required to pass")
    parser.add_argument(
        "--strategy",
        choices=("tomorrow", "d25"),
        default="tomorrow",
        help="dashboard strategy to observe",
    )
    parser.add_argument(
        "--simulated-start",
        default="2026-08-24T13:05:00+08:00",
        help="timezone-aware Shanghai trading time used by the production scheduler",
    )
    parser.add_argument(
        "--runtime-config",
        default=str(PROJECT_ROOT / "config" / "runtime.json"),
        help="runtime config supplying the Web snapshot retention window",
    )
    return parser


def _validate(args: argparse.Namespace) -> datetime:
    if not math.isfinite(args.duration_seconds) or args.duration_seconds <= 0.0:
        raise ValueError("--duration-seconds must be positive")
    if args.minimum_updates < 1:
        raise ValueError("--minimum-updates must be positive")
    try:
        parsed = datetime.fromisoformat(args.simulated_start)
    except ValueError as exc:
        raise ValueError("--simulated-start must be an ISO datetime") from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError("--simulated-start must include a timezone offset")
    normalized: datetime = ShanghaiNow(parsed)
    return normalized


def _seed(index: UnifiedFreezeIndex, strategy: Strategy, at: datetime, code: str) -> None:
    quote = FreezeQuote(
        code,
        10.0,
        1.0,
        100_000_000.0,
        1.5,
        20_000_000_000.0,
        "fixture",
        at,
        f"seed:{code}",
    )
    item = FreezeItem(
        code,
        RecommendationAction.EXECUTABLE,
        True,
        1,
        80.0,
        80.0,
        80.0,
        (("local_score", 80.0),),
        (),
        "measurement",
        Board.MAIN,
        1,
        name=f"测量{code}",
        industry="测量行业",
        quote=quote,
    )
    freeze = ScoredFreeze(
        strategy,
        at.date(),
        1,
        at,
        "local",
        None,
        (("market", "seed"),),
        "config:measurement",
        "strategy:measurement",
        (item,),
        (),
    )
    overlay = FreezeOverlay(strategy, at.date(), freeze.version, at, (quote,), sequence=1)
    result = index.publish_scored(freeze, overlay, expected_version=None)
    if not result.accepted:
        raise RuntimeError(f"cannot seed {strategy.value}: {result.reason}")


def _publish_freeze_replacement(
    index: UnifiedFreezeIndex,
    events: UnifiedFreezeEventStream,
    strategy: Strategy,
    observed_at: datetime,
) -> tuple[str, float, str]:
    current = index.snapshot(strategy).current
    if not isinstance(current, ScoredFreeze):
        raise RuntimeError("measurement freeze parent is unavailable")
    items = tuple(
        replace(
            item,
            quote=(
                replace(
                    item.quote,
                    price=round((item.quote.price or 0.0) + 0.01, 2),
                    source_time=observed_at,
                    data_version=f"freeze-patch:{observed_at.isoformat()}",
                )
                if item.quote is not None
                else None
            ),
        )
        for item in current.items
    )
    replacement = replace(
        current,
        sequence=current.sequence + 2,
        observed_at=observed_at,
        input_versions=(("market", f"freeze-patch:{observed_at.isoformat()}"),),
        items=items,
    )
    overlay = FreezeOverlay(
        strategy,
        replacement.trade_date,
        replacement.version,
        observed_at,
        tuple(item.quote for item in replacement.items if item.quote is not None),
        sequence=1,
    )
    published = index.publish_scored(replacement, overlay, expected_version=current.version)
    if not published.accepted or published.event is None:
        raise RuntimeError(f"cannot publish measurement freeze patch: {published.reason}")
    started = time.monotonic()
    events.publish_committed(published.event)
    elapsed_ms = (time.monotonic() - started) * 1000
    quote = replacement.items[0].quote
    if quote is None or quote.price is None:
        raise RuntimeError("measurement price is missing")
    return replacement.version, elapsed_ms, f"{quote.price:.2f}"


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _request_json(
    url: str,
    *,
    method: Literal["GET", "POST", "DELETE"] = "GET",
    payload: dict[str, object] | None = None,
    timeout: float = 45.0,
) -> dict[str, Any]:
    from trader.bootstrap import OpenExternalHttp

    body = json.dumps(payload).encode("utf-8") if payload is not None else None
    request = HttpRequest(
        method, url, timeout, (("Content-Type", "application/json"),), body, max_response_bytes=32 * 1024 * 1024
    )
    try:
        with OpenExternalHttp() as transport:
            response = transport.execute(request)
        response.raise_for_status()
        raw = response.content
    except HttpStatusError as exc:
        raise RuntimeError(f"WebDriver HTTP {exc.status_code}") from exc
    decoded = json.loads(raw.decode("utf-8")) if raw else {}
    if not isinstance(decoded, dict):
        raise RuntimeError("WebDriver response must be an object")
    value = decoded.get("value")
    if isinstance(value, dict) and value.get("error"):
        raise RuntimeError(f"WebDriver command failed: {str(value.get('error'))[:120]}")
    return decoded


def _wait_driver(port: int, process: subprocess.Popen[bytes]) -> None:
    deadline = time.monotonic() + 10.0
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise RuntimeError("geckodriver exited before becoming ready")
        try:
            response = _request_json(f"http://127.0.0.1:{port}/status", timeout=0.5)
        except (OSError, RuntimeError):
            time.sleep(0.05)
            continue
        if isinstance(response.get("value"), dict) and response["value"].get("ready"):
            return
        time.sleep(0.05)
    raise RuntimeError("geckodriver did not become ready")


def _execute(base: str, script: str) -> Any:
    response = _request_json(
        f"{base}/execute/sync",
        method="POST",
        payload={"script": script, "args": []},
    )
    return response.get("value")


def _wait(predicate: Any, *, timeout_seconds: float = 10.0) -> None:
    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.05)
    raise RuntimeError("browser condition timed out")


def _intervals(values: list[float], *, divisor: float = 1.0) -> list[float]:
    return [round((current - previous) / divisor, 3) for previous, current in zip(values, values[1:], strict=False)]


def _interval_summary(values: list[float]) -> dict[str, float | int | None]:
    if not values:
        return {"sample_count": 0, "p50_seconds": None, "p95_seconds": None, "maximum_seconds": None}
    ordered = sorted(values)
    p95_index = max(0, math.ceil(len(ordered) * 0.95) - 1)
    return {
        "sample_count": len(ordered),
        "p50_seconds": round(statistics.median(ordered), 3),
        "p95_seconds": round(ordered[p95_index], 3),
        "maximum_seconds": round(ordered[-1], 3),
    }


def _numeric_field(record: dict[str, object], field: str) -> float:
    value = record.get(field)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise RuntimeError(f"measurement record field {field} must be numeric")
    return float(value)


def _budget_result(samples: list[float], limit: float) -> dict[str, object]:
    summary = SummarizeLatencyMs(samples, precision=None)
    p95 = summary["p95_ms"]
    return {"summary": summary, "budget_ms": limit, "passed": p95 is not None and p95 <= limit}


def _run(
    args: argparse.Namespace,
    simulated_start: datetime,
    *,
    snapshot_retention_seconds: float,
    patch_to_paint_budget_ms: float,
) -> dict[str, object]:
    geckodriver = shutil.which("geckodriver")
    if geckodriver is None or shutil.which("firefox") is None:
        raise RuntimeError("Firefox and geckodriver are required")
    target_strategy = Strategy(args.strategy)
    target_codes = {Strategy.TOMORROW: "600002", Strategy.D25: "600003"}
    clock = _AdvancingClock(simulated_start)
    index = UnifiedFreezeIndex()
    for strategy, code in target_codes.items():
        _seed(index, strategy, simulated_start - timedelta(seconds=1), code)
    market_refresh = _RecordingMarketRefresh()
    events = UnifiedFreezeEventStream(history_size=64, client_queue_size=16, subscriber_limit=4)
    published_prices: list[str] = []
    publication_ms: list[float] = []
    api_ms: list[float] = []

    runtime_settings = LoadRuntimeSettings(args.runtime_config)
    cadence = CadencePlanner(
        CadencePolicy.from_seconds(runtime_settings.pipeline.cadence_seconds),
        started_at=simulated_start,
    )

    runtime = SchedulerRuntime(
        RuntimeDependencies(
            control_pool=BoundedExecutor(
                worker_count=2,
                urgent_worker_count=1,
                queue_capacity=4,
                thread_name_prefix="measurement-control",
            ),
            clock=clock,
            calendar=_TradingCalendar(),
            cadence=cadence,
            market_refresh=market_refresh,
            freezes=_OverlayOnlyFreezes(),
            reviews=_Reviews(),
            index=index,
            observer=AsyncFreezeObserver((), capacity=16, thread_name="measurement-observer"),
            sealing=_Sealing(),
            settlement=_Settlement(),
            research_factory=_research_factory,
            publish_freeze=lambda _event: None,
        ),
        config_version="measurement",
        shutdown_timeout_seconds=5.0,
    )
    supervisor = RuntimeSupervisor(
        runtime,
        RuntimeSupervisorConfig(
            now=clock.now,
            initializers=(),
            interval_seconds=SchedulerIntervalSeconds,
            shutdown_timeout_seconds=5.0,
        ),
    )
    queries = UnifiedFreezeQueries(index, UnifiedFreezeDraftIndex(), _History(), clock)

    def status_provider() -> dict[str, object]:
        return {
            "status": "running",
            "runtime_started": True,
            "runtime_version": "measurement",
            "phase": PhaseAt(clock.now(), is_trading_day=True).value,
            "health": {"level": "normal", "issue_count": 0},
            "deepseek_budget": {"used": 0, "remaining": 168, "planned_limit": 168},
            "market_data": {"latest_source": "fixture", "candidate_quote_latest_source": "fixture"},
        }

    app_port = _free_port()
    driver_port = _free_port()
    server = make_server(
        "127.0.0.1",
        app_port,
        CreateApp(
            services=UnifiedWebServices(
                queries,
                events,
                status_provider,
                WebApiConfig(
                    heartbeat_seconds=1.0,
                    snapshot_retention_seconds=snapshot_retention_seconds,
                ),
            )
        ),
        threaded=True,
        request_handler=_QuietRequestHandler,
    )
    server_thread = threading.Thread(target=server.serve_forever, name="measurement-web", daemon=True)
    server_started = False
    driver: subprocess.Popen[bytes] | None = None
    session_id: str | None = None
    supervisor_started = False
    cleanup_failures: list[str] = []
    browser_records: list[dict[str, object]] = []
    diagnostics: dict[str, object] = {}
    try:
        server_thread.start()
        server_started = True
        driver = subprocess.Popen(
            (geckodriver, "--host", "127.0.0.1", "--port", str(driver_port)),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        _wait_driver(driver_port, driver)
        created = _request_json(
            f"http://127.0.0.1:{driver_port}/session",
            method="POST",
            payload={
                "capabilities": {
                    "alwaysMatch": {
                        "browserName": "firefox",
                        "moz:firefoxOptions": {"args": ["-headless"]},
                    }
                }
            },
        )
        value = created.get("value")
        if not isinstance(value, dict) or not value.get("sessionId"):
            raise RuntimeError("WebDriver did not return a session id")
        session_id = str(value["sessionId"])
        base = f"http://127.0.0.1:{driver_port}/session/{session_id}"
        _request_json(f"{base}/url", method="POST", payload={"url": f"http://127.0.0.1:{app_port}/"})
        _wait(lambda: bool(_execute(base, "return Boolean(window.TraderDashboardDiagnostics);")))
        _execute(
            base,
            f'document.querySelector(".strategy-tab[data-strategy={target_strategy.value}]").click(); return true;',
        )
        code = target_codes[target_strategy]
        _wait(
            lambda: bool(
                _execute(base, f"""return document.querySelector('#table-body tr[data-code="{code}"] [data-field="price"]') !== null;""")
            )
        )
        _wait(lambda: events.status().subscriber_count > 0)
        _execute(
            base,
            f"""
            window.__intervalRecords = [];
            const selector = '#table-body tr[data-code="{code}"] [data-field="price"]';
            window.__intervalLast = document.querySelector(selector).textContent.trim();
            window.__intervalObserver = new MutationObserver(() => {{
              const cell = document.querySelector(selector);
              if (!cell) return;
              const price = cell.textContent.trim();
              if (price === window.__intervalLast) return;
              window.__intervalLast = price;
              window.__intervalRecords.push({{epochMs: Date.now(), perfMs: performance.now(), price}});
            }});
            window.__intervalObserver.observe(document.body, {{subtree: true, childList: true, characterData: true}});
            return window.__intervalLast;
            """,
        )
        clock.start()
        measurement_started = time.monotonic()
        if not supervisor.start():
            raise RuntimeError("runtime supervisor did not start")
        supervisor_started = True
        # The scheduler records refresh attempts separately. Only this isolated
        # fixture publishes prices. Never present their timing as production cadence.
        deadline = measurement_started + args.duration_seconds
        url = f"http://127.0.0.1:{app_port}/api/freezes/{target_strategy.value}/current"
        while time.monotonic() < deadline:
            iteration = time.monotonic()
            version, elapsed, price = _publish_freeze_replacement(index, events, target_strategy, clock.now())
            published_prices.append(price)
            publication_ms.append(elapsed)
            requested = time.monotonic()
            snapshot = _request_json(url, timeout=5.0)
            api_ms.append((time.monotonic() - requested) * 1000)
            if snapshot.get("freeze_version") != version or snapshot.get("strategy") != target_strategy.value:
                raise RuntimeError("snapshot does not match the published freeze")
            time.sleep(max(0.0, min(deadline, iteration + 1.0) - time.monotonic()))
        # The final mutation may precede its animation frame, particularly
        # when the requested interval ends in a fractional second.
        _wait(
            lambda: bool(_execute(
                base, f"return window.TraderDashboardDiagnostics.snapshot().patchToPaint.sample_count >= {len(published_prices)};",
            )),
            timeout_seconds=2.0,
        )
        raw_records = _execute(base, "return window.__intervalRecords;")
        raw_diagnostics = _execute(base, "return window.TraderDashboardDiagnostics.snapshot();")
        if isinstance(raw_records, list):
            browser_records = [record for record in raw_records if isinstance(record, dict)]
        if isinstance(raw_diagnostics, dict):
            diagnostics = raw_diagnostics
    finally:
        try:
            if supervisor_started:
                shutdown = supervisor.stop(ShutdownDeadline.start(5.0))
                if not shutdown.completed or shutdown.forced:
                    cleanup_failures.append("supervisor_shutdown")
        finally:
            try:
                if session_id is not None:
                    try:
                        _request_json(f"http://127.0.0.1:{driver_port}/session/{session_id}", method="DELETE", timeout=5.0)
                    except (OSError, RuntimeError):
                        cleanup_failures.append("webdriver_session")
            finally:
                try:
                    if driver is not None:
                        driver.terminate()
                        try:
                            driver.wait(timeout=5.0)
                        except subprocess.TimeoutExpired:
                            cleanup_failures.append("driver_timeout")
                            driver.kill()
                            driver.wait(timeout=5.0)
                finally:
                    if server_started:
                        server.shutdown()
                    server.server_close()
                    if server_started:
                        server_thread.join(timeout=5.0)
                        if server_thread.is_alive():
                            cleanup_failures.append("web_server_thread")

    refresh_calls = market_refresh.snapshot()
    limits = runtime_settings.performance_budgets.latency_p95_ms
    snapshot_api = _budget_result(api_ms, limits["snapshot_api"])
    sse_publish = _budget_result(publication_ms, limits["sse_publish"])
    target_refreshes = [
        _numeric_field(call, "wall") for call in refresh_calls if call["strategy"] == target_strategy.value
    ]
    browser_times = [_numeric_field(record, "perfMs") for record in browser_records]
    refresh_intervals = _intervals(target_refreshes)
    browser_intervals = _intervals(browser_times, divisor=1000.0)
    browser_summary = _interval_summary(browser_intervals)
    observed_maximum = browser_summary["maximum_seconds"]
    retention_margin = (
        round(snapshot_retention_seconds - observed_maximum, 3) if isinstance(observed_maximum, (int, float)) else None
    )
    browser_errors = diagnostics.get("browserErrors")
    raw_patch_latency = diagnostics.get("patchToPaint")
    patch_latency = raw_patch_latency if isinstance(raw_patch_latency, dict) else {}
    patch_p95 = patch_latency.get("p95_ms")
    patch_latency_passed = (
        isinstance(patch_p95, (int, float))
        and not isinstance(patch_p95, bool)
        and float(patch_p95) <= patch_to_paint_budget_ms
        and patch_latency.get("sample_count") == len(published_prices)
        and diagnostics.get("patchToPaintDroppedSamples") == 0
    )
    recommendation_patches = diagnostics.get("recommendationPatchesApplied")
    direct_freeze_patch_passed = (
        isinstance(recommendation_patches, int)
        and not isinstance(recommendation_patches, bool)
        and recommendation_patches == len(published_prices)
        and [record.get("price") for record in browser_records] == published_prices
        and diagnostics.get("resyncRequests") == 0
    )
    passed = (
        len(browser_records) >= args.minimum_updates
        and isinstance(browser_errors, list)
        and not browser_errors
        and retention_margin is not None
        and retention_margin > 0
        and patch_latency_passed
        and direct_freeze_patch_passed
        and snapshot_api["passed"] is True
        and sse_publish["passed"] is True
        and not cleanup_failures
    )
    return {
        "passed": passed,
        "fixture": True,
        "cleanup_failures": cleanup_failures,
        "strategy": target_strategy.value,
        "simulated_start": simulated_start.isoformat(),
        "duration_seconds": args.duration_seconds,
        "refresh": {
            "timestamps_seconds": [round(value - measurement_started, 3) for value in target_refreshes],
            "intervals_seconds": refresh_intervals,
            "summary": _interval_summary(refresh_intervals),
        },
        "fixture_publications": len(published_prices),
        "sse_publish": sse_publish,
        "snapshot_api": snapshot_api,
        "browser_dom": {
            "records": browser_records,
            "intervals_seconds": browser_intervals,
            "summary": browser_summary,
        },
        "browser_patch_to_paint": {
            "summary": patch_latency,
            "budget_ms": patch_to_paint_budget_ms,
            "passed": patch_latency_passed,
        },
        "browser_freeze_patch": {
            "applied_count": recommendation_patches,
            "passed": direct_freeze_patch_passed,
        },
        "web_snapshot_retention": {
            "configured_seconds": snapshot_retention_seconds,
            "observed_maximum_interval_seconds": observed_maximum,
            "remaining_margin_seconds": retention_margin,
            "covers_observed_interval": retention_margin is not None and retention_margin > 0,
        },
        "browser_diagnostics": diagnostics,
    }


class _LiveBrowser(Protocol):
    def set_viewport(self, width: int, height: int) -> None: ...
    def navigate(self, url: str) -> None: ...
    def execute(self, script: str) -> object: ...


class _FirefoxBrowser:
    def __init__(self, base_url: str) -> None:
        self._base_url = base_url

    def set_viewport(self, width: int, height: int) -> None:
        _request_json(
            f"{self._base_url}/window/rect", method="POST",
            payload={"width": width, "height": height}, timeout=5,
        )

    def navigate(self, url: str) -> None:
        _request_json(f"{self._base_url}/url", method="POST", payload={"url": url}, timeout=20)

    def execute(self, script: str) -> object:
        return _request_json(
            f"{self._base_url}/execute/sync", method="POST",
            payload={"script": script, "args": []}, timeout=20,
        ).get("value")


@contextmanager
def _live_browser_session() -> Iterator[tuple[str, _LiveBrowser]]:
    """Prefer the existing Chrome path; own a bounded Firefox session when Chrome is absent."""
    binary = shutil.which("google-chrome") or shutil.which("chromium")
    if binary is not None:
        from trader.bootstrap import OpenExternalHttp

        chrome = ChromeSession(binary, _free_port(), open_http=OpenExternalHttp)
        try:
            yield "chrome", chrome
        finally:
            chrome.close()
        return
    driver_binary = shutil.which("geckodriver")
    if driver_binary is None or shutil.which("firefox") is None:
        raise RuntimeError("Chrome/Chromium or Firefox with geckodriver is required for the live browser check")
    port = _free_port()
    # Keep the driver and browser in the public tool worker's process group. RunBoundedCommand owns
    # that group and reaps descendants even if session creation fails before we receive a session id.
    driver = subprocess.Popen(
        [driver_binary, "--host", "127.0.0.1", "--port", str(port)],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=False,
        # Desktop geckodriver does not apply moz:firefoxOptions.env; inherit the official switch instead.
        env={**os.environ, "MOZ_CRASHREPORTER_DISABLE": "1"},
    )
    session_url: str | None = None
    try:
        _wait_driver(port, driver)
        created = _request_json(
            f"http://127.0.0.1:{port}/session", method="POST",
            payload={"capabilities": {"alwaysMatch": {
                "browserName": "firefox", "moz:firefoxOptions": {"args": ["-headless"]},
            }}}, timeout=30,
        )
        value = created.get("value")
        session_id = value.get("sessionId") if isinstance(value, dict) else None
        if (
            not isinstance(session_id, str) or not 1 <= len(session_id) <= 128
            or not all(character.isascii() and (character.isalnum() or character in "-_") for character in session_id)
        ):
            raise RuntimeError("WebDriver did not return a valid session id")
        session_url = f"http://127.0.0.1:{port}/session/{session_id}"
        _request_json(
            f"{session_url}/timeouts", method="POST",
            payload={"script": 15000, "pageLoad": 15000, "implicit": 0}, timeout=5,
        )
        yield "firefox", _FirefoxBrowser(session_url)
    finally:
        try:
            if session_url is not None:
                # A closed/crashed browser may reject DELETE; the owned driver is still stopped and waited below.
                with suppress(OSError, RuntimeError, TypeError, ValueError):
                    _request_json(session_url, method="DELETE", timeout=3)
        finally:
            if driver.poll() is None:
                driver.terminate()
            try:
                driver.wait(timeout=5)
            except subprocess.TimeoutExpired:
                driver.kill()
                driver.wait(timeout=5)


def _live_browser(url: str) -> dict[str, object]:
    with _live_browser_session() as (browser_name, browser):
        browser.set_viewport(1440, 1100)
        browser.navigate(url)
        _wait(lambda: bool(browser.execute("return !!window.TraderDashboardDiagnostics;")), timeout_seconds=15)
        profiles = browser.execute("return Array.from(document.querySelectorAll('.profile-tab'), b => b.dataset.profile);")
        if not isinstance(profiles, list) or not profiles or any(p not in ("v1", "v2", "v3", "v5") for p in profiles):
            raise RuntimeError("live browser has no valid enabled profiles")
        results = []
        views = [(p, s) for p in profiles for s in ("tomorrow", "d25")]
        views.append((profiles[0], "long"))
        for profile, strategy in views:
            browser.execute(f"document.querySelector('.profile-tab[data-profile={profile}]').click(); return true;")
            browser.execute(f"document.querySelector('.strategy-tab[data-strategy={strategy}]').click(); return true;")
            result: object = None
            deadline = time.monotonic() + 15
            while time.monotonic() < deadline:
                result = browser.execute("""return (async () => {
                  const profile = document.querySelector('.profile-tab[aria-selected=true]')?.dataset.profile;
                  const strategy = document.querySelector('.strategy-tab[aria-selected=true]')?.dataset.strategy;
                  const response = await fetch(`/api/freezes/${strategy}/current?profile=${profile}`);
                  if (!response.ok) return {matched: false};
                  const current = await response.json();
                  const rows = Array.from(document.querySelectorAll('#table-body tr[data-code]'));
                  let codes = rows.map(r => r.dataset.code);
                  const expected = (current.items || []).map(item => item.code);
                  let visitedGroups = 0;
                  const pricesMatch = (row, quote) => {
                    const price = quote?.price;
                    const cell = row.querySelector('[data-field="price"]');
                    return typeof price === 'number' && Number.isFinite(price) && price > 0
                      && cell?.firstChild?.textContent.trim() === price.toLocaleString('zh-CN',
                        {minimumFractionDigits: 2, maximumFractionDigits: 2});
                  };
                  let quotesMatch = rows.every((row, index) => pricesMatch(row, current.items?.[index]?.quote));
                  let retained = 0;
                  if (strategy === 'long') {
                    quotesMatch = expected.length > 0 && current.coverage?.available_quote_count === expected.length;
                    const byCode = new Map((current.items || []).map(item => [item.code, item]));
                    const visited = new Set();
                    for (const scope of document.querySelectorAll('#long-scope-tabs button[data-scope]')) {
                      scope.click();
                      const groups = window.TraderLongGroups.normalized(
                        current, scope.dataset.scope);
                      for (const group of groups) {
                        const button = Array.from(document.querySelectorAll('#long-industry-tabs button[data-group]'))
                          .find(item => item.dataset.group === group.key);
                        if (!button) { quotesMatch = false; continue; }
                        button.click();
                        visitedGroups += 1;
                        const visible = Array.from(document.querySelectorAll('#table-body tr[data-code]'));
                        quotesMatch = quotesMatch && JSON.stringify(visible.map(row => row.dataset.code).sort())
                          === JSON.stringify([...group.codes].sort());
                        for (const row of visible) {
                          const quote = byCode.get(row.dataset.code)?.quote;
                          const label = row.querySelector('[data-field="price"] .stock-code');
                          const isRetained = quote?.status === 'retained';
                          if (isRetained && !visited.has(row.dataset.code)) retained += 1;
                          quotesMatch = quotesMatch && pricesMatch(row, quote)
                            && (label?.textContent.trim() === '保留行情') === isRetained;
                          visited.add(row.dataset.code);
                        }
                      }
                    }
                    codes = Array.from(visited);
                  }
                  const sameCodes = strategy === 'long'
                    ? JSON.stringify([...codes].sort()) === JSON.stringify([...expected].sort())
                    : JSON.stringify(codes) === JSON.stringify(expected);
                  return {profile, strategy, status: current.status, rows: codes.length,
                    expected_rows: expected.length, matched: sameCodes,
                    quotes_complete: quotesMatch, retained_quotes: retained,
                    visited_groups: visitedGroups,
                    available_quote_count: current.coverage?.available_quote_count ?? null,
                    publication: document.querySelector('#publication-status')?.textContent,
                    stream: document.querySelector('#stream-status')?.textContent,
                    browser_errors: window.TraderDashboardDiagnostics.snapshot().browserErrors.length};
                })();""")
                if (isinstance(result, dict) and result.get("matched") and result.get("stream") == "实时"
                        and result.get("profile") == profile and result.get("strategy") == strategy
                        and result.get("status") == "ready" and result.get("quotes_complete")):
                    break
                time.sleep(0.1)
            if isinstance(result, dict):
                result["requested_view_matched"] = result.get("profile") == profile and result.get("strategy") == strategy
                result["nonempty"] = type(result.get("rows")) is int and result["rows"] > 0
            results.append(result)
        passed = all(isinstance(row, dict) and row.get("matched") and row.get("browser_errors") == 0
                     and row.get("stream") == "实时" and row.get("requested_view_matched")
                     and row.get("status") == "ready" and row.get("quotes_complete") and row.get("nonempty")
                     for row in results)
        return { "passed": passed,
                "summary": {"fixture": False, "browser": browser_name, "profiles": profiles, "strategies": results}}


def Main() -> int:
    parser = _parser()
    args = parser.parse_args()
    report: dict[str, object]
    try:
        if args.live_url:
            report = _live_browser(args.live_url)
            EmitReport(report)
            return 0 if report["passed"] else 1
        simulated_start = _validate(args)
        settings = LoadRuntimeSettings(args.runtime_config)
        report = _run(
            args,
            simulated_start,
            snapshot_retention_seconds=settings.api.web_snapshot_retention_seconds,
            patch_to_paint_budget_ms=settings.performance_budgets.latency_p95_ms["browser_patch_to_paint"],
        )
    except (OSError, RuntimeError, TypeError, ValueError) as exc:
        report = {
            "passed": False,
            "error": type(exc).__name__,
            "message": str(exc)[:300] or "no additional detail",
        }
    EmitReport(report)
    return 0 if report.get("passed") is True else 1
