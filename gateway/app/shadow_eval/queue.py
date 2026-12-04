"""Redis Streams evaluation queue with consumer groups, retries and dead-lettering.

Keys:
  * ``gateway:shadow_eval:jobs``        stream of pending jobs (consumer group ``shadow-eval``)
  * ``gateway:shadow_eval:retry``       ZSET of jobs waiting for their backoff (score = due time)
  * ``gateway:shadow_eval:dead``        capped stream of permanently failed jobs
  * ``gateway:shadow_eval:dedup:<id>``  one evaluation job per request ID (24 h)
  * ``gateway:shadow_eval:counters``    hash of sampling/queue counters (shared across instances)

Delivery is at-least-once: a job is acknowledged (and deleted from the stream) only after its
outcome is durably recorded. A consumer that dies leaves the entry pending; ``claim_stale``
hands it to a live consumer after the visibility timeout. Bounding: enqueue refuses new jobs
when ``jobs + retry`` reaches the configured maximum; pending work is never trimmed away.
"""

from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from pydantic import ValidationError
from redis.asyncio import Redis
from redis.exceptions import ResponseError

from app.shadow_eval.schemas import EvalJob

logger = logging.getLogger("gateway.shadow_eval.queue")

PREFIX = "gateway:shadow_eval:"
JOBS_KEY = f"{PREFIX}jobs"
RETRY_KEY = f"{PREFIX}retry"
DEAD_KEY = f"{PREFIX}dead"
DEDUP_PREFIX = f"{PREFIX}dedup:"
COUNTERS_KEY = f"{PREFIX}counters"
GROUP = "shadow-eval"
DEAD_MAXLEN = 1000
DEDUP_TTL_SECONDS = 86_400

# KEYS: dedup, jobs, retry   ARGV: job json, max size, dedup ttl
_ENQUEUE = """
if redis.call('SET', KEYS[1], '1', 'NX', 'EX', ARGV[3]) == false then
  return {'duplicate', ''}
end
local size = redis.call('XLEN', KEYS[2]) + redis.call('ZCARD', KEYS[3])
if size >= tonumber(ARGV[2]) then
  redis.call('DEL', KEYS[1])
  return {'queue_full', ''}
end
local id = redis.call('XADD', KEYS[2], '*', 'job', ARGV[1])
return {'queued', id}
"""

# KEYS: retry, jobs   ARGV: now, limit
_PROMOTE = """
local due = redis.call('ZRANGEBYSCORE', KEYS[1], '-inf', ARGV[1], 'LIMIT', 0, tonumber(ARGV[2]))
for _, member in ipairs(due) do
  redis.call('XADD', KEYS[2], '*', 'job', member)
  redis.call('ZREM', KEYS[1], member)
end
return #due
"""


class EnqueueResult(StrEnum):
    QUEUED = "queued"
    DUPLICATE = "duplicate"
    QUEUE_FULL = "queue_full"


@dataclass(slots=True)
class QueuedJob:
    entry_id: str
    job: EvalJob | None  # None = corrupt entry (dead-lettered by the worker)
    raw: str
    deliveries: int = 1


def _parse(entry_id: str, fields: dict[str, Any]) -> QueuedJob:
    raw = fields.get("job", "")
    try:
        job = EvalJob.model_validate_json(raw)
    except (ValidationError, ValueError):
        logger.error("eval_job_corrupt", extra={"entry_id": entry_id})
        job = None
    return QueuedJob(entry_id, job, raw)


class EvalQueue:
    def __init__(self, redis: Redis, *, max_size: int, blocking_redis: Redis | None = None) -> None:
        self._redis = redis
        # Blocking reads must not share a client whose socket timeout is shorter than the block.
        self._blocking = blocking_redis or redis
        self.max_size = max_size
        self._enqueue = redis.register_script(_ENQUEUE)
        self._promote = redis.register_script(_PROMOTE)

    async def ensure_group(self) -> None:
        try:
            await self._redis.xgroup_create(JOBS_KEY, GROUP, id="0", mkstream=True)
        except ResponseError as exc:
            if "BUSYGROUP" not in str(exc):
                raise

    # ------------------------------------------------------------------ producer
    async def enqueue(self, job: EvalJob) -> tuple[EnqueueResult, str | None]:
        result, entry_id = await self._enqueue(
            keys=[DEDUP_PREFIX + job.request_id, JOBS_KEY, RETRY_KEY],
            args=[job.model_dump_json(), self.max_size, DEDUP_TTL_SECONDS],
        )
        outcome = EnqueueResult(result)
        await self.incr(f"enqueue_{outcome.value}")
        return outcome, (entry_id or None)

    async def incr(self, field: str, amount: int = 1) -> None:
        await self._redis.hincrby(COUNTERS_KEY, field, amount)

    # ------------------------------------------------------------------ consumer
    async def read(self, consumer: str, *, count: int = 1, block_ms: int = 1000) -> list[QueuedJob]:
        resp = await self._blocking.xreadgroup(GROUP, consumer, {JOBS_KEY: ">"}, count=count, block=block_ms)
        jobs: list[QueuedJob] = []
        for _stream, entries in resp or []:
            for entry_id, fields in entries:
                if fields is None:  # entry deleted while pending
                    await self._redis.xack(JOBS_KEY, GROUP, entry_id)
                    continue
                jobs.append(_parse(entry_id, fields))
        return jobs

    async def claim_stale(self, consumer: str, *, min_idle_ms: int, count: int = 10) -> list[QueuedJob]:
        """Take over entries whose consumer stopped responding (crash recovery)."""
        resp = await self._redis.xautoclaim(JOBS_KEY, GROUP, consumer, min_idle_ms, "0-0", count=count)
        claimed = resp[1] if resp else []
        jobs: list[QueuedJob] = []
        for entry_id, fields in claimed:
            if not fields:
                await self._redis.xack(JOBS_KEY, GROUP, entry_id)
                continue
            q = _parse(entry_id, fields)
            pending = await self._redis.xpending_range(JOBS_KEY, GROUP, min=entry_id, max=entry_id, count=1)
            q.deliveries = int(pending[0]["times_delivered"]) if pending else 1
            jobs.append(q)
        if jobs:
            logger.warning("eval_jobs_reclaimed", extra={"count": len(jobs), "consumer": consumer})
        return jobs

    async def ack(self, entry_id: str) -> None:
        pipe = self._redis.pipeline(transaction=True)
        pipe.xack(JOBS_KEY, GROUP, entry_id)
        pipe.xdel(JOBS_KEY, entry_id)
        await pipe.execute()

    async def schedule_retry(self, entry_id: str, job: EvalJob, due: float) -> None:
        """Atomically park the next attempt in the retry ZSET and retire the current entry."""
        pipe = self._redis.pipeline(transaction=True)
        pipe.zadd(RETRY_KEY, {job.model_dump_json(): due})
        pipe.xack(JOBS_KEY, GROUP, entry_id)
        pipe.xdel(JOBS_KEY, entry_id)
        pipe.hincrby(COUNTERS_KEY, "retried", 1)
        await pipe.execute()

    async def dead_letter(self, entry_id: str, raw: str, error_type: str) -> None:
        pipe = self._redis.pipeline(transaction=True)
        pipe.xadd(
            DEAD_KEY,
            {"job": raw, "error_type": error_type[:64], "failed_at": repr(time.time())},
            maxlen=DEAD_MAXLEN,
            approximate=True,
        )
        pipe.xack(JOBS_KEY, GROUP, entry_id)
        pipe.xdel(JOBS_KEY, entry_id)
        pipe.hincrby(COUNTERS_KEY, "dead_lettered", 1)
        await pipe.execute()

    async def promote_due(self, now: float | None = None, limit: int = 100) -> int:
        return int(await self._promote(keys=[RETRY_KEY, JOBS_KEY], args=[repr(now or time.time()), limit]))

    # ------------------------------------------------------------------ monitoring
    async def stats(self) -> dict[str, Any]:
        pipe = self._redis.pipeline(transaction=False)
        pipe.xlen(JOBS_KEY)
        pipe.zcard(RETRY_KEY)
        pipe.xlen(DEAD_KEY)
        pipe.hgetall(COUNTERS_KEY)
        jobs_len, retry_len, dead_len, counters = await pipe.execute()
        try:
            pending = await self._redis.xpending(JOBS_KEY, GROUP)
            in_flight = int(pending.get("pending", 0)) if isinstance(pending, dict) else 0
        except ResponseError:
            in_flight = 0
        return {
            "queued": max(int(jobs_len) - in_flight, 0),
            "in_flight": in_flight,
            "retry_scheduled": int(retry_len),
            "dead_lettered_backlog": int(dead_len),
            "capacity": self.max_size,
            "counters": {k: int(v) for k, v in (counters or {}).items()},
        }

    async def dead_letters(self, count: int = 50) -> list[dict[str, Any]]:
        """Recent dead-lettered jobs (metadata only: never the prompt/answer text)."""
        out: list[dict[str, Any]] = []
        for entry_id, fields in await self._redis.xrevrange(DEAD_KEY, count=count):
            try:
                job = json.loads(fields.get("job", "{}"))
            except json.JSONDecodeError:
                job = {}
            out.append(
                {
                    "entry_id": entry_id,
                    "request_id": job.get("request_id"),
                    "candidate_model": job.get("candidate_model"),
                    "attempt": job.get("attempt"),
                    "error_type": fields.get("error_type"),
                    "failed_at": float(fields.get("failed_at", 0) or 0),
                }
            )
        return out
