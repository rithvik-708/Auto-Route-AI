"""Authenticated admin API: chaos injection, breakers, routing threshold, provider status."""

from __future__ import annotations

import uuid
from typing import Any

from fastapi import APIRouter, Depends, Request

from app.api.health import provider_status
from app.core.exceptions import GatewayError, ModelNotRegisteredError
from app.core.router import ProviderHealth, route
from app.dependencies import get_container, require_admin
from app.resilience.circuit_breaker import CircuitState
from app.schemas.admin import ChaosRequest, RoutingPreviewRequest, ThresholdUpdate

router = APIRouter(prefix="/admin", tags=["admin"], dependencies=[Depends(require_admin)])


class ChaosDisabledError(GatewayError):
    http_status = 403
    error_type = "permission_error"
    code = "chaos_disabled"


class InvalidAdminRequestError(GatewayError):
    http_status = 400
    error_type = "invalid_request_error"
    code = "invalid_request"


@router.post("/chaos")
async def set_chaos(body: ChaosRequest, request: Request) -> dict[str, Any]:
    c = get_container(request)
    if body.model not in c.registry:
        raise ModelNotRegisteredError(f"Unknown model '{body.model}'")
    if not body.enabled:
        cleared = await c.chaos.clear(body.model)
        return {"model": body.model, "enabled": False, "cleared": cleared}
    if not c.settings.gateway_chaos_enabled:
        raise ChaosDisabledError("Chaos injection is disabled (set GATEWAY_CHAOS_ENABLED=true)")
    if body.duration_seconds > c.settings.gateway_chaos_max_duration_seconds:
        raise InvalidAdminRequestError(
            f"duration_seconds exceeds the maximum of {c.settings.gateway_chaos_max_duration_seconds}"
        )
    rule = await c.chaos.set(body.model, body.failure_type, body.duration_seconds)
    return rule.to_dict()


@router.get("/chaos")
async def list_chaos(request: Request) -> dict[str, Any]:
    c = get_container(request)
    return {"chaos_enabled": c.settings.gateway_chaos_enabled, "active": [r.to_dict() for r in await c.chaos.list()]}


@router.delete("/chaos/{model_id:path}")
async def clear_chaos(model_id: str, request: Request) -> dict[str, Any]:
    c = get_container(request)
    if model_id not in c.registry:
        raise ModelNotRegisteredError(f"Unknown model '{model_id}'")
    return {"model": model_id, "cleared": await c.chaos.clear(model_id)}


@router.get("/providers")
async def admin_providers(request: Request) -> dict[str, Any]:
    c = get_container(request)
    status = await provider_status(c)
    cfgs = {cfg.model_id: cfg for cfg in c.registry.configs()}
    for p in status["providers"]:
        cfg = cfgs[p["model"]]
        p.update(
            max_retries=cfg.max_retries,
            timeout_seconds=cfg.timeout_seconds,
            supports_streaming=cfg.supports_streaming,
            supports_stream_usage=cfg.supports_stream_usage,
        )
    return status


@router.get("/circuit-breakers")
async def circuit_breakers(request: Request) -> dict[str, Any]:
    c = get_container(request)
    snaps = await c.breakers.snapshots([cfg.model_id for cfg in c.registry.configs()])
    cfg = c.breakers.config
    return {
        "config": {
            "failure_threshold": cfg.failure_threshold,
            "recovery_seconds": cfg.recovery_seconds,
            "window_seconds": cfg.window_seconds,
            "half_open_max_probes": cfg.half_open_max_probes,
            "half_open_success_threshold": cfg.half_open_success_threshold,
            "p95_min_samples": cfg.p95_min_samples,
        },
        "breakers": [s.to_dict() for s in snaps.values()],
    }


@router.post("/circuit-breakers/{model_id:path}/reset")
async def reset_breaker(model_id: str, request: Request) -> dict[str, Any]:
    c = get_container(request)
    if model_id not in c.registry:
        raise ModelNotRegisteredError(f"Unknown model '{model_id}'")
    await c.breakers.reset(model_id)
    return (await c.breakers.snapshot(model_id)).to_dict()


@router.get("/routing")
async def get_routing(request: Request) -> dict[str, Any]:
    c = get_container(request)
    return {
        "threshold": await c.thresholds.get(),
        "default_threshold": c.thresholds.default,
        "threshold_meta": await c.thresholds.meta(),
        "explicit_fallback_default": c.settings.gateway_explicit_fallback,
        "max_fallback_attempts": c.settings.gateway_max_fallback_attempts,
        "intent_chains": {"fast": ["fast", "balanced", "backup"], "frontier": ["frontier", "balanced", "backup"]},
        "classifier_weights": getattr(c.classifier, "weights", None),
    }


@router.put("/routing")
async def set_routing(body: ThresholdUpdate, request: Request) -> dict[str, Any]:
    c = get_container(request)
    value = await c.thresholds.set(body.threshold, source=body.source)
    return {"threshold": value, "source": body.source}


@router.post("/routing/preview")
async def preview_routing(body: RoutingPreviewRequest, request: Request) -> dict[str, Any]:
    """Classify and route a payload without calling any provider (for testing and the dashboard)."""
    c = get_container(request)
    complexity = c.classifier.classify(body.messages)
    configs = c.registry.configs()
    states = await c.breakers.effective_states([cfg.model_id for cfg in configs])
    health = {m: ProviderHealth(accepting=s is not CircuitState.OPEN, state=s.value) for m, s in states.items()}
    decision = route(
        request_id=str(uuid.uuid4()),
        requested_model=body.model,
        complexity_score=complexity.score,
        threshold=await c.thresholds.get(),
        configs=configs,
        health=health,
        stream=body.stream,
        allow_explicit_fallback=c.settings.gateway_explicit_fallback,
    )
    return {"complexity": complexity.to_dict(), "decision": decision.to_dict()}
