"""Immutable inputs and results for the explicitly authorized Responses client."""

from __future__ import annotations

import re
from dataclasses import KW_ONLY, dataclass, field
from datetime import date, datetime
from enum import Enum
from typing import Generic, TypeVar

from trader.infra.clock.shanghai import InShanghaiTime

T = TypeVar("T")


class OpenAIModel(Enum):
    SOL = "gpt-6.1-sol"
    ASTRA = "gpt-6.3-astra"


@dataclass(frozen=True, slots=True)
class OpenAIRequest:
    """A stable task ID includes business date, slot and batch across restart."""

    task: str
    model: OpenAIModel
    instructions: str = field(repr=False)
    input_text: str = field(repr=False)
    schema_name: str
    schema_json: str = field(repr=False)
    max_output_tokens: int
    _: KW_ONLY
    search_domains: tuple[str, ...] = ()
    max_search_calls: int = 0
    max_attempts: int = 3
    manual_run: str = ""
    use_protected: bool = False

    def __post_init__(self) -> None:
        if (
            not re.fullmatch(r"[a-zA-Z0-9_.:-]{1,160}", self.task)
            or not isinstance(self.model, OpenAIModel)
            or not self.instructions.strip()
            or not self.input_text.strip()
            or not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", self.schema_name)
            or len(self.schema_json) > 32_768
            or len(self.input_text) + len(self.instructions) > 260_000
            or type(self.max_output_tokens) is not int
            or not 16 <= self.max_output_tokens <= 16_384
            or type(self.max_search_calls) is not int
            or not 0 <= self.max_search_calls <= 8
            or type(self.max_attempts) is not int
            or not 1 <= self.max_attempts <= 3
            or bool(self.search_domains) != bool(self.max_search_calls)
            or not isinstance(self.search_domains, tuple)
            or len(self.search_domains) > 100
            or not re.fullmatch(r"[a-zA-Z0-9_.:-]{0,160}", self.manual_run)
            or type(self.use_protected) is not bool
            or self.manual_run and self.use_protected
        ):
            raise ValueError("openai_request_invalid")


@dataclass(frozen=True, slots=True, kw_only=True)
class OpenAIGrant:
    """Verified net allowance for one period, after external spend and reserves.

    All amounts are integer billionths of a US dollar. A grant is supplied at
    runtime only, independently of user login, credential and task parameters.
    """

    organization: str = field(repr=False)
    project: str = field(repr=False)
    starts_at: datetime
    expires_at: datetime
    allowance_nusd: int
    protected_nusd: int
    request_limit: int
    requests_per_minute: int
    models: tuple[OpenAIModel, ...]
    trading_days: tuple[date, ...] = ()
    search_domains: tuple[str, ...] = ()
    # An independently verified upper bound for total billable input, including
    # all retrieved content. No such bound is inferred from a search count.
    verified_search_input_limit: int | None = None
    verified_search_call_limit: int = 0
    credit_only_verified: bool = False
    price_verified: bool = False

    def __post_init__(self) -> None:
        if (
            not re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", self.organization)
            or not re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", self.project)
            or self.starts_at.utcoffset() is None
            or self.expires_at.utcoffset() is None
            or self.starts_at >= self.expires_at
            or not all(type(value) is int and 0 <= value < 2**63 for value in (
                self.allowance_nusd, self.protected_nusd, self.request_limit, self.requests_per_minute
            ))
            or self.protected_nusd > self.allowance_nusd
            or not isinstance(self.models, tuple)
            or not all(isinstance(model, OpenAIModel) for model in self.models)
            or not isinstance(self.trading_days, tuple)
            or any(
                type(day) is not date
                or not InShanghaiTime(self.starts_at).date() <= day < InShanghaiTime(self.expires_at).date()
                for day in self.trading_days
            )
            or self.trading_days != tuple(sorted(set(self.trading_days)))
            or not isinstance(self.search_domains, tuple)
            or self.verified_search_input_limit is not None and (
                type(self.verified_search_input_limit) is not int
                or not 1 <= self.verified_search_input_limit <= 10_000_000
            )
            or type(self.verified_search_call_limit) is not int
            or not 0 <= self.verified_search_call_limit <= 8
            or any(not re.fullmatch(r"(?:[a-z0-9][a-z0-9-]{0,62}\.)+[a-z]{2,63}", domain)
                   for domain in self.search_domains)
        ):
            raise ValueError("openai_grant_invalid")

    def permits(self, request: OpenAIRequest, now: datetime) -> bool:
        return (
            self.credit_only_verified is True
            and self.price_verified is True
            and self.starts_at <= now < self.expires_at
            and (not self.trading_days or bool(request.manual_run) or InShanghaiTime(now).date() in self.trading_days)
            and request.model in self.models
            and (not request.max_search_calls or self.verified_search_input_limit is not None)
            and request.max_search_calls <= self.verified_search_call_limit
            and all(domain in self.search_domains for domain in request.search_domains)
        )


@dataclass(frozen=True, slots=True)
class OpenAIUsage:
    input_tokens: int
    output_tokens: int
    cached_tokens: int
    cache_write_tokens: int
    search_calls: int

    def __post_init__(self) -> None:
        counters = (self.input_tokens, self.output_tokens, self.cached_tokens, self.cache_write_tokens, self.search_calls)
        if not all(type(item) is int and 0 <= item <= 10_000_000 for item in counters):
            raise ValueError("openai_usage_invalid")
        if self.cached_tokens + self.cache_write_tokens > self.input_tokens:
            raise ValueError("openai_usage_invalid")

    def cost_nusd(self, model: OpenAIModel) -> int:
        """Standard tier, default 30 minute cache writes. Search text is already in input."""
        ordinary = self.input_tokens - self.cached_tokens - self.cache_write_tokens
        input_price, cached_price = _PRICES[model]
        long_context = self.input_tokens > 272_000
        inputs = ordinary * input_price + self.cached_tokens * cached_price
        inputs += self.cache_write_tokens * input_price * 5 // 4
        outputs = self.output_tokens * input_price * 5
        return (
            inputs * (2 if long_context else 1)
            + (outputs * 3 // 2 if long_context else outputs)
            + self.search_calls * 10_000_000
        )


_PRICES = {OpenAIModel.SOL: (2_000, 100), OpenAIModel.ASTRA: (8_000, 400)}


@dataclass(frozen=True, slots=True)
class OpenAIResult(Generic[T]):
    value: T | None = field(default=None, repr=False)
    error: str = ""
    attempts: int = 0
    usage: OpenAIUsage | None = None
    sources: tuple[str, ...] = field(default=(), repr=False)


__all__ = ["OpenAIGrant", "OpenAIModel", "OpenAIRequest", "OpenAIResult", "OpenAIUsage"]
