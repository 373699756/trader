"""One explicit, budgeted HTTP attempt per reservation, with bounded retries."""

from __future__ import annotations

import math
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from email.utils import parsedate_to_datetime
from typing import TypeVar

from trader.infra.http_contracts import HttpCancelled, HttpConnectionError, HttpError, HttpTimeout, HttpTransport
from trader.infra.openai.access import LoadLocalAccess, LocalAccess
from trader.infra.openai.budget import BudgetError, OpenAIBudget
from trader.infra.openai.contracts import OpenAIGrant, OpenAIRequest, OpenAIResult, OpenAIUsage
from trader.infra.openai.responses import BuildResponsesPayload, ReadReceipt, Receipt, ResponsesPayload
from trader.infra.settings.models import GptSettings

T = TypeVar("T")
_ENDPOINT = "https://api.openai.com/v1/responses"
_RETRYABLE = frozenset({"temporary_limit", "server_error", "connection_error", "schema_error"})


@dataclass(frozen=True, slots=True)
class OpenAIClient:
    settings: GptSettings
    budget: OpenAIBudget
    open_http: Callable[[], HttpTransport]
    authorize: Callable[[], OpenAIGrant | None]
    cancel_requested: Callable[[], bool]
    monotonic: Callable[[], float]
    sleep: Callable[[float], None]
    jitter: Callable[[], float]
    local_access: LocalAccess | None = None

    def active(self) -> bool:
        return self.local_access is not None and self.local_access.active(self.budget.clock())

    def _current_grant(self) -> OpenAIGrant | None:
        grant = self.authorize()
        if self.local_access is not None and (
            grant != self.local_access.grant
            or LoadLocalAccess(self.budget, self.settings.api_key, self.settings.timeout_seconds) != self.local_access
        ):
            return None
        return grant

    def can_cover(self, requests: tuple[OpenAIRequest, ...], *, deadline: float) -> bool:
        """Preflight a complete scan. Every physical send still reserves its own budget."""
        if (
            not self.settings.enabled or self.settings.credential_error or not self.settings.api_key
            or not math.isfinite(deadline) or self._stopped(deadline)
        ):
            return False
        grant = self._current_grant()
        if grant is None:
            return False
        try:
            limits = tuple((request, BuildResponsesPayload(
                request, correction=False, verified_search_input_limit=grant.verified_search_input_limit,
            ).input_limit) for request in requests)
            if self._stopped(deadline):
                return False
            self.budget.require_coverage(limits, grant, timeout_seconds=max(0.0, deadline - self.monotonic()))
        except (ValueError, RecursionError, BudgetError):
            return False
        return not self._stopped(deadline)

    def respond(
        self, request: OpenAIRequest, *, deadline: float, parse: Callable[[object], T],
        can_start: Callable[[datetime], bool] | None = None,
    ) -> OpenAIResult[T]:
        """Parse must validate domain fields and ranges, raising ValueError on rejection."""
        if not self.settings.enabled:
            return OpenAIResult(error="disabled")
        if self.settings.credential_error or not self.settings.api_key:
            return OpenAIResult(error=self.settings.credential_error or "credential_missing")
        if not math.isfinite(deadline):
            return OpenAIResult(error="deadline")
        attempts = 0
        correction = False
        while True:
            stop = self._stopped(deadline)
            if stop:
                return OpenAIResult(error=stop, attempts=attempts)
            grant = self._current_grant()
            if grant is None or not grant.permits(request, self.budget.clock()):
                return OpenAIResult(error="authorization_required", attempts=attempts)
            try:
                payload = BuildResponsesPayload(
                    request, correction=correction, verified_search_input_limit=grant.verified_search_input_limit
                )
            except (ValueError, RecursionError):
                return OpenAIResult(error="invalid_request", attempts=attempts)
            try:
                reserved = self.budget.reserve(
                    request, grant, attempt=attempts + 1, input_limit=payload.input_limit,
                    timeout_seconds=max(0.0, deadline - self.monotonic()),
                )
                current = self._current_grant()
                stop = self._stopped(deadline)
                now = self.budget.clock()
                # Waiting for the ledger can exhaust the launch window before the response deadline.
                if not stop and can_start is not None and not can_start(now):
                    stop = "outside_window"
                if stop or current != grant or not grant.permits(request, now):
                    self.budget.settle(
                        reserved, "unsent", OpenAIUsage(0, 0, 0, 0, 0),
                        timeout_seconds=max(0.0, deadline - self.monotonic()),
                    )
                    return OpenAIResult(error=stop or "authorization_required", attempts=attempts)
                attempts += 1
                expiry = self.monotonic() + (grant.expires_at - now).total_seconds()
                receipt = self._send(request, grant, payload, min(deadline, expiry), parse)
                self.budget.settle(
                    reserved, receipt.error or "completed", receipt.usage,
                    timeout_seconds=max(0.0, deadline - self.monotonic()),
                )
            except BudgetError as exc:
                return OpenAIResult(error=str(exc), attempts=attempts)
            stop = self._stopped(deadline)
            if stop:
                return OpenAIResult(error=stop, attempts=attempts, usage=receipt.usage)
            if not receipt.error:
                return OpenAIResult(receipt.value, "", attempts, receipt.usage, receipt.sources)
            if attempts == request.max_attempts or receipt.error not in _RETRYABLE or correction and receipt.error == "schema_error":
                return OpenAIResult(error=receipt.error, attempts=attempts, usage=receipt.usage)
            if receipt.error == "schema_error":
                correction = True
                continue
            if not self._backoff(attempts, receipt.retry_after, min(deadline, expiry)):
                return OpenAIResult(error="cancelled" if self.cancel_requested() else "deadline", attempts=attempts)

    def _stopped(self, deadline: float) -> str:
        if self.cancel_requested():
            return "cancelled"
        return "deadline" if self.monotonic() >= deadline else ""

    def _send(
        self, request: OpenAIRequest, grant: OpenAIGrant, payload: ResponsesPayload,
        deadline: float, parse: Callable[[object], T],
    ) -> Receipt[T]:
        timeout = min(self.settings.timeout_seconds, deadline - self.monotonic())
        if timeout <= 0:
            return Receipt("deadline")
        headers = {
            "Authorization": f"Bearer {self.settings.api_key}",
            "OpenAI-Organization": grant.organization,
            "OpenAI-Project": grant.project,
        }
        try:
            with self.open_http() as transport:
                response = transport.post(
                    _ENDPOINT, headers=headers, json=payload.body, timeout=timeout,
                    deadline=deadline, max_response_bytes=2_097_152, cancel_requested=self.cancel_requested,
                )
            if (
                response.headers.get("openai-organization", grant.organization) != grant.organization
                or response.headers.get("openai-project", grant.project) != grant.project
            ):
                return Receipt("account_mismatch")
            return ReadReceipt(response, request, payload, parse)
        except HttpCancelled:
            return Receipt("cancelled")
        except HttpTimeout:
            return Receipt("timeout")
        except HttpConnectionError:
            return Receipt("connection_error")
        except HttpError:
            return Receipt("transport_error")

    def _backoff(self, attempts: int, retry_after: str, deadline: float) -> bool:
        delay = 2 ** (attempts - 1) + self.jitter()
        if retry_after:
            try:
                seconds = float(retry_after)
            except ValueError:
                try:
                    at = parsedate_to_datetime(retry_after)
                    seconds = (at - self.budget.clock()).total_seconds()
                except (TypeError, ValueError, OverflowError):
                    return False
            if not math.isfinite(seconds):
                return False
            delay = max(delay, seconds)
        if self.monotonic() + delay >= deadline:
            return False
        while delay > 0:
            if self._stopped(deadline):
                return False
            step = min(delay, 0.1)
            self.sleep(step)
            delay -= step
        return True


__all__ = ["OpenAIClient"]
