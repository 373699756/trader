"""SSE response for the bounded unified event stream."""

from __future__ import annotations

import json
import queue
from collections.abc import Callable, Iterator

from flask import Response, stream_with_context

from trader.http_api.response.freeze_projection import SerializeEvent
from trader.recommendation.application.pipeline.freeze_publish.event_stream import (
    ResyncEventPayload,
    ResyncReason,
    UnifiedFreezeEventStream,
    UnifiedPublishedEvent,
    UnifiedSubscription,
)
from trader.recommendation.application.pipeline.freeze_publish.read_only_queries import UnifiedFreezeQueries


def FreezeEventResponse(
    stream: UnifiedFreezeEventStream,
    subscription: UnifiedSubscription,
    *,
    event_queries: Callable[[str | None], UnifiedFreezeQueries],
    heartbeat_seconds: float,
) -> Response:
    def generate() -> Iterator[str]:
        subscriber = subscription.queue
        try:
            yield ": connected\n\n"
            if subscription.resync_reason is not None:
                yield _encode(_resync(subscription.server_sequence_at_open, subscription.resync_reason), event_queries)
            else:
                for event in subscription.replay:
                    yield _encode(event, event_queries)
            while True:
                if not stream.is_subscribed(subscriber):
                    yield _encode(_resync(stream.last_sequence(), "slow_subscriber"), event_queries)
                    return
                try:
                    event = subscriber.get(timeout=max(1.0, heartbeat_seconds))
                except queue.Empty:
                    yield ": heartbeat\n\n"
                    continue
                yield _encode(event, event_queries)
        finally:
            stream.unsubscribe(subscriber)

    response = Response(stream_with_context(generate()), mimetype="text/event-stream")
    response.call_on_close(lambda: stream.unsubscribe(subscription.queue))
    response.headers["Cache-Control"] = "no-cache, no-transform"
    response.headers["X-Accel-Buffering"] = "no"
    response.headers["Connection"] = "keep-alive"
    return response


def _encode(event: UnifiedPublishedEvent, event_queries: Callable[[str | None], UnifiedFreezeQueries]) -> str:
    payload = json.dumps(
        SerializeEvent(event, event_queries=event_queries),
        ensure_ascii=False,
        allow_nan=False,
        separators=(",", ":"),
        sort_keys=True,
    )
    return f"id: {event.sequence}\nevent: {event.event_type}\ndata: {payload}\n\n"


def _resync(sequence: int, reason: ResyncReason) -> UnifiedPublishedEvent:
    return UnifiedPublishedEvent(sequence, "resync_required", ResyncEventPayload(reason))


__all__ = ["FreezeEventResponse"]
