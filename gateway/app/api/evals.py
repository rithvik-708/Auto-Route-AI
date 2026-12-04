"""Shadow-Eval endpoints: evaluation history/summary, queue health and runtime configuration.

Scores are AI-judge estimates. Raw prompts and answers are returned only when
SHADOW_EVAL_STORE_PAYLOADS is enabled (and then only on the single-evaluation detail view).
"""

from __future__ import annotations

import uuid
from typing import Any, Literal

from fastapi import APIRouter, Depends, Query, Request

from app.core.exceptions import GatewayError
from app.dependencies import Container, admin_rate_limit, get_analytics, get_container, require_admin
from app.schemas.dashboard import Page, ShadowEvalConfigOut, ShadowEvalConfigUpdate
from app.shadow_eval.heartbeat import live_workers, summarize

router = APIRouter(prefix="/admin", tags=["shadow-eval"], dependencies=[Depends(require_admin)])


class EvaluationNotFoundError(GatewayError):
    http_status = 404
    error_type = "invalid_request_error"
    code = "evaluation_not_found"


class ShadowEvalUnavailableError(GatewayError):
    http_status = 503
    error_type = "service_unavailable"
    code = "shadow_eval_unavailable"


@router.get("/evaluations", response_model=Page)
async def list_evaluations(
    request: Request,
    page: int = Query(1, ge=1, le=10_000),
    page_size: int = Query(25, ge=1, le=100),
    model: str | None = Query(None, max_length=256),
    status: Literal["completed", "failed"] | None = None,
    min_score: int | None = Query(None, ge=1, le=5),
    max_score: int | None = Query(None, ge=1, le=5),
    sort: Literal["created_at", "overall_score", "evaluation_latency_ms"] = "created_at",
    order: Literal["asc", "desc"] = "desc",
) -> dict[str, Any]:
    return await get_analytics(request).evaluations(
        page=page,
        page_size=page_size,
        model=model,
        status=status,
        min_score=min_score,
        max_score=max_score,
        sort=sort,
        descending=order == "desc",
    )


@router.get("/evaluations/summary")
async def evaluation_summary(request: Request, hours: int = Query(24, ge=1, le=720)) -> dict[str, Any]:
    c = get_container(request)
    summary = await get_analytics(request).evaluation_summary(hours)
    summary["min_requests_for_estimate"] = c.settings.shadow_eval_min_requests
    summary["sufficient_data"] = summary["completed"] >= c.settings.shadow_eval_min_requests
    summary["queue"] = await _queue_stats(c)
    return summary


@router.get("/evaluations/queue")
async def evaluation_queue(request: Request) -> dict[str, Any]:
    return await _queue_stats(get_container(request), include_dead=True)


async def _queue_stats(c: Container, *, include_dead: bool = False) -> dict[str, Any]:
    if c.eval_queue is None:
        return {"available": False}
    stats: dict[str, Any] = {"available": True, **await c.eval_queue.stats()}
    # Workers may run in another process: report the live heartbeats in Redis.
    stats["worker"] = summarize(await live_workers(c.redis))
    stats["dispatcher"] = c.dispatcher.stats() if c.dispatcher is not None else None
    if c.dispatcher is not None:
        values = sorted(c.dispatcher.insertion_ms)
        stats["insertion_ms_p95"] = round(values[int(0.95 * (len(values) - 1))], 3) if values else None
    if include_dead:
        stats["recent_dead_letters"] = await c.eval_queue.dead_letters(20)
    return stats


@router.get("/evaluations/{request_id}")
async def get_evaluation(request_id: uuid.UUID, request: Request) -> dict[str, Any]:
    c = get_container(request)
    item = await get_analytics(request).evaluation(request_id, include_text=c.settings.shadow_eval_store_payloads)
    if item is None:
        raise EvaluationNotFoundError(f"No evaluation for request '{request_id}'")
    item["payloads_stored"] = c.settings.shadow_eval_store_payloads
    item["label"] = "AI judge evaluation (not human-verified)"
    return item


async def _config_out(c: Container) -> ShadowEvalConfigOut:
    if c.shadow_config is None:
        raise ShadowEvalUnavailableError("Shadow-Eval is not configured on this instance")
    runtime = await c.shadow_config.get(force=True)
    s = c.settings
    has_overrides = bool(await c.redis.exists("gateway:shadow_eval:config"))
    workers = await live_workers(c.redis)
    return ShadowEvalConfigOut(
        enabled=runtime.enabled,
        sample_rate=runtime.sample_rate,
        paused=runtime.paused,
        eligible_tiers=sorted(c.shadow_config.tiers),
        worker_concurrency=s.shadow_eval_max_concurrency,
        worker_running=bool(workers),
        queue_capacity=s.shadow_eval_queue_max_size,
        max_attempts=s.shadow_eval_max_attempts,
        store_payloads=s.shadow_eval_store_payloads,
        retention_days=s.shadow_eval_retention_days,
        judge_model=(workers[0].get("judge_model") if workers else None)
        or (c.eval_worker.evaluator.judge.model_id if c.eval_worker else None),
        min_requests_for_estimate=s.shadow_eval_min_requests,
        source="redis" if has_overrides else "defaults",
    )


@router.get("/shadow-eval/config", response_model=ShadowEvalConfigOut)
async def get_shadow_config(request: Request) -> ShadowEvalConfigOut:
    return await _config_out(get_container(request))


@router.patch("/shadow-eval/config", response_model=ShadowEvalConfigOut, dependencies=[Depends(admin_rate_limit)])
async def patch_shadow_config(body: ShadowEvalConfigUpdate, request: Request) -> ShadowEvalConfigOut:
    """Runtime switches (validated server-side). Worker concurrency is fixed at startup by
    SHADOW_EVAL_MAX_CONCURRENCY; pausing stops consumption while the bounded queue keeps jobs."""
    c = get_container(request)
    if c.shadow_config is None:
        raise ShadowEvalUnavailableError("Shadow-Eval is not configured on this instance")
    await c.shadow_config.update(enabled=body.enabled, sample_rate=body.sample_rate, paused=body.paused)
    return await _config_out(c)
