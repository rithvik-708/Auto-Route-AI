"""Real-time dashboard events over a capped Redis Stream.

Why a stream rather than Pub/Sub: entries carry monotonically increasing IDs, so SSE clients can
reconnect with ``Last-Event-ID`` and replay what they missed (up to ``maxlen`` entries).
PostgreSQL stays the source of truth for history; this is a low-latency, bounded feed.

``publish`` is synchronous and never blocks: it validates/whitelists the payload and puts it on
a bounded in-process queue that a background task drains with pipelined ``XADD``. Only
whitelisted scalar fields are published, so user prompts and answers cannot leak into events.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any

from redis.asyncio import Redis
from redis.exceptions import RedisError

logger = logging.getLogger("gateway.events")

EVENTS_KEY = "gateway:events"
MAX_STRING = 300
MAX_EVENT_BYTES = 4096


class EventType(StrEnum):
    INFERENCE_STARTED = "inference_started"
    INFERENCE_COMPLETED = "inference_completed"
    ROUTING_DECISION = "routing_decision"
    FALLBACK_TRIGGERED = "fallback_triggered"
    CIRCUIT_BREAKER_OPENED = "circuit_breaker_opened"
    CIRCUIT_BREAKER_CLOSED = "circuit_breaker_closed"
    SHADOW_EVAL_QUEUED = "shadow_eval_queued"
    SHADOW_EVAL_COMPLETED = "shadow_eval_completed"
    THRESHOLD_ADJUSTED = "threshold_adjusted"
    CHAOS_INJECTED = "chaos_injected"
    PROVIDER_HEALTH_CHANGED = "provider_health_changed"


# Whitelist per event type. Anything not listed is dropped before publishing.
ALLOWED_FIELDS: dict[EventType, frozenset[str]] = {
    EventType.INFERENCE_STARTED: frozenset({"request_id", "requested_model", "streaming"}),
    EventType.ROUTING_DECISION: frozenset(
        {"request_id", "complexity", "threshold", "intent_tier", "model", "tier", "reason", "streaming"}
    ),
    EventType.INFERENCE_COMPLETED: frozenset(
        {
            "request_id",
            "model",
            "tier",
            "complexity",
            "latency_ms",
            "ttft_ms",
            "input_tokens",
            "output_tokens",
            "cost",
            "baseline_cost",
            "savings",
            "usage_available",
            "fallback",
            "status",
            "success",
            "streaming",
            "error_type",
            "prompt_snippet",
        }
    ),
    EventType.FALLBACK_TRIGGERED: frozenset({"request_id", "model", "tier", "reason", "attempts"}),
    EventType.CIRCUIT_BREAKER_OPENED: frozenset({"model", "transition", "kind"}),
    EventType.CIRCUIT_BREAKER_CLOSED: frozenset({"model", "transition"}),
    EventType.PROVIDER_HEALTH_CHANGED: frozenset({"model", "state", "transition"}),
    EventType.SHADOW_EVAL_QUEUED: frozenset({"request_id", "model", "tier", "result", "insertion_ms"}),
    EventType.SHADOW_EVAL_COMPLETED: frozenset(
        {"request_id", "model", "judge_model", "status", "score", "latency_ms", "error_type", "attempt"}
    ),
    EventType.THRESHOLD_ADJUSTED: frozenset(
        {
            "previous_threshold",
            "new_threshold",
            "rolling_average_score",
            "evaluation_count",
            "reason",
            "source",
            "mode",
        }
    ),
    EventType.CHAOS_INJECTED: frozenset({"model", "failure_type", "enabled", "expires_at", "duration_seconds"}),
}


def _scalar(value: Any) -> Any:
    if value is None or isinstance(value, bool | int):
        return value
    if isinstance(value, float):
        return round(value, 8)
    return str(value)[:MAX_STRING]


def build_event(event: EventType, fields: dict[str, Any], *, now: datetime | None = None) -> dict[str, Any]:
    """Whitelist + coerce fields into a JSON-safe, size-bounded event payload."""
    allowed = ALLOWED_FIELDS[event]
    payload: dict[str, Any] = {"event": event.value, "timestamp": (now or datetime.now(UTC)).isoformat()}
    payload.update({k: _scalar(v) for k, v in fields.items() if k in allowed})
    return payload


def encode_event(payload: dict[str, Any]) -> str | None:
    data = json.dumps(payload, separators=(",", ":"), allow_nan=False, default=str)
    return data if len(data.encode()) <= MAX_EVENT_BYTES else None


class EventPublisher:
    def __init__(self, redis: Redis, *, maxlen: int = 5000, queue_size: int = 5000, enabled: bool = True) -> None:
        self._redis = redis
        self._maxlen = maxlen
        self.enabled = enabled
        self._queue: asyncio.Queue[str] = asyncio.Queue(maxsize=queue_size)
        self._task: asyncio.Task[None] | None = None
        self._stopping = asyncio.Event()
        self.published = 0
        self.dropped = 0
        self.errors = 0
        self._writing = 0  # batches taken off the queue by the background task, not yet written

    def publish(self, event: EventType, **fields: Any) -> bool:
        if not self.enabled:
            return False
        try:
            data = encode_event(build_event(event, fields))
        except (TypeError, ValueError) as exc:
            logger.error("event_encode_failed", extra={"event_type": event.value, "error_type": type(exc).__name__})
            return False
        if data is None:
            self.dropped += 1
            logger.warning("event_too_large", extra={"event_type": event.value})
            return False
        try:
            self._queue.put_nowait(data)
        except asyncio.QueueFull:
            self.dropped += 1
            return False
        return True

    async def start(self) -> None:
        if self.enabled and self._task is None:
            self._task = asyncio.create_task(self._run(), name="event-publisher")

    async def stop(self) -> None:
        self._stopping.set()
        if self._task is None:
            return
        try:
            await asyncio.wait_for(self._task, timeout=5.0)
        except TimeoutError:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task

    async def flush(self) -> None:
        """Write everything published so far, including a batch the background task is writing."""
        while not self._queue.empty() or self._writing:
            if self._queue.empty():
                await asyncio.sleep(0.005)
                continue
            await self._write(self._drain(500))

    def _drain(self, limit: int) -> list[str]:
        batch: list[str] = []
        while len(batch) < limit:
            try:
                batch.append(self._queue.get_nowait())
            except asyncio.QueueEmpty:
                break
        return batch

    async def _run(self) -> None:
        while True:
            if self._stopping.is_set() and self._queue.empty():
                return
            try:
                first = await asyncio.wait_for(self._queue.get(), timeout=0.25)
            except TimeoutError:
                continue
            self._writing += 1
            try:
                await self._write([first, *self._drain(199)])
            finally:
                self._writing -= 1

    async def _write(self, batch: list[str]) -> None:
        if not batch:
            return
        try:
            pipe = self._redis.pipeline(transaction=False)
            for data in batch:
                pipe.xadd(EVENTS_KEY, {"e": data}, maxlen=self._maxlen, approximate=True)
            await pipe.execute()
            self.published += len(batch)
        except (RedisError, OSError) as exc:
            # Live events are best-effort; history is in PostgreSQL. Count, log, move on.
            self.errors += 1
            self.dropped += len(batch)
            logger.warning("event_publish_failed", extra={"count": len(batch), "error_type": type(exc).__name__})

    def stats(self) -> dict[str, Any]:
        return {
            "enabled": self.enabled,
            "queue_depth": self._queue.qsize(),
            "published": self.published,
            "dropped": self.dropped,
            "errors": self.errors,
        }
