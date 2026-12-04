"""Redis Streams evaluation queue: dedup, bounds, ack, retry, dead-letter, crash recovery."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

import pytest
from redis.asyncio import Redis

from app.shadow_eval.queue import DEAD_KEY, GROUP, JOBS_KEY, RETRY_KEY, EnqueueResult, EvalQueue
from app.shadow_eval.schemas import EvalJob

pytestmark = pytest.mark.redis


def job(request_id: str | None = None) -> EvalJob:
    return EvalJob(
        request_id=request_id or str(uuid.uuid4()),
        prompt="[user]\nWhat is DNS?",
        candidate_response="A naming system.",
        candidate_model="test/fast",
        candidate_tier="fast",
        complexity_score=0.1,
        sampled_at=datetime.now(UTC),
    )


@pytest.fixture
async def queue(redis: Redis) -> EvalQueue:
    q = EvalQueue(redis, max_size=5)
    await q.ensure_group()
    await q.ensure_group()  # idempotent
    return q


async def test_enqueue_read_ack(queue: EvalQueue, redis: Redis) -> None:
    j = job()
    result, entry_id = await queue.enqueue(j)
    assert result is EnqueueResult.QUEUED and entry_id
    [got] = await queue.read("c1", block_ms=100)
    assert got.job == j and got.entry_id == entry_id
    assert (await queue.stats())["in_flight"] == 1
    await queue.ack(got.entry_id)
    stats = await queue.stats()
    assert stats["queued"] == 0 and stats["in_flight"] == 0 and await redis.xlen(JOBS_KEY) == 0


async def test_duplicate_jobs_are_prevented(queue: EvalQueue) -> None:
    rid = str(uuid.uuid4())
    assert (await queue.enqueue(job(rid)))[0] is EnqueueResult.QUEUED
    assert (await queue.enqueue(job(rid)))[0] is EnqueueResult.DUPLICATE
    stats = await queue.stats()
    assert stats["queued"] == 1 and stats["counters"]["enqueue_duplicate"] == 1


async def test_queue_is_bounded(queue: EvalQueue) -> None:
    for _ in range(5):
        assert (await queue.enqueue(job()))[0] is EnqueueResult.QUEUED
    rid = str(uuid.uuid4())
    assert (await queue.enqueue(job(rid)))[0] is EnqueueResult.QUEUE_FULL
    # A rejected job releases its dedup key, so it can be retried once there is room.
    [got] = await queue.read("c1", block_ms=100)
    await queue.ack(got.entry_id)
    assert (await queue.enqueue(job(rid)))[0] is EnqueueResult.QUEUED


async def test_retry_is_scheduled_then_promoted(queue: EvalQueue, redis: Redis) -> None:
    await queue.enqueue(job())
    [got] = await queue.read("c1", block_ms=100)
    assert got.job is not None
    await queue.schedule_retry(got.entry_id, got.job.next_attempt("judge_timeout"), due=1000.0)
    assert await redis.zcard(RETRY_KEY) == 1 and await redis.xlen(JOBS_KEY) == 0
    assert await queue.promote_due(now=999.0) == 0
    assert await queue.promote_due(now=1001.0) == 1
    [again] = await queue.read("c1", block_ms=100)
    assert again.job is not None and again.job.attempt == 2 and again.job.last_error == "judge_timeout"


async def test_dead_letter(queue: EvalQueue, redis: Redis) -> None:
    await queue.enqueue(job())
    [got] = await queue.read("c1", block_ms=100)
    await queue.dead_letter(got.entry_id, got.raw, "judge_malformed_output")
    assert await redis.xlen(DEAD_KEY) == 1 and await redis.xlen(JOBS_KEY) == 0
    [dead] = await queue.dead_letters()
    assert dead["error_type"] == "judge_malformed_output" and "prompt" not in dead


async def test_pending_jobs_are_recovered_after_consumer_crash(queue: EvalQueue) -> None:
    await queue.enqueue(job())
    [lost] = await queue.read("crashed-consumer", block_ms=100)  # read, never acked
    assert await queue.read("c2", block_ms=50) == []  # not redelivered to new readers
    [recovered] = await queue.claim_stale("rescuer", min_idle_ms=0)
    assert recovered.entry_id == lost.entry_id and recovered.deliveries == 2


async def test_corrupt_entries_are_flagged(queue: EvalQueue, redis: Redis) -> None:
    await redis.xadd(JOBS_KEY, {"job": "{not json"})
    [bad] = await queue.read("c1", block_ms=100)
    assert bad.job is None
    pending = await redis.xpending(JOBS_KEY, GROUP)
    assert pending["pending"] == 1
