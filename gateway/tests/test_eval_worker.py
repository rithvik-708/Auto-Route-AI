"""Shadow-Eval worker + evaluator against real Redis, a scripted judge and in-memory storage."""

from __future__ import annotations

import asyncio
import json
import uuid
from datetime import UTC, datetime
from typing import Any

import pytest
from redis.asyncio import Redis

from app.core.exceptions import ProviderUnavailableError, RateLimitedError
from app.resilience.redis_store import ThresholdStore
from app.shadow_eval.adaptation import ControllerConfig, ThresholdController
from app.shadow_eval.evaluator import Evaluator, JobOutcome
from app.shadow_eval.judge import Judge
from app.shadow_eval.queue import DEAD_KEY, JOBS_KEY, RETRY_KEY, EvalQueue
from app.shadow_eval.repository import MemoryEvaluationRepository
from app.shadow_eval.runtime import ShadowEvalConfigStore
from app.shadow_eval.schemas import EvalJob, EvaluationStatus
from app.shadow_eval.worker import ShadowEvalWorker, backoff_delay
from tests.conftest import make_settings
from tests.test_judge import VALID, ScriptedJudgeProvider

pytestmark = pytest.mark.redis


def job(**kw: Any) -> EvalJob:
    base: dict[str, Any] = {
        "request_id": str(uuid.uuid4()),
        "prompt": "[user]\nExplain TCP.",
        "candidate_response": "TCP is a reliable transport protocol.",
        "candidate_model": "test/fast",
        "candidate_tier": "fast",
        "complexity_score": 0.2,
        "sampled_at": datetime.now(UTC),
    }
    base.update(kw)
    return EvalJob(**base)


class Rig:
    def __init__(self, redis: Redis, outputs: list[Any], *, max_attempts: int = 3, store_payloads: bool = False):
        self.redis = redis
        self.settings = make_settings(shadow_eval_enabled=True)
        self.provider = ScriptedJudgeProvider(outputs)
        self.repo = MemoryEvaluationRepository()
        self.queue = EvalQueue(redis, max_size=100)
        self.thresholds = ThresholdStore(redis, 0.55)
        self.controller = ThresholdController(
            redis=redis,
            store=self.thresholds,
            repository=self.repo,
            config=ControllerConfig(min_evaluations=3, cooldown_seconds=0),
            tiers=frozenset({"fast"}),
        )
        self.evaluator = Evaluator(
            judge=Judge(self.provider, max_tokens=256, timeout_seconds=1, malformed_retries=0),
            repository=self.repo,
            controller=self.controller,
            publisher=None,
            store_payloads=store_payloads,
        )
        self.config_store = ShadowEvalConfigStore(redis, self.settings, ttl=0)
        self.worker = ShadowEvalWorker(
            queue=self.queue,
            evaluator=self.evaluator,
            config_store=self.config_store,
            repository=self.repo,
            concurrency=2,
            max_attempts=max_attempts,
            retry_base_delay=0.0,
            retry_max_delay=0.0,
            visibility_timeout_seconds=60,
            retention_days=0,
            block_ms=50,
            maintenance_interval=0.05,
        )

    async def submit(self, **kw: Any) -> EvalJob:
        await self.queue.ensure_group()
        j = job(**kw)
        await self.queue.enqueue(j)
        return j

    async def process_next(self) -> JobOutcome:
        [q] = await self.queue.read("test", block_ms=200)
        return await self.worker.handle(q)


async def test_successful_evaluation_is_persisted_then_acked(redis: Redis) -> None:
    rig = Rig(redis, [json.dumps(VALID)])
    j = await rig.submit()
    assert await rig.process_next() is JobOutcome.DONE
    [(_, rec)] = rig.repo.evaluations
    assert rec.request_id == j.request_id and rec.overall_score == 4 and rec.correctness_score == 5
    assert rec.evaluation_status is EvaluationStatus.COMPLETED and rec.judge_model == "test/frontier"
    assert rec.prompt_text is None and rec.candidate_text is None  # payload storage off by default
    assert rec.queue_wait_ms is not None and rec.evaluation_latency_ms is not None
    assert rec.judge_input_tokens == 10 and rec.judge_output_tokens == 10 and rec.judge_cost is not None
    assert await redis.xlen(JOBS_KEY) == 0
    assert rig.evaluator.metrics.completed == 1


async def test_payloads_stored_only_when_enabled(redis: Redis) -> None:
    rig = Rig(redis, [json.dumps(VALID)], store_payloads=True)
    await rig.submit()
    await rig.process_next()
    rec = rig.repo.evaluations[0][1]
    assert rec.prompt_text and rec.candidate_text


@pytest.mark.parametrize(
    "failure",
    ["not json", RateLimitedError("busy", model="test/frontier"), ProviderUnavailableError("down")],
)
async def test_failed_judge_call_is_retried_not_lost(redis: Redis, failure: Any) -> None:
    rig = Rig(redis, [failure, json.dumps(VALID)])
    await rig.submit()
    assert await rig.process_next() is JobOutcome.RETRY
    assert rig.repo.evaluations == [] and await redis.zcard(RETRY_KEY) == 1
    await rig.queue.promote_due()
    assert await rig.process_next() is JobOutcome.DONE
    rec = rig.repo.evaluations[0][1]
    assert rec.attempts == 2 and rec.overall_score == 4


async def test_judge_timeout_is_retried(redis: Redis) -> None:
    rig = Rig(redis, [json.dumps(VALID)])
    rig.provider.delay = 2.0  # judge timeout is 1 s
    await rig.submit()
    assert await rig.process_next() is JobOutcome.RETRY
    assert (await redis.zrange(RETRY_KEY, 0, -1))[0].find("judge_timeout") != -1


async def test_permanent_failure_reaches_dead_letter(redis: Redis) -> None:
    rig = Rig(redis, ["garbage"], max_attempts=2)
    j = await rig.submit()
    assert await rig.process_next() is JobOutcome.RETRY
    await rig.queue.promote_due()
    assert await rig.process_next() is JobOutcome.RETRY  # attempt 2 == max → dead-letter
    assert await redis.xlen(DEAD_KEY) == 1 and await redis.zcard(RETRY_KEY) == 0
    [(_, rec)] = rig.repo.evaluations
    assert rec.request_id == j.request_id and rec.evaluation_status is EvaluationStatus.FAILED
    assert rec.error_type == "judge_malformed_output" and rec.overall_score is None
    assert len(rig.provider.payloads) == 2


async def test_persistence_failure_keeps_job_pending_for_redelivery(redis: Redis) -> None:
    rig = Rig(redis, [json.dumps(VALID)])
    rig.repo.fail_saves = 1
    await rig.submit()
    assert await rig.process_next() is JobOutcome.KEEP
    assert rig.repo.evaluations == []
    [again] = await rig.queue.claim_stale("rescuer", min_idle_ms=0)
    assert await rig.worker.handle(again) is JobOutcome.DONE
    assert len(rig.repo.evaluations) == 1 and await redis.xlen(JOBS_KEY) == 0


async def test_corrupt_job_is_dead_lettered(redis: Redis) -> None:
    rig = Rig(redis, [json.dumps(VALID)])
    await rig.queue.ensure_group()
    await redis.xadd(JOBS_KEY, {"job": "{broken"})
    await rig.process_next()
    assert await redis.xlen(DEAD_KEY) == 1 and rig.provider.payloads == []


async def test_evaluations_drive_threshold_adaptation(redis: Redis) -> None:
    low = dict(VALID, score=2)
    rig = Rig(redis, [json.dumps(low)])
    await rig.thresholds.seed()
    for _ in range(3):
        await rig.submit()
        await rig.process_next()
    assert await rig.thresholds.get() == pytest.approx(0.45)
    assert rig.repo.changes[0].source == "adaptive"


async def test_worker_runs_concurrently_and_stops_gracefully(redis: Redis) -> None:
    rig = Rig(redis, [json.dumps(VALID)])
    rig.provider.delay = 0.2
    await rig.worker.start()
    for _ in range(4):
        await rig.submit()
    for _ in range(100):
        if len(rig.repo.evaluations) == 4:
            break
        await asyncio.sleep(0.05)
    assert len(rig.repo.evaluations) == 4
    assert rig.worker.stats()["running"] is True
    await rig.worker.stop()
    assert rig.worker.running is False


async def test_paused_worker_does_not_consume(redis: Redis) -> None:
    rig = Rig(redis, [json.dumps(VALID)])
    await rig.config_store.update(paused=True)
    await rig.worker.start()
    await rig.submit()
    await asyncio.sleep(0.3)
    assert rig.repo.evaluations == []
    await rig.config_store.update(paused=False)
    for _ in range(60):
        if rig.repo.evaluations:
            break
        await asyncio.sleep(0.05)
    await rig.worker.stop()
    assert len(rig.repo.evaluations) == 1


def test_backoff_is_bounded_with_jitter() -> None:
    delays = [backoff_delay(a, 2.0, 30.0) for a in range(1, 10) for _ in range(50)]
    assert all(0 <= d <= 30.0 for d in delays)
    assert max(backoff_delay(1, 2.0, 30.0) for _ in range(200)) <= 2.0
    assert len({round(backoff_delay(3, 2.0, 30.0), 6) for _ in range(20)}) > 1  # jittered
