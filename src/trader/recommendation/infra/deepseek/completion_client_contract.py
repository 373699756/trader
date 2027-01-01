"""Shared transport and start-and-stop contract for DeepSeek chat completions."""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, TypedDict

if TYPE_CHECKING:
    from typing_extensions import Unpack

from trader.infra.failures import AdapterFailure


@dataclass(frozen=True)
class ModelCapabilities:
    """Declarative capabilities table for a DeepSeek model.

    Attributes:
        preferred_structured_method: One of ``"json_object"``, ``"function_calling"``,
            or ``"none"``.  Controls how structured output is requested.
        requires_reasoning_roundtrip: When ``True``, messages returned by the model
            may contain a ``reasoning_content`` field that must be forwarded on
            the next turn.  ``temperature`` / ``top_p`` must not be sent.
        supports_tool_choice: Whether the model accepts ``tool_choice``.
        reasoning_effort: When not ``None``, this is sent as the
            ``reasoning_effort`` parameter (e.g. ``"high"``).
    """

    preferred_structured_method: str  # "json_object" | "function_calling" | "none"
    requires_reasoning_roundtrip: bool = False
    supports_tool_choice: bool = False
    reasoning_effort: str | None = None


@dataclass(frozen=True)
class DeepSeekHttpAttempt:
    http_status: int | None
    succeeded: bool
    timed_out: bool
    error: str
    latency_ms: float
    token_count: int
    failure: AdapterFailure | None = None


@dataclass(frozen=True)
class DeepSeekHttpResult:
    content: str | None
    status_code: int | None
    attempts: int
    timed_out: bool
    error: str
    usage: Mapping[str, object] = field(default_factory=dict)
    attempt_records: tuple[DeepSeekHttpAttempt, ...] = ()
    actual_model: str | None = None
    system_fingerprint: str | None = None
    finish_reason: str | None = None
    prompt_cache_hit_tokens: int = 0
    prompt_cache_miss_tokens: int = 0
    reasoning_content: str | None = field(default=None, repr=False)
    failure: AdapterFailure | None = None


class _CompletionRequiredOptions(TypedDict):
    base_url: str
    api_key: str
    model: str
    messages: Sequence[Mapping[str, Any]]
    timeout_seconds: float
    max_tokens: int
    reserve_attempt: Callable[[], bool]


class _CompletionOptionalOptions(TypedDict, total=False):
    maximum_attempts: int


class CompletionOptions(_CompletionRequiredOptions, _CompletionOptionalOptions):
    pass


class DeepSeekCompletionClient(ABC):
    """Interface that every DeepSeek HTTP transport must implement."""

    @abstractmethod
    def complete(
        self,
        **options: Unpack[CompletionOptions],
    ) -> DeepSeekHttpResult: ...

    @abstractmethod
    def capabilities(self, model: str) -> ModelCapabilities:
        """Return the declared capabilities for *model*."""
        ...


class DisabledDeepSeekClient(DeepSeekCompletionClient):
    """Keep the local review status readable without any network capability."""

    def capabilities(self, model: str) -> ModelCapabilities:
        return ModelCapabilities("none")

    def complete(self, **options: Unpack[CompletionOptions]) -> DeepSeekHttpResult:
        return DeepSeekHttpResult(None, None, 0, False, "disabled")


__all__ = [
    "DisabledDeepSeekClient",
    "DeepSeekCompletionClient",
    "DeepSeekHttpAttempt",
    "DeepSeekHttpResult",
    "CompletionOptions",
    "ModelCapabilities",
]
