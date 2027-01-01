"""Provide manual extraction adapters a narrow capability for one authorized run."""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Protocol, TypeVar

from trader.infra.openai.client import OpenAIClient
from trader.infra.openai.contracts import OpenAIModel, OpenAIRequest, OpenAIResult

T = TypeVar("T")


class CandidateExtractor(Protocol):
    def extract(
        self, *, task: str, manual_run: str, instructions: str, input_text: str,
        schema_name: str, schema_json: str, deadline: float, parse: Callable[[object], T],
        search_domains: tuple[str, ...] = (),
    ) -> OpenAIResult[T]: ...


@dataclass(frozen=True, slots=True)
class ManualCandidateExtractor:
    _client: OpenAIClient = field(repr=False)
    _manual_run: str
    _allowed_domains: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not re.fullmatch(r"[a-zA-Z0-9_.:-]{1,160}", self._manual_run):
            raise ValueError("manual_run_required")
        if not isinstance(self._allowed_domains, tuple):
            raise ValueError("invalid_search_domains")

    def extract(
        self, *, task: str, manual_run: str, instructions: str, input_text: str,
        schema_name: str, schema_json: str, deadline: float, parse: Callable[[object], T],
        search_domains: tuple[str, ...] = (),
    ) -> OpenAIResult[T]:
        if manual_run != self._manual_run:
            return OpenAIResult(error="manual_run_mismatch")
        if any(domain not in self._allowed_domains for domain in search_domains):
            return OpenAIResult(error="search_not_permitted")
        if not task:
            return OpenAIResult(error="invalid_request")
        try:
            request = OpenAIRequest(
                f"manual.{task}", OpenAIModel.TERRA, instructions, input_text, schema_name, schema_json,
                max_output_tokens=2_000, manual_run=manual_run, search_domains=search_domains,
                max_search_calls=1 if search_domains else 0,
            )
        except ValueError:
            return OpenAIResult(error="invalid_request")
        return self._client.respond(request, deadline=deadline, parse=parse)


__all__ = ["CandidateExtractor", "ManualCandidateExtractor"]
