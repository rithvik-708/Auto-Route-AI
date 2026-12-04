"""Processes one evaluation job: judge → validate → persist → adapt → publish.

Outcome contract with the worker:
  * ``JobOutcome.DONE``   – result durably stored; the queue entry may be acknowledged.
  * ``JobOutcome.RETRY``  – transient judge failure; reschedule with backoff (or dead-letter).
  * ``JobOutcome.KEEP``   – persistence failed; leave the entry pending so recovery redelivers it.
"""

from __future__ import annotations

import logging
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum

from sqlalchemy.exc import SQLAlchemyError

from app.core.exceptions import ProviderError
from app.services.event_publisher import EventPublisher, EventType
from app.shadow_eval.adaptation import ThresholdController
from app.shadow_eval.judge import Judge, JudgeError
from app.shadow_eval.repository import EvaluationRepository
from app.shadow_eval.schemas import EvalJob, EvaluationRecord, EvaluationStatus

logger = logging.getLogger("gateway.shadow_eval.evaluator")


class JobOutcome(StrEnum):
    DONE = "done"
    RETRY = "retry"
    KEEP = "keep"


@dataclass(slots=True)
class ProcessResult:
    outcome: JobOutcome
    error_type: str | None = None


class EvalMetrics:
    """Rolling in-process measurements (exposed on /admin/evaluations/queue)."""

    def __init__(self, size: int = 500) -> None:
        self.queue_wait_ms: deque[float] = deque(maxlen=size)
        self.judge_latency_ms: deque[float] = deque(maxlen=size)
        self.processing_ms: deque[float] = deque(maxlen=size)
        self.adjustment_ms: deque[float] = deque(maxlen=size)
        self.completed = 0
        self.failed_attempts = 0
        self.persist_errors = 0

    @staticmethod
    def _summary(values: deque[float]) -> dict[str, float | int | None]:
        if not values:
            return {"count": 0, "avg": None, "p50": None, "p95": None}
        ordered = sorted(values)
        n = len(ordered)
        return {
            "count": n,
            "avg": round(sum(ordered) / n, 2),
            "p50": round(ordered[int(0.5 * (n - 1))], 2),
            "p95": round(ordered[int(0.95 * (n - 1))], 2),
        }

    def snapshot(self) -> dict[str, object]:
        attempts = self.completed + self.failed_attempts
        return {
            "completed": self.completed,
            "failed_attempts": self.failed_attempts,
            "persist_errors": self.persist_errors,
            "success_rate": round(self.completed / attempts, 4) if attempts else None,
            "queue_wait_ms": self._summary(self.queue_wait_ms),
            "judge_latency_ms": self._summary(self.judge_latency_ms),
            "processing_ms": self._summary(self.processing_ms),
            "threshold_adjustment_ms": self._summary(self.adjustment_ms),
        }


class Evaluator:
    def __init__(
        self,
        *,
        judge: Judge,
        repository: EvaluationRepository,
        controller: ThresholdController | None,
        publisher: EventPublisher | None,
        store_payloads: bool,
        metrics: EvalMetrics | None = None,
        clock: Callable[[], float] = time.perf_counter,
    ) -> None:
        self.judge = judge
        self._repo = repository
        self._controller = controller
        self._publisher = publisher
        self._store_payloads = store_payloads
        self.metrics = metrics or EvalMetrics()
        self._clock = clock

    @staticmethod
    def queue_wait_ms(job: EvalJob) -> float:
        return max((datetime.now(UTC) - job.sampled_at).total_seconds() * 1000, 0.0)

    async def process(self, job: EvalJob) -> ProcessResult:
        started = self._clock()
        wait_ms = self.queue_wait_ms(job)
        try:
            result = await self.judge.evaluate(job)
        except (JudgeError, ProviderError) as exc:
            self.metrics.failed_attempts += 1
            logger.warning(
                "shadow_eval_judge_failed",
                extra={"request_id": job.request_id, "attempt": job.attempt, "error_code": exc.code},
            )
            return ProcessResult(JobOutcome.RETRY, exc.code)

        record = EvaluationRecord.from_verdict(
            job,
            result.verdict,
            judge_model=self.judge.model_id,
            latency_ms=result.latency_ms,
            queue_wait_ms=wait_ms,
            store_payloads=self._store_payloads,
            judge_input_tokens=result.input_tokens,
            judge_output_tokens=result.output_tokens,
            judge_cost=result.cost,
        )
        if not await self._persist(record):
            return ProcessResult(JobOutcome.KEEP, "persist_failed")
        self.metrics.completed += 1
        self.metrics.queue_wait_ms.append(wait_ms)
        self.metrics.judge_latency_ms.append(result.latency_ms)
        self.metrics.processing_ms.append((self._clock() - started) * 1000)
        logger.info(
            "shadow_eval_completed",
            extra={
                "request_id": job.request_id,
                "score": result.verdict.score,
                "judge_latency_ms": round(result.latency_ms, 1),
            },
        )
        self._publish_completed(job, EvaluationStatus.COMPLETED, score=result.verdict.score, latency=result.latency_ms)
        await self._adapt()
        return ProcessResult(JobOutcome.DONE)

    async def record_permanent_failure(self, job: EvalJob, error_type: str) -> bool:
        record = EvaluationRecord.failure(
            job, judge_model=self.judge.model_id, error_type=error_type, queue_wait_ms=self.queue_wait_ms(job)
        )
        if not await self._persist(record):
            return False
        self._publish_completed(job, EvaluationStatus.FAILED, error_type=error_type)
        return True

    async def _persist(self, record: EvaluationRecord) -> bool:
        try:
            await self._repo.save_evaluation(record)
            return True
        except (SQLAlchemyError, OSError) as exc:
            self.metrics.persist_errors += 1
            logger.error(
                "shadow_eval_persist_failed",
                extra={"request_id": record.request_id, "error_type": type(exc).__name__},
            )
            return False

    async def _adapt(self) -> None:
        if self._controller is None:
            return
        t0 = self._clock()
        try:
            outcome = await self._controller.maybe_adjust()
        except Exception as exc:  # controller failure must never fail the evaluation
            logger.error("threshold_controller_failed", extra={"error_type": type(exc).__name__})
            return
        if outcome.applied:
            self.metrics.adjustment_ms.append((self._clock() - t0) * 1000)

    def _publish_completed(
        self,
        job: EvalJob,
        status: EvaluationStatus,
        *,
        score: int | None = None,
        latency: float | None = None,
        error_type: str | None = None,
    ) -> None:
        if self._publisher is None:
            return
        self._publisher.publish(
            EventType.SHADOW_EVAL_COMPLETED,
            request_id=job.request_id,
            model=job.candidate_model,
            judge_model=self.judge.model_id,
            status=status.value,
            score=score,
            latency_ms=None if latency is None else round(latency, 1),
            error_type=error_type,
            attempt=job.attempt,
        )
