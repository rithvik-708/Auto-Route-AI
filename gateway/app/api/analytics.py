"""Dashboard analytics and provider-health endpoints (admin only)."""

from __future__ import annotations

from typing import Any, Literal

from fastapi import APIRouter, Depends, Query, Request

from app.dependencies import get_analytics, get_container, require_admin
from app.schemas.dashboard import Page
from app.services.analytics import tier_share

router = APIRouter(prefix="/admin", tags=["analytics"], dependencies=[Depends(require_admin)])

Hours = Query(24, ge=1, le=720, description="Look-back window in hours")


@router.get("/analytics/overview")
async def overview(request: Request, hours: int = Hours) -> dict[str, Any]:
    data = await get_analytics(request).overview(hours)
    data["tier_share"] = tier_share(data["tiers"])
    return data


@router.get("/analytics/costs")
async def costs(request: Request, hours: int = Hours) -> dict[str, Any]:
    analytics = get_analytics(request)
    data = await analytics.costs(hours)
    data.update(await analytics.cost_series(hours))
    return data


@router.get("/analytics/latency")
async def latency(request: Request, hours: int = Hours) -> dict[str, Any]:
    return await get_analytics(request).latency(hours)


@router.get("/analytics/requests", response_model=Page)
async def requests_history(
    request: Request,
    hours: int = Hours,
    page: int = Query(1, ge=1, le=10_000),
    page_size: int = Query(25, ge=1, le=100),
    tier: Literal["fast", "balanced", "frontier", "backup"] | None = None,
    model: str | None = Query(None, max_length=256),
    success: bool | None = None,
    fallback: bool | None = None,
    sort: Literal["timestamp", "latency_ms", "cost", "complexity"] = "timestamp",
    order: Literal["asc", "desc"] = "desc",
) -> dict[str, Any]:
    return await get_analytics(request).requests(
        hours=hours,
        page=page,
        page_size=page_size,
        tier=tier,
        model=model,
        success=success,
        fallback=fallback,
        sort=sort,
        descending=order == "desc",
    )


def health_label(breaker: dict[str, Any], chaos_active: bool) -> str:
    """HEALTHY / DEGRADED / OPEN from live breaker state, never from configuration alone."""
    state = breaker.get("effective_state")
    if state == "OPEN":
        return "OPEN"
    error_rate = breaker.get("error_rate")
    elevated = error_rate is not None and breaker.get("request_count", 0) >= 3 and error_rate >= 0.1
    if state == "HALF_OPEN" or elevated or chaos_active:
        return "DEGRADED"
    return "HEALTHY"


@router.get("/providers/metrics")
async def provider_metrics(request: Request, hours: int = Hours) -> dict[str, Any]:
    """Per-model health: live breaker window (Redis) + historical telemetry (PostgreSQL)."""
    c = get_container(request)
    configs = c.registry.configs()
    snapshots = await c.breakers.snapshots([cfg.model_id for cfg in configs])
    chaos = {r.model: r.to_dict() for r in await c.chaos.list()}
    history: dict[str, dict[str, Any]] = await c.analytics.provider_metrics(hours) if c.analytics else {}
    providers = []
    for cfg in configs:
        b = snapshots[cfg.model_id].to_dict()
        providers.append(
            {
                "model": cfg.model_id,
                "tier": cfg.tier.value,
                "enabled": cfg.enabled,
                "status": health_label(b, cfg.model_id in chaos) if cfg.enabled else "DISABLED",
                "circuit_state": b["effective_state"],
                "window": {
                    "seconds": b["window_seconds"],
                    "requests": b["request_count"],
                    "errors": b["error_count"],
                    "error_rate": b["error_rate"],
                    "http_429": b["rate_limit_count"],
                    "http_5xx": b["server_error_count"],
                    "timeouts": b["timeout_count"],
                    "p95_latency_ms": b["p95_latency_ms"],
                    "p95_reliable": b["p95_reliable"],
                    "last_failure_ts": b["last_failure_ts"],
                    "last_transition": b["last_transition"],
                    "last_transition_ts": b["last_transition_ts"],
                },
                "history": history.get(cfg.model_id),
                "chaos": chaos.get(cfg.model_id),
            }
        )
    return {"window_hours": hours, "history_available": c.analytics is not None, "providers": providers}
