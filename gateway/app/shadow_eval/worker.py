"""Shadow-Eval worker: consumer tasks, retry promotion, crash recovery, retention.

Concurrency is bounded by the number of consumer tasks (``SHADOW_EVAL_MAX_CONCURRENCY``); each
handles one job at a time. Failed judge calls are retried with exponential backoff and full
jitter, up to ``max_attempts``; then the job is dead-lettered and a ``failed`` evaluation row is
stored. Shutdown stops reading, lets in-flight jobs finish (bounded), then cancels. Anything
unfinished stays pending in Redis and is reclaimed on the next start.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import random
import socket
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

from redis.asyncio import Redis
from redis.exceptions import RedisError

from app.shadow_eval.evaluator import Evaluator, JobOutcome
from app.shadow_eval.heartbeat import HEARTBEAT_INTERVAL_SECONDS, clear_heartbeat, write_heartbeat
from app.shadow_eval.queue import EvalQueue, QueuedJob
from app.shadow_eval.repository import EvaluationRepository
from app.shadow_eval.runtime import ShadowEvalConfigStore

logger = logging.getLogger("gateway.shadow_eval.worker")


def backoff_delay(attempt: int, base: float, cap: float, rng: random.Random | None = None) -> float:
    """Full-jitter exponential backoff for retry number ``attempt`` (1-based)."""
    ceiling = min(cap, base * (2 ** (attempt - 1)))
    return (rng or random).uniform(0, ceiling)


class ShadowEvalWorker:
    def __init__(
        self,
        *,
        queue: EvalQueue,
        evaluator: Evaluator,
        config_store: ShadowEvalConfigStore,
        repository: EvaluationRepository,
        concurrency: int,
        max_attempts: int,
        retry_base_delay: float,
        retry_max_delay: float,
        visibility_timeout_seconds: int,
        retention_days: int,
        block_ms: int = 1000,
        maintenance_interval: float = 1.0,
        shutdown_timeout: float = 15.0,
        clock: Callable[[], float] = time.time,
        heartbeat_redis: Redis | None = None,
        heartbeat_interval: float = HEARTBEAT_INTERVAL_SECONDS,
    ) -> None:
        self._queue = queue
        self._heartbeat_redis = heartbeat_redis
        self._heartbeat_interval = heartbeat_interval
        self._last_heartbeat = 0.0
        self.evaluator = evaluator
        self._config = config_store
        self._repo = repository
        self.concurrency = concurrency
        self.max_attempts = max_attempts
        self._retry_base = retry_base_delay
        self._retry_max = retry_max_delay
        self._visibility_ms = visibility_timeout_seconds * 1000
        self._retention_days = retention_days
        self._block_ms = block_ms
        self._maintenance_interval = maintenance_interval
        self._shutdown_timeout = shutdown_timeout
        self._clock = clock
        self._name = f"{socket.gethostname()}-{random.randrange(16**6):06x}"
        self._tasks: list[asyncio.Task[None]] = []
        self._stopping = asyncio.Event()
        self._busy = 0
        self._last_purge = 0.0

    # ------------------------------------------------------------------ lifecycle
    async def start(self) -> None:
        if self._tasks:
            return
        await self._queue.ensure_group()
        for i in range(self.concurrency):
            self._tasks.append(asyncio.create_task(self._consume(f"{self._name}-{i}"), name=f"shadow-eval-{i}"))
        self._tasks.append(asyncio.create_task(self._maintenance(), name="shadow-eval-maintenance"))
        with contextlib.suppress(RedisError, OSError):
            await self._heartbeat_if_due()
        logger.info("shadow_eval_worker_started", extra={"concurrency": self.concurrency})

    async def stop(self) -> None:
        self._stopping.set()
        if not self._tasks:
            return
        _done, pending = await asyncio.wait(self._tasks, timeout=self._shutdown_timeout)
        for task in pending:
            task.cancel()
        for task in pending:
            with contextlib.suppress(asyncio.CancelledError):
                await task
        self._tasks.clear()
        if self._heartbeat_redis is not None:
            with contextlib.suppress(RedisError, OSError):
                await clear_heartbeat(self._heartbeat_redis, self._name)
        logger.info("shadow_eval_worker_stopped", extra={"cancelled": len(pending)})

    @property
    def running(self) -> bool:
        return bool(self._tasks) and not self._stopping.is_set()

    @property
    def name(self) -> str:
        return self._name

    def stats(self) -> dict[str, Any]:
        return {
            "running": self.running,
            "judge_model": self.evaluator.judge.model_id,
            "concurrency": self.concurrency,
            "busy": self._busy,
            "max_attempts": self.max_attempts,
            "paused": self._config.cached().paused,
            **self.evaluator.metrics.snapshot(),
        }

    # ------------------------------------------------------------------ loops
    async def _consume(self, consumer: str) -> None:
        while not self._stopping.is_set():
            try:
                runtime = await self._config.get()
                if runtime.paused:
                    await self._sleep(1.0)
                    continue
                jobs = await self._queue.read(consumer, count=1, block_ms=self._block_ms)
                for q in jobs:
                    await self.handle(q)
            except (RedisError, OSError) as exc:
                logger.warning("shadow_eval_consumer_error", extra={"error_type": type(exc).__name__})
                await self._sleep(1.0)

    async def _maintenance(self) -> None:
        consumer = f"{self._name}-recovery"
        while not self._stopping.is_set():
            try:
                await self.run_maintenance(consumer)
                await self._heartbeat_if_due()
            except (RedisError, OSError) as exc:
                logger.warning("shadow_eval_maintenance_error", extra={"error_type": type(exc).__name__})
            await self._sleep(self._maintenance_interval)

    async def run_maintenance(self, consumer: str = "recovery") -> None:
        await self._queue.promote_due(self._clock())
        if not self._config.cached().paused:
            for q in await self._queue.claim_stale(consumer, min_idle_ms=self._visibility_ms):
                await self.handle(q)
        await self._purge_if_due()

    async def _heartbeat_if_due(self) -> None:
        if self._heartbeat_redis is None:
            return
        now = time.time()
        if now - self._last_heartbeat < self._heartbeat_interval:
            return
        await write_heartbeat(self._heartbeat_redis, self._name, self.stats(), now=now)
        self._last_heartbeat = now

    async def _sleep(self, seconds: float) -> None:
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(self._stopping.wait(), timeout=seconds)

    # ------------------------------------------------------------------ one job
    async def handle(self, q: QueuedJob) -> JobOutcome:
        if q.job is None:
            await self._queue.dead_letter(q.entry_id, q.raw, "corrupt_job")
            return JobOutcome.DONE
        job = q.job
        # A job redelivered too often (e.g. it crashes the worker) is not retried forever.
        if q.deliveries > self.max_attempts + 1:
            await self._fail_permanently(q, "redelivery_limit")
            return JobOutcome.DONE
        self._busy += 1
        try:
            result = await self.evaluator.process(job)
        finally:
            self._busy -= 1
        if result.outcome is JobOutcome.DONE:
            await self._queue.ack(q.entry_id)
            await self._queue.incr("completed")
        elif result.outcome is JobOutcome.RETRY:
            error = result.error_type or "judge_error"
            if job.attempt >= self.max_attempts:
                await self._fail_permanently(q, error)
            else:
                delay = backoff_delay(job.attempt, self._retry_base, self._retry_max)
                await self._queue.schedule_retry(q.entry_id, job.next_attempt(error), self._clock() + delay)
                logger.info(
                    "shadow_eval_retry_scheduled",
                    extra={"request_id": job.request_id, "attempt": job.attempt, "delay_s": round(delay, 2)},
                )
        # JobOutcome.KEEP: not acknowledged → stays pending → reclaimed after the visibility timeout.
        return result.outcome

    async def _fail_permanently(self, q: QueuedJob, error_type: str) -> None:
        assert q.job is not None
        if not await self.evaluator.record_permanent_failure(q.job, error_type):
            return  # keep pending; a later redelivery retries the bookkeeping
        await self._queue.dead_letter(q.entry_id, q.raw, error_type)
        await self._queue.incr("failed")
        logger.error(
            "shadow_eval_dead_lettered",
            extra={"request_id": q.job.request_id, "attempt": q.job.attempt, "error_code": error_type},
        )

    async def _purge_if_due(self) -> None:
        if self._retention_days <= 0 or self._clock() - self._last_purge < 3600:
            return
        self._last_purge = self._clock()
        cutoff = datetime.now(UTC) - timedelta(days=self._retention_days)
        try:
            removed = await self._repo.purge_older_than(cutoff)
        except Exception as exc:
            logger.error("shadow_eval_purge_failed", extra={"error_type": type(exc).__name__})
            return
        if removed:
            logger.info("shadow_eval_purged", extra={"removed": removed, "retention_days": self._retention_days})
