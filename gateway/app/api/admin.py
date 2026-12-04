"""Authenticated admin API: chaos injection, breakers, routing threshold, provider status."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, Depends, Query, Request

from app.api.health import provider_status
from app.core.exceptions import GatewayError, ModelNotRegisteredError
from app.core.router import ProviderHealth, route
from app.dependencies import Container, admin_rate_limit, get_analytics, get_container, require_admin
from app.resilience.circuit_breaker import CircuitState
from app.resilience.redis_store import RoutingMode
from app.schemas.admin import ChaosRequest, RoutingPreviewRequest, ThresholdUpdate
from app.schemas.dashboard import AdaptiveModeRequest, ManualThresholdUpdate, RoutingStateOut
from app.services.event_publisher import EventType
from app.shadow_eval.repository import ThresholdChange

RATE_LIMITED = [Depends(admin_rate_limit)]

router = APIRouter(prefix="/admin", tags=["admin"], dependencies=[Depends(require_admin)])


class ChaosDisabledError(GatewayError):
    http_status = 403
    error_type = "permission_error"
    code = "chaos_disabled"


class InvalidAdminRequestError(GatewayError):
    http_status = 400
    error_type = "invalid_request_error"
    code = "invalid_request"


@router.post("/chaos", dependencies=RATE_LIMITED)
async def set_chaos(body: ChaosRequest, request: Request) -> dict[str, Any]:
    c = get_container(request)
    if body.model not in c.registry:
        raise ModelNotRegisteredError(f"Unknown model '{body.model}'")
    if not body.enabled:
        cleared = await c.chaos.clear(body.model)
        _publish_chaos(c, body.model, None, enabled=False)
        return {"model": body.model, "enabled": False, "cleared": cleared}
    if not c.settings.gateway_chaos_enabled:
        raise ChaosDisabledError("Chaos injection is disabled (set GATEWAY_CHAOS_ENABLED=true)")
    if body.duration_seconds > c.settings.gateway_chaos_max_duration_seconds:
        raise InvalidAdminRequestError(
            f"duration_seconds exceeds the maximum of {c.settings.gateway_chaos_max_duration_seconds}"
        )
    rule = await c.chaos.set(body.model, body.failure_type, body.duration_seconds)
    _publish_chaos(
        c,
        body.model,
        body.failure_type.value,
        enabled=True,
        expires_at=rule.expires_at,
        duration_seconds=body.duration_seconds,
    )
    return rule.to_dict()


def _publish_chaos(c: Container, model: str, failure_type: str | None, *, enabled: bool, **extra: Any) -> None:
    if c.events is not None:
        c.events.publish(EventType.CHAOS_INJECTED, model=model, failure_type=failure_type, enabled=enabled, **extra)


@router.get("/chaos")
async def list_chaos(request: Request) -> dict[str, Any]:
    c = get_container(request)
    return {"chaos_enabled": c.settings.gateway_chaos_enabled, "active": [r.to_dict() for r in await c.chaos.list()]}


@router.delete("/chaos/{model_id:path}", dependencies=RATE_LIMITED)
async def clear_chaos(model_id: str, request: Request) -> dict[str, Any]:
    c = get_container(request)
    if model_id not in c.registry:
        raise ModelNotRegisteredError(f"Unknown model '{model_id}'")
    cleared = await c.chaos.clear(model_id)
    _publish_chaos(c, model_id, None, enabled=False)
    return {"model": model_id, "cleared": cleared}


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


@router.post("/circuit-breakers/{model_id:path}/reset", dependencies=RATE_LIMITED)
async def reset_breaker(model_id: str, request: Request) -> dict[str, Any]:
    c = get_container(request)
    if model_id not in c.registry:
        raise ModelNotRegisteredError(f"Unknown model '{model_id}'")
    await c.breakers.reset(model_id)
    return (await c.breakers.snapshot(model_id)).to_dict()


def _float(raw: str | None) -> float | None:
    try:
        return float(raw) if raw not in (None, "") else None
    except ValueError:
        return None


def _iso_ts(raw: str | None) -> str | None:
    value = _float(raw)
    return datetime.fromtimestamp(value, UTC).isoformat() if value is not None else None


async def routing_state(c: Container) -> RoutingStateOut:
    s = c.settings
    meta = await c.thresholds.meta()
    mode = await c.thresholds.mode()
    current = await c.thresholds.get()
    window_avg, window_count = None, 0
    if c.controller is not None:
        try:
            stats = await c.controller.window()
            window_avg, window_count = stats.average, stats.count
        except Exception:  # analytics hiccup must not break the routing view
            window_avg, window_count = (
                _float(meta.get("observed_average")),
                int(_float(meta.get("observed_count")) or 0),
            )
    previous = _float(meta.get("previous_threshold"))
    target = s.routing_quality_target
    if previous is None or abs(previous - current) < 1e-9:
        effect = "No change yet: routing uses the current threshold."
        decision = f"Threshold is {current:.2f}."
    elif current < previous:
        effect = "More requests are routed to the Frontier tier."
        decision = f"Threshold decreased from {previous:.2f} to {current:.2f}."
    else:
        effect = "More requests are routed to the Fast tier."
        decision = f"Threshold increased from {previous:.2f} to {current:.2f}."
    return RoutingStateOut(
        mode=mode.value,
        current_threshold=current,
        initial_threshold=c.thresholds.default,
        previous_threshold=previous,
        quality_target=target,
        rolling_average_score=None if window_avg is None else round(window_avg, 3),
        evaluation_count=window_count,
        window_size=s.routing_quality_window,
        min_evaluations=s.routing_min_evaluations,
        last_adjustment_reason=meta.get("last_adjustment_reason"),
        last_adjustment_at=_iso_ts(meta.get("last_adjustment_at")),
        last_adjustment_source=meta.get("source"),
        cooldown_seconds=s.routing_adjustment_cooldown_seconds,
        threshold_bounds=(s.routing_threshold_min, s.routing_threshold_max),
        adjustment_step=s.routing_adjustment_step,
        increase_margin=s.routing_increase_margin,
        controller_version=c.controller.version if c.controller else None,
        explanation={
            "decision": decision,
            "reason": meta.get("last_adjustment_reason") or "No adjustment has been made.",
            "effect": effect,
            "rule": (
                f"Complexity >= threshold routes to Frontier, otherwise Fast. The controller lowers the threshold "
                f"when judge-estimated Fast-tier quality falls below {target:.1f} and raises it when quality "
                f"reaches {target + s.routing_increase_margin:.1f}, after at least {s.routing_min_evaluations} "
                f"new evaluations and a {s.routing_adjustment_cooldown_seconds}s cooldown."
            ),
        },
    )


@router.get("/routing")
async def get_routing(request: Request) -> dict[str, Any]:
    c = get_container(request)
    state = await routing_state(c)
    return {
        # Day 1 fields (backward compatible)
        "threshold": state.current_threshold,
        "default_threshold": c.thresholds.default,
        "threshold_meta": await c.thresholds.meta(),
        "explicit_fallback_default": c.settings.gateway_explicit_fallback,
        "max_fallback_attempts": c.settings.gateway_max_fallback_attempts,
        "intent_chains": {"fast": ["fast", "balanced", "backup"], "frontier": ["frontier", "balanced", "backup"]},
        "classifier_weights": getattr(c.classifier, "weights", None),
        # Day 2 adaptive state
        **state.model_dump(),
    }


async def _apply_manual(c: Container, value: float, reason: str) -> dict[str, Any]:
    previous = await c.thresholds.set_manual(value, reason=reason)
    if c.eval_repository is not None:
        await c.eval_repository.save_threshold_change(
            ThresholdChange(
                previous_threshold=previous,
                new_threshold=value,
                rolling_quality_score=None,
                evaluation_count=0,
                adjustment_reason=reason,
                source="manual",
                controller_version="manual",
            )
        )
    if c.events is not None:
        c.events.publish(
            EventType.THRESHOLD_ADJUSTED,
            previous_threshold=previous,
            new_threshold=value,
            reason=reason,
            source="manual",
            mode=RoutingMode.MANUAL.value,
        )
    return {"threshold": value, "previous_threshold": previous, "mode": RoutingMode.MANUAL.value}


@router.put("/routing", dependencies=RATE_LIMITED)
async def set_routing(body: ThresholdUpdate, request: Request) -> dict[str, Any]:
    """Day 1 endpoint, kept for compatibility: equivalent to a manual override."""
    c = get_container(request)
    result = await _apply_manual(c, body.threshold, f"Manual override ({body.source})")
    return {"threshold": result["threshold"], "source": body.source, "mode": result["mode"]}


@router.patch("/routing/threshold", dependencies=RATE_LIMITED)
async def patch_threshold(body: ManualThresholdUpdate, request: Request) -> dict[str, Any]:
    """Pin the threshold. Switches to manual mode so the adaptive controller cannot overwrite it."""
    return await _apply_manual(get_container(request), body.threshold, body.reason)


@router.post("/routing/adaptive-mode", dependencies=RATE_LIMITED)
async def set_adaptive_mode(body: AdaptiveModeRequest, request: Request) -> dict[str, Any]:
    c = get_container(request)
    if body.enabled:
        marker = await c.eval_repository.latest_eval_id() if c.eval_repository is not None else 0
        await c.thresholds.set_adaptive(eval_marker=marker)
    else:
        await c.thresholds.set_manual(await c.thresholds.get(), reason="Adaptive updates paused")
    mode = await c.thresholds.mode()
    if c.events is not None:
        c.events.publish(
            EventType.THRESHOLD_ADJUSTED,
            new_threshold=await c.thresholds.get(),
            reason="Adaptive mode resumed" if body.enabled else "Adaptive updates paused",
            source="mode_change",
            mode=mode.value,
        )
    return (await routing_state(c)).model_dump()


@router.get("/routing/history")
async def routing_history(request: Request, limit: int = Query(200, ge=1, le=1000)) -> dict[str, Any]:
    analytics = get_analytics(request)
    return {"items": await analytics.threshold_history(limit)}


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
