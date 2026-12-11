"""Hands finished responses to the evaluation queue without touching the request path.

``offer`` is synchronous and O(1): it puts the candidate on a bounded in-process queue. A
background task makes the sampling decision, builds the job and enqueues it in Redis, so the
user-facing response never waits on sampling, Redis or the judge.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections import deque
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

from redis.exceptions import RedisError

from app.config import Settings
from app.services.event_publisher import EventPublisher, EventType
from app.shadow_eval.queue import EnqueueResult, EvalQueue
from app.shadow_eval.rubric import render_conversation, truncate_answer
from app.shadow_eval.runtime import ShadowEvalConfigStore
from app.shadow_eval.sampler import decide, would_sample
from app.shadow_eval.schemas import Candidate, EvalJob

logger = logging.getLogger("gateway.shadow_eval.dispatcher")


class ShadowEvalDispatcher:
    def __init__(
        self,
        *,
        settings: Settings,
        queue: EvalQueue,
        config_store: ShadowEvalConfigStore,
        publisher: EventPublisher | None = None,
        clock: Callable[[], float] = time.perf_counter,
    ) -> None:
        self._settings = settings
        self._queue = queue
        self._config = config_store
        self._publisher = publisher
        self._clock = clock
        self._inbox: asyncio.Queue[Candidate] = asyncio.Queue(maxsize=settings.shadow_eval_dispatch_queue_size)
        self._task: asyncio.Task[None] | None = None
        self._stopping = asyncio.Event()
        self.shutdown_seconds = 5.0
        self.insertion_ms: deque[float] = deque(maxlen=500)
        self.dropped_inbox_full = 0
        self.errors = 0

    # ------------------------------------------------------------------ hot path (sync)
    def wants_capture(self, request_id: str, served_tier: str | None) -> bool:
        """Should the streaming relay buffer this response's text? (cached config, no I/O)"""
        return would_sample(self._config.cached().sampling(self._config.tiers), request_id, served_tier)

    def offer(self, candidate: Candidate) -> None:
        try:
            self._inbox.put_nowait(candidate)
        except asyncio.QueueFull:
            self.dropped_inbox_full += 1
            logger.warning("shadow_eval_inbox_full", extra={"request_id": candidate.request_id})

    # ------------------------------------------------------------------ lifecycle
    async def start(self) -> None:
        await self._queue.ensure_group()
        await self._config.get(force=True)
        if self._task is None:
            self._task = asyncio.create_task(self._run(), name="shadow-eval-dispatcher")

    async def stop(self) -> None:
        self._stopping.set()
        if self._task is None:
            return
        try:
            await asyncio.wait_for(self._task, timeout=self.shutdown_seconds)
        except TimeoutError:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task

    async def drain(self) -> None:
        """Wait until every offered candidate has been processed (tests)."""
        await self._inbox.join()

    async def _run(self) -> None:
        while True:
            if self._stopping.is_set() and self._inbox.empty():
                return
            try:
                candidate = await asyncio.wait_for(self._inbox.get(), timeout=0.25)
            except TimeoutError:
                continue
            try:
                await self.handle(candidate)
            except (RedisError, OSError) as exc:
                self.errors += 1
                logger.warning("shadow_eval_dispatch_failed", extra={"error_type": type(exc).__name__})
            except Exception as exc:
                self.errors += 1
                logger.error("shadow_eval_dispatch_error", extra={"error_type": type(exc).__name__})
            finally:
                self._inbox.task_done()

    # ------------------------------------------------------------------ decision + enqueue
    async def handle(self, c: Candidate) -> EnqueueResult | None:
        runtime = await self._config.get()
        decision = decide(
            runtime.sampling(self._config.tiers),
            request_id=c.request_id,
            served_tier=c.served_tier,
            success=c.success,
            response_text=c.response_text,
            stream_complete=c.stream_complete,
        )
        if not decision.sampled:
            await self._queue.incr(f"skipped_{decision.reason}")
            return None
        await self._queue.incr("sampled")
        s = self._settings
        prompt, prompt_cut = render_conversation(c.messages, s.shadow_eval_max_prompt_chars)
        answer, answer_cut = truncate_answer(c.response_text or "", s.shadow_eval_max_response_chars)
        job = EvalJob(
            request_id=c.request_id,
            prompt=prompt,
            candidate_response=answer,
            candidate_model=c.served_model or "unknown",
            candidate_tier=c.served_tier or "unknown",
            complexity_score=c.complexity_score,
            streaming=c.streaming,
            sampled_at=datetime.now(UTC),
            prompt_truncated=prompt_cut,
            response_truncated=answer_cut,
        )
        result, _ = await self._queue.enqueue(job)
        insertion_ms = (self._clock() - c.finished_at) * 1000
        self.insertion_ms.append(insertion_ms)
        if result is EnqueueResult.QUEUE_FULL:
            logger.warning("shadow_eval_queue_full", extra={"request_id": c.request_id})
        if self._publisher is not None:
            self._publisher.publish(
                EventType.SHADOW_EVAL_QUEUED,
                request_id=c.request_id,
                model=job.candidate_model,
                tier=job.candidate_tier,
                result=result.value,
                insertion_ms=round(insertion_ms, 3),
            )
        return result

    def stats(self) -> dict[str, Any]:
        return {
            "inbox_depth": self._inbox.qsize(),
            "inbox_capacity": self._inbox.maxsize,
            "dropped_inbox_full": self.dropped_inbox_full,
            "errors": self.errors,
        }
