"""Server-Sent Events: live dashboard feed backed by the ``gateway:events`` Redis Stream.

* Every event carries its stream ID as the SSE ``id``; reconnecting clients send it back as
  ``Last-Event-ID`` (browsers do this automatically) and receive everything they missed that is
  still in the capped stream.
* A heartbeat comment is sent when no event arrives within ``EVENTS_HEARTBEAT_SECONDS``, which
  keeps proxies from closing the connection and bounds how long a dead client goes unnoticed.
* Concurrent streams are capped; reads use the dedicated blocking Redis client.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from collections.abc import AsyncIterator, Awaitable, Callable

from fastapi import APIRouter, Depends, Request
from fastapi.responses import StreamingResponse
from redis.asyncio import Redis
from redis.exceptions import RedisError

from app.core.exceptions import GatewayError
from app.dependencies import get_container, require_admin
from app.services.event_publisher import EVENTS_KEY

logger = logging.getLogger("gateway.sse")

router = APIRouter(prefix="/admin/events", tags=["events"], dependencies=[Depends(require_admin)])

_STREAM_ID = re.compile(r"^\d{1,20}-\d{1,20}$")
_EVENT_NAME = re.compile(r"^[a-z_]{1,40}$")
RETRY_MS = 3000


class TooManyStreamsError(GatewayError):
    http_status = 429
    error_type = "rate_limit_error"
    code = "too_many_event_streams"


class StreamSlots:
    """Bounded counter of open SSE connections (per process)."""

    def __init__(self, limit: int) -> None:
        self.limit = limit
        self.active = 0

    def try_acquire(self) -> bool:
        if self.active >= self.limit:
            return False
        self.active += 1
        return True

    def release(self) -> None:
        self.active = max(self.active - 1, 0)


def format_sse(data: str, *, event_id: str | None = None, event: str | None = None) -> str:
    lines = []
    if event_id:
        lines.append(f"id: {event_id}")
    if event:
        lines.append(f"event: {event}")
    # Multi-line data must be split into several data: fields (ours is single-line JSON).
    lines.extend(f"data: {part}" for part in data.splitlines() or [""])
    return "\n".join(lines) + "\n\n"


def valid_last_id(raw: str | None) -> str | None:
    return raw if raw and _STREAM_ID.match(raw) else None


async def resolve_start(redis: Redis, last_id: str | None) -> str:
    """Replay after ``last_id`` if given; otherwise start after the newest existing entry."""
    if last_id:
        return last_id
    newest = await redis.xrevrange(EVENTS_KEY, count=1)
    return newest[0][0] if newest else "0-0"


async def event_stream(
    redis: Redis,
    start_id: str,
    *,
    heartbeat_seconds: float,
    is_disconnected: Callable[[], Awaitable[bool]],
    batch: int = 100,
) -> AsyncIterator[str]:
    yield f"retry: {RETRY_MS}\n\n"
    last_id = start_id
    block_ms = int(heartbeat_seconds * 1000)
    while True:
        if await is_disconnected():
            return
        resp = await redis.xread({EVENTS_KEY: last_id}, count=batch, block=block_ms)
        if not resp:
            yield ": heartbeat\n\n"
            continue
        for _stream, entries in resp:
            for entry_id, fields in entries:
                last_id = entry_id
                data = (fields or {}).get("e")
                if not data:
                    continue
                event = _event_name(data)
                yield format_sse(data, event_id=entry_id, event=event)


def _event_name(data: str) -> str | None:
    try:
        name = json.loads(data).get("event")
    except (json.JSONDecodeError, AttributeError):
        return None
    return name if isinstance(name, str) and _EVENT_NAME.match(name) else None


@router.get("/stream")
async def stream_events(request: Request) -> StreamingResponse:
    c = get_container(request)
    slots: StreamSlots = c.sse_slots
    if not slots.try_acquire():
        raise TooManyStreamsError(f"At most {slots.limit} concurrent event streams are allowed")
    try:
        last_id = valid_last_id(request.headers.get("last-event-id") or request.query_params.get("last_event_id"))
        start = await resolve_start(c.blocking_redis, last_id)
    except BaseException:
        slots.release()
        raise

    async def body() -> AsyncIterator[str]:
        try:
            async for chunk in event_stream(
                c.blocking_redis,
                start,
                heartbeat_seconds=c.settings.events_heartbeat_seconds,
                is_disconnected=request.is_disconnected,
            ):
                yield chunk
        except (RedisError, OSError) as exc:
            logger.warning("sse_stream_error", extra={"error_type": type(exc).__name__})
            yield 'event: error\ndata: {"error":"event source unavailable"}\n\n'
        except asyncio.CancelledError:
            logger.info("sse_client_disconnected")
            raise
        finally:
            slots.release()

    return StreamingResponse(
        body(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache, no-transform", "X-Accel-Buffering": "no", "Connection": "keep-alive"},
    )
