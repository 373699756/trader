"""Parse intraday slots and capacities alongside the existing session settings."""

from __future__ import annotations

import re
from collections.abc import Mapping

from trader.infra.settings.models import GptScheduleSettings, MarketSessionSettings
from trader.infra.settings.parser import Boolean, ConfigurationError, Integer, RequireExactKeys


def ParseMinute(value: object, label: str) -> int:
    if not isinstance(value, str) or re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", value) is None:
        raise ConfigurationError(f"{label} must use HH:MM")
    hour, minute = value.split(":")
    return int(hour) * 60 + int(minute)


def ParseGptSchedule(raw: Mapping[str, object], sessions: MarketSessionSettings) -> GptScheduleSettings:
    RequireExactKeys(raw, {
        "enabled", "timeout_seconds", "prepare_time", "news_times", "market_scan_time", "first_review_time",
        "final_selection_time", "publish_time", "second_review_time", "request_cutoff", "market_batch_size",
        "review_batch_size", "review_batch_limit", "event_search_limit", "hotspot_stock_limit", "top_k",
    }, "gpt")
    news = raw["news_times"]
    if not isinstance(news, list) or len(news) != 4:
        raise ConfigurationError("gpt.news_times must have four daily slots")

    def minute(key: str) -> int:
        return ParseMinute(raw[key], f"gpt.{key}")

    policy = GptScheduleSettings(
        sessions=sessions, prepare_time=minute("prepare_time"),
        news_times=tuple(ParseMinute(item, "gpt.news_times") for item in news),
        market_scan_time=minute("market_scan_time"), first_review_time=minute("first_review_time"),
        final_selection_time=minute("final_selection_time"), publish_time=minute("publish_time"),
        second_review_time=minute("second_review_time"), request_cutoff=minute("request_cutoff"),
        market_batch_size=Integer(raw, "market_batch_size", minimum=1, maximum=100),
        review_batch_size=Integer(raw, "review_batch_size", minimum=1, maximum=4),
        review_batch_limit=Integer(raw, "review_batch_limit", minimum=1, maximum=12),
        event_search_limit=Integer(raw, "event_search_limit", minimum=0, maximum=8),
        hotspot_stock_limit=Integer(raw, "hotspot_stock_limit", minimum=0, maximum=2),
        top_k=Integer(raw, "top_k", minimum=1, maximum=6),
    )
    opening, afternoon, tail, late = policy.news_times
    if not (
        policy.prepare_time < sessions.morning_open and policy.prepare_time < opening < afternoon < tail
        < policy.market_scan_time < policy.first_review_time < late < policy.final_selection_time
        < policy.publish_time == 14 * 60 + 45
        and policy.publish_time < policy.second_review_time < policy.request_cutoff <= 14 * 60 + 57
    ):
        raise ConfigurationError("gpt slots must be ordered around the fixed 14:45 publication and 14:57 cutoff")
    # A disabled GPT schedule cannot invalidate a custom local-only market session.
    if Boolean(raw, "enabled") and not (
        sessions.morning_open <= opening < sessions.morning_close
        and sessions.afternoon_open <= afternoon < policy.request_cutoff < sessions.afternoon_close
    ):
        raise ConfigurationError("gpt slots must be inside their continuous trading sessions")
    if policy.review_batch_size * policy.review_batch_limit < 48:
        raise ConfigurationError("gpt review capacity must cover 48 distinct seats")
    return policy


__all__ = ["ParseGptSchedule", "ParseMinute"]
