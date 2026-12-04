"""Adaptive model router.

``route`` is a pure, deterministic function of (complexity, threshold, health, registry,
request). It builds an ordered *candidate chain* that preserves routing intent:

    fast intent      (score <  threshold):  fast     -> balanced -> backup
    frontier intent  (score >= threshold):  frontier -> balanced -> backup
    explicit model:                          [model]  (+ intent chain only if fallback allowed)

Balanced is a fallback tier, never a default; Frontier is never used as a fallback for simple
requests (that would silently multiply cost).
"""

from __future__ import annotations

import time
from collections.abc import Mapping
from dataclasses import asdict, dataclass, field
from typing import Any

from app.core.exceptions import ModelNotRegisteredError, NoHealthyProviderError
from app.providers.base import ProviderConfig, Tier

AUTO_MODELS = frozenset({"auto", "gateway-auto", "router"})

INTENT_CHAINS: dict[Tier, tuple[Tier, ...]] = {
    Tier.FAST: (Tier.FAST, Tier.BALANCED, Tier.BACKUP),
    Tier.FRONTIER: (Tier.FRONTIER, Tier.BALANCED, Tier.BACKUP),
}


@dataclass(frozen=True, slots=True)
class ProviderHealth:
    """Minimal health view the router needs (decoupled from the breaker implementation)."""

    accepting: bool
    state: str = "CLOSED"


@dataclass(slots=True)
class RoutingDecision:
    request_id: str
    requested_model: str
    selected_model: str
    selected_tier: str
    complexity_score: float | None
    threshold: float | None
    routing_reason: str
    intent_tier: str | None
    candidate_chain: list[str]
    eligible_models: list[str]
    skipped: dict[str, str] = field(default_factory=dict)
    fallback_attempted: bool = False
    fallback_reason: str | None = None
    decision_latency_ms: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _eligible(cfg: ProviderConfig, health: Mapping[str, ProviderHealth], skipped: dict[str, str]) -> bool:
    if not cfg.enabled:
        skipped[cfg.model_id] = "disabled"
        return False
    h = health.get(cfg.model_id)
    if h is not None and not h.accepting:
        skipped[cfg.model_id] = f"circuit_{h.state.lower()}"
        return False
    return True


def route(
    *,
    request_id: str,
    requested_model: str,
    complexity_score: float | None,
    threshold: float,
    configs: list[ProviderConfig],
    health: Mapping[str, ProviderHealth],
    allow_explicit_fallback: bool = False,
    stream: bool = False,
) -> RoutingDecision:
    start = time.perf_counter()
    skipped: dict[str, str] = {}
    by_id = {c.model_id: c for c in configs}
    # Deterministic ordering: priority, then model id.
    ordered = sorted(configs, key=lambda c: (c.priority, c.model_id))

    def tier_members(tier: Tier) -> list[ProviderConfig]:
        return [c for c in ordered if c.tier is tier and (not stream or c.supports_streaming)]

    explicit = requested_model.lower() not in AUTO_MODELS
    chain: list[ProviderConfig] = []
    intent: Tier | None = None

    if explicit:
        target = by_id.get(requested_model)
        if target is None:
            raise ModelNotRegisteredError(f"The model '{requested_model}' is not available on this gateway")
        if stream and not target.supports_streaming:
            skipped[target.model_id] = "streaming_unsupported"
        chain.append(target)
        reason = "explicit_model"
        if allow_explicit_fallback:
            if target.tier in INTENT_CHAINS:
                intent = target.tier
            else:
                intent = Tier.FRONTIER if (complexity_score or 0.0) >= threshold else Tier.FAST
            for tier in INTENT_CHAINS[intent]:
                chain.extend(c for c in tier_members(tier) if c.model_id != target.model_id)
    else:
        score = complexity_score if complexity_score is not None else 0.0
        intent = Tier.FRONTIER if score >= threshold else Tier.FAST
        reason = (
            f"complexity {score:.3f} >= threshold {threshold:.3f}"
            if intent is Tier.FRONTIER
            else f"complexity {score:.3f} < threshold {threshold:.3f}"
        )
        for tier in INTENT_CHAINS[intent]:
            chain.extend(tier_members(tier))

    # De-duplicate while preserving order, then filter by health/availability.
    seen: set[str] = set()
    unique = [c for c in chain if not (c.model_id in seen or seen.add(c.model_id))]
    eligible = [c for c in unique if c.model_id not in skipped and _eligible(c, health, skipped)]

    if not eligible:
        detail = ", ".join(f"{m}: {r}" for m, r in skipped.items()) or "no providers configured"
        raise NoHealthyProviderError(f"No healthy provider available for this request ({detail})")

    selected = eligible[0]
    fallback_attempted = bool(unique) and selected.model_id != unique[0].model_id
    fallback_reason = None
    if fallback_attempted:
        first = unique[0].model_id
        fallback_reason = f"{first} unavailable ({skipped.get(first, 'unknown')})"
        reason = f"{reason}; {fallback_reason}; routed to {selected.tier.value}"

    return RoutingDecision(
        request_id=request_id,
        requested_model=requested_model,
        selected_model=selected.model_id,
        selected_tier=selected.tier.value,
        complexity_score=complexity_score,
        threshold=threshold,
        routing_reason=reason,
        intent_tier=intent.value if intent else None,
        candidate_chain=[c.model_id for c in unique],
        eligible_models=[c.model_id for c in eligible],
        skipped=skipped,
        fallback_attempted=fallback_attempted,
        fallback_reason=fallback_reason,
        decision_latency_ms=round((time.perf_counter() - start) * 1000, 4),
    )
