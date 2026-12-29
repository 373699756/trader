#!/usr/bin/env python3
"""Sample live 统一 Web APIs and detect recommendation-funnel state anomalies."""

from __future__ import annotations

import argparse
import json
import time
import urllib.parse
from collections.abc import Mapping
from datetime import datetime
from zoneinfo import ZoneInfo

from scripts.core.reporting import EmitReport
from scripts.recommendation.web.web_health_contract import FetchIssue, ParseWebSample, WebSample
from scripts.recommendation.web.web_health_findings import SHORT_STRATEGIES, AnalyzeSamples
from scripts.recommendation.web.web_health_report import BuildSampleReport
from trader.infra.http_contracts import HttpConnectionError, HttpResponseTooLarge, HttpStatusError
from trader.recommendation.domain.scoring.profile_identity import SCORING_PROFILE_IDS

_SHANGHAI = ZoneInfo("Asia/Shanghai")
_MAX_RESPONSE_BYTES = 1_048_576


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", default="http://127.0.0.1:5000", help="running trader-server base URL")
    parser.add_argument("--profile", choices=SCORING_PROFILE_IDS, help="read the selected running scoring profile")
    parser.add_argument("--samples", type=int, default=6, help="number of API sample rounds (default: 6)")
    parser.add_argument(
        "--interval-seconds",
        type=float,
        default=5.0,
        help="wall-clock delay between samples (default: 5)",
    )
    parser.add_argument("--timeout-seconds", type=float, default=3.0, help="timeout per HTTP request")
    parser.add_argument("--complete-rounds", type=int, default=0, help="explicit SSE/atomic API eight-head observation")
    parser.add_argument("--observation-seconds", type=float, help="complete-round observation budget, at most 900 seconds")
    parser.add_argument(
        "--consecutive-zero-threshold",
        type=int,
        default=3,
        help="consecutive eligible zero samples required for a persistent-zero finding",
    )
    parser.add_argument(
        "--strategy",
        action="append",
        choices=SHORT_STRATEGIES,
        dest="strategies",
        help="short strategy to inspect; repeat to select multiple (default: all)",
    )
    return parser


def CollectSamples(
    base_url: str,
    *,
    strategies: tuple[str, ...],
    sample_count: int,
    interval_seconds: float,
    timeout_seconds: float,
    scoring_profile: str | None = None,
) -> tuple[WebSample, ...]:
    samples: list[WebSample] = []
    for sample_number in range(1, sample_count + 1):
        samples.append(_collect_sample(base_url, strategies, sample_number, timeout_seconds, scoring_profile))
        if sample_number < sample_count:
            time.sleep(interval_seconds)
    return tuple(samples)


def _collect_sample(
    base_url: str,
    strategies: tuple[str, ...],
    sample_number: int,
    timeout_seconds: float,
    scoring_profile: str | None = None,
) -> WebSample:
    status_payload: Mapping[str, object] | None = None
    freeze_payloads: dict[str, Mapping[str, object]] = {}
    issues: list[FetchIssue] = []
    suffix = "?" + urllib.parse.urlencode({"profile": scoring_profile}) if scoring_profile else ""
    try:
        status_payload = FetchMapping(f"{base_url}/api/status{suffix}", timeout_seconds)
    except FetchError as exc:
        issues.append(FetchIssue("status", exc.error_code))
    for strategy in (*strategies, "long"):
        endpoint = f"freeze:{strategy}"
        try:
            freeze_payloads[strategy] = FetchMapping(
                f"{base_url}/api/freezes/{strategy}/current{suffix}",
                timeout_seconds,
            )
        except FetchError as exc:
            issues.append(FetchIssue(endpoint, exc.error_code))
    return ParseWebSample(
        sample_number,
        datetime.now(_SHANGHAI).isoformat(),
        status_payload=status_payload,
        freeze_payloads=freeze_payloads,
        fetch_issues=tuple(issues),
    )


class FetchError(RuntimeError):
    def __init__(self, error_code: str) -> None:
        super().__init__(error_code)
        self.error_code = error_code


def FetchMapping(url: str, timeout_seconds: float) -> Mapping[str, object]:
    from trader.bootstrap import OpenExternalHttp

    try:
        with OpenExternalHttp() as transport:
            response = transport.get(
                url,
                headers={"Accept": "application/json"},
                timeout=timeout_seconds,
                max_response_bytes=_MAX_RESPONSE_BYTES,
            )
        response.raise_for_status()
        payload = response.content
    except HttpStatusError as exc:
        raise FetchError(f"http_{exc.status_code}") from exc
    except HttpConnectionError as exc:
        raise FetchError("connection_failed") from exc
    except HttpResponseTooLarge as exc:
        raise FetchError("response_too_large") from exc
    except TimeoutError as exc:
        raise FetchError("request_timeout") from exc
    except OSError as exc:
        raise FetchError("request_os_error") from exc
    if len(payload) > _MAX_RESPONSE_BYTES:
        raise FetchError("response_too_large")
    try:
        value = json.loads(payload)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise FetchError("invalid_json") from exc
    if not isinstance(value, dict) or any(not isinstance(key, str) for key in value):
        raise FetchError("invalid_json_root")
    return value


def _normalize_base_url(value: str) -> str:
    parsed = urllib.parse.urlsplit(value.strip())
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise ValueError("--base-url must be an absolute HTTP(S) URL")
    if parsed.username is not None or parsed.password is not None or parsed.query or parsed.fragment:
        raise ValueError("--base-url cannot contain credentials, query parameters, or fragments")
    path = parsed.path.rstrip("/")
    return urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, path, "", ""))


def _validate_args(args: argparse.Namespace) -> tuple[str, tuple[str, ...]]:
    if args.samples < 1:
        raise ValueError("--samples must be positive")
    if args.interval_seconds < 0.0:
        raise ValueError("--interval-seconds must not be negative")
    if args.timeout_seconds <= 0.0:
        raise ValueError("--timeout-seconds must be positive")
    if not 1 <= args.consecutive_zero_threshold <= args.samples:
        raise ValueError("--consecutive-zero-threshold must be between 1 and --samples")
    strategies = tuple(dict.fromkeys(args.strategies or SHORT_STRATEGIES))
    if args.complete_rounds:
        if args.strategies or args.observation_seconds is None:
            raise ValueError("complete-round observation requires both strategies and an observation budget")
    elif args.observation_seconds is not None:
        raise ValueError("--observation-seconds requires --complete-rounds")
    return _normalize_base_url(args.base_url), strategies


def Main() -> int:
    parser = _parser()
    args = parser.parse_args()
    try:
        base_url, strategies = _validate_args(args)
        if args.complete_rounds:
            from scripts.recommendation.web.complete_round_observation import (
                ObservationFetchError,
                ObserveCompleteRounds,
            )
            from trader.bootstrap import OpenExternalHttp

            def fetch_mapping(url: str, timeout_seconds: float) -> Mapping[str, object]:
                try:
                    return FetchMapping(url, timeout_seconds)
                except FetchError as exc:
                    raise ObservationFetchError(exc.error_code) from exc

            with OpenExternalHttp() as transport:
                report = ObserveCompleteRounds(
                    base_url,
                    required_rounds=args.complete_rounds,
                    observation_seconds=args.observation_seconds,
                    interval_seconds=args.interval_seconds,
                    timeout_seconds=args.timeout_seconds,
                    scoring_profile=args.profile,
                    fetch_mapping=fetch_mapping,
                    transport=transport,
                )
            EmitReport(report)
            return 0 if report.get("status") == "passed" else 1
        samples = CollectSamples(
            base_url,
            strategies=strategies,
            sample_count=args.samples,
            interval_seconds=args.interval_seconds,
            timeout_seconds=args.timeout_seconds,
            scoring_profile=args.profile,
        )
        findings = AnalyzeSamples(
            samples,
            strategies=strategies,
            consecutive_zero_threshold=args.consecutive_zero_threshold,
        )
        report = BuildSampleReport(
            base_url,
            samples,
            findings,
            strategies=strategies,
            consecutive_zero_threshold=args.consecutive_zero_threshold,
        )
    except (OSError, RuntimeError, TypeError, ValueError) as exc:
        report = {
            "status": "failed",
            "error": type(exc).__name__,
        }
    EmitReport(report)
    return 0 if report.get("status") in {"passed", "degraded"} else 1
