"""Live events: whitelisting, Redis Stream publishing, SSE formatting, replay, heartbeat, disconnect."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator

import pytest
from redis.asyncio import Redis

from app.api.events import StreamSlots, event_stream, format_sse, resolve_start, valid_last_id
from app.services.event_publisher import EVENTS_KEY, EventPublisher, EventType, build_event, encode_event


# ----------------------------------------------------------------------------- pure
def test_events_are_whitelisted_and_scalar() -> None:
    ev = build_event(
        EventType.INFERENCE_COMPLETED,
        {
            "request_id": "r1",
            "model": "m",
            "latency_ms": 12.3456789123,
            "prompt": "SECRET USER PROMPT",
            "messages": [{"content": "secret"}],
            "candidate_response": "secret answer",
            "api_key": "nvapi-xyz",
        },
    )
    assert ev["event"] == "inference_completed" and ev["request_id"] == "r1" and "timestamp" in ev
    data = json.dumps(ev)
    for leaked in ("SECRET", "secret", "nvapi", "messages", 'prompt"', "candidate_response"):
        assert leaked not in data


def test_event_strings_and_size_are_bounded() -> None:
    ev = build_event(EventType.FALLBACK_TRIGGERED, {"reason": "x" * 10_000})
    assert len(ev["reason"]) == 300
    assert encode_event({"event": "x", "blob": "y" * 10_000}) is None


def test_every_event_type_has_a_whitelist() -> None:
    for et in EventType:
        assert build_event(et, {})["event"] == et.value


def test_sse_formatting() -> None:
    assert format_sse('{"a":1}', event_id="1-0", event="inference_completed") == (
        'id: 1-0\nevent: inference_completed\ndata: {"a":1}\n\n'
    )
    assert format_sse("line1\nline2") == "data: line1\ndata: line2\n\n"


def test_last_event_id_validation_and_slots() -> None:
    assert valid_last_id("1700000000000-3") == "1700000000000-3"
    for bad in (None, "", "$", "abc", "1-2-3", "1700000000000-3; DROP"):
        assert valid_last_id(bad) is None
    slots = StreamSlots(2)
    assert slots.try_acquire() and slots.try_acquire() and not slots.try_acquire()
    slots.release()
    assert slots.try_acquire()


# ----------------------------------------------------------------------------- redis-backed
async def _never() -> bool:
    return False


async def take(gen: AsyncIterator[str], n: int) -> list[str]:
    out = []
    async for chunk in gen:
        out.append(chunk)
        if len(out) == n:
            break
    return out


@pytest.mark.redis
async def test_publisher_writes_to_capped_stream(redis: Redis) -> None:
    pub = EventPublisher(redis, maxlen=100, queue_size=10)
    await pub.start()
    assert pub.publish(EventType.CHAOS_INJECTED, model="m", failure_type="429", enabled=True)
    await pub.stop()
    [(_, fields)] = await redis.xrange(EVENTS_KEY)
    assert json.loads(fields["e"])["failure_type"] == "429"
    assert pub.stats()["published"] == 1


@pytest.mark.redis
async def test_publisher_queue_is_bounded(redis: Redis) -> None:
    pub = EventPublisher(redis, queue_size=2)
    results = [pub.publish(EventType.CHAOS_INJECTED, model="m") for _ in range(5)]
    assert results == [True, True, False, False, False] and pub.dropped == 3
    await pub.flush()
    assert await redis.xlen(EVENTS_KEY) == 2


@pytest.mark.redis
async def test_stream_delivers_new_events_with_ids(redis: Redis) -> None:
    start = await resolve_start(redis, None)
    await redis.xadd(EVENTS_KEY, {"e": json.dumps({"event": "inference_completed", "request_id": "a"})})
    gen = event_stream(redis, start, heartbeat_seconds=1, is_disconnected=_never)
    retry, msg = await take(gen, 2)
    await gen.aclose()
    assert retry.startswith("retry: ")
    assert msg.startswith("id: ") and "event: inference_completed" in msg and '"request_id": "a"' in msg


@pytest.mark.redis
async def test_reconnect_replays_missed_events(redis: Redis) -> None:
    ids = [await redis.xadd(EVENTS_KEY, {"e": json.dumps({"event": "chaos_injected", "n": i})}) for i in range(3)]
    # Client saw the first event, disconnected, and reconnects with Last-Event-ID.
    gen = event_stream(redis, await resolve_start(redis, ids[0]), heartbeat_seconds=1, is_disconnected=_never)
    chunks = await take(gen, 3)
    await gen.aclose()
    assert f"id: {ids[1]}" in chunks[1] and f"id: {ids[2]}" in chunks[2]
    # Without Last-Event-ID only new events are delivered (no replay of old history).
    assert await resolve_start(redis, None) == ids[-1]


@pytest.mark.redis
async def test_heartbeat_when_idle(redis: Redis) -> None:
    gen = event_stream(redis, await resolve_start(redis, None), heartbeat_seconds=0.1, is_disconnected=_never)
    chunks = await take(gen, 2)
    await gen.aclose()
    assert chunks[1] == ": heartbeat\n\n"


@pytest.mark.redis
async def test_disconnected_client_ends_stream(redis: Redis) -> None:
    calls = 0

    async def disconnect_after_first() -> bool:
        nonlocal calls
        calls += 1
        return calls > 1

    gen = event_stream(redis, "0-0", heartbeat_seconds=0.05, is_disconnected=disconnect_after_first)
    chunks = [c async for c in gen]  # terminates on its own
    assert chunks[0].startswith("retry:") and len(chunks) <= 2
