"""Health and readiness endpoints (real dependency checks, no hardcoded success)."""

from __future__ import annotations

import asyncio
import time
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from redis.exceptions import RedisError

from app.db.session import ping as db_ping
from app.dependencies import Container, get_container
from app.shadow_eval.heartbeat import live_workers

router = APIRouter(tags=["health"])


CHECK_TIMEOUT_SECONDS = 2.0


async def _check(coro: Any) -> dict[str, Any]:
    start = time.perf_counter()
    try:
        await asyncio.wait_for(coro, timeout=CHECK_TIMEOUT_SECONDS)
        return {"status": "ok", "latency_ms": round((time.perf_counter() - start) * 1000, 2)}
    except Exception as exc:  # reported in the response, not swallowed
        return {"status": "error", "error": type(exc).__name__}


async def provider_status(container: Container) -> dict[str, Any]:
    configs = container.registry.configs()
    snapshots = await container.breakers.snapshots([c.model_id for c in configs])
    chaos = {r.model: r.to_dict() for r in await container.chaos.list()}
    providers = []
    for cfg in configs:
        snap = snapshots[cfg.model_id]
        providers.append(
            {
                "model": cfg.model_id,
                "tier": cfg.tier.value,
                "enabled": cfg.enabled,
                "priority": cfg.priority,
                "state": snap.state.value,
                "effective_state": snap.effective_state.value,
                "accepting": cfg.enabled and snap.accepting,
                "error_rate": snap.error_rate,
                "p95_latency_ms": snap.p95_latency_ms,
                "p50_latency_ms": snap.p50_latency_ms,
                "sample_count": snap.sample_count,
                "p95_reliable": snap.p95_reliable,
                "request_count": snap.request_count,
                "error_count": snap.error_count,
                "rate_limit_count": snap.rate_limit_count,
                "server_error_count": snap.server_error_count,
                "timeout_count": snap.timeout_count,
                "chaos": chaos.get(cfg.model_id),
                "simulated_price_per_m": {"input": cfg.input_price, "output": cfg.output_price},
            }
        )
    return {
        "providers": providers,
        "routing_threshold": await container.thresholds.get(),
        "chaos_enabled": container.settings.gateway_chaos_enabled,
        "window_seconds": container.breakers.config.window_seconds,
    }


@router.get("/health")
async def health() -> dict[str, str]:
    """Liveness: the process is up and serving."""
    return {"status": "ok"}


@router.get("/health/ready")
async def ready(request: Request) -> JSONResponse:
    container = get_container(request)
    checks: dict[str, Any] = {"redis": await _check(container.redis.ping())}
    if container.db_engine is not None:
        checks["postgres"] = await _check(db_ping(container.db_engine))
    else:
        checks["postgres"] = {"status": "not_configured"}
    checks["telemetry"] = container.telemetry.stats()
    if container.events is not None:
        checks["events"] = container.events.stats()
    # Shadow-Eval workers report heartbeats in Redis (they may be a separate service). Not required
    # for readiness: inference keeps working without evaluation.
    try:
        workers = await live_workers(container.redis)
        checks["shadow_eval_workers"] = {
            "live": len(workers),
            "concurrency": sum(int(w.get("concurrency") or 0) for w in workers),
            "in_process": bool(container.eval_worker and container.eval_worker.running),
        }
    except (RedisError, OSError):
        checks["shadow_eval_workers"] = {"live": None, "status": "unknown"}
    checks["providers_registered"] = len(container.registry)
    required = ["redis"] + (["postgres"] if container.db_engine is not None else [])
    ok = all(checks[name]["status"] == "ok" for name in required)
    return JSONResponse({"status": "ready" if ok else "not_ready", "checks": checks}, status_code=200 if ok else 503)


@router.get("/health/providers")
async def providers(request: Request) -> dict[str, Any]:
    return await provider_status(get_container(request))
