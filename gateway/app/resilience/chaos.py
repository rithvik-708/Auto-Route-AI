"""Chaos engineering: Redis-backed, per-model, self-expiring failure injection.

Injection happens in the provider execution layer (``ChaosAwareProvider``), so an injected
failure raises the same normalised error a real upstream failure would and flows through the
normal retry → circuit-breaker → fallback pipeline.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from redis.asyncio import Redis

from app.core.exceptions import ProviderTimeoutError, ProviderUnavailableError, RateLimitedError
from app.providers.base import InferenceProvider, ProviderConfig, ProviderResponse, ProviderStream

logger = logging.getLogger("gateway.chaos")

CHAOS_PREFIX = "gateway:chaos:"


class FailureType(StrEnum):
    RATE_LIMIT = "429"
    UNAVAILABLE = "503"
    TIMEOUT = "timeout"


@dataclass(frozen=True, slots=True)
class ChaosRule:
    model: str
    failure_type: FailureType
    created_at: float
    expires_at: float
    ttl_seconds: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "model": self.model,
            "failure_type": self.failure_type.value,
            "enabled": True,
            "created_at": self.created_at,
            "expires_at": self.expires_at,
            "remaining_seconds": self.ttl_seconds,
        }


class ChaosStore:
    def __init__(self, redis: Redis) -> None:
        self._redis = redis

    @staticmethod
    def key(model: str) -> str:
        return f"{CHAOS_PREFIX}{model}"

    async def set(self, model: str, failure_type: FailureType, duration_seconds: int) -> ChaosRule:
        now = time.time()
        rule = {"failure_type": failure_type.value, "created_at": now, "expires_at": now + duration_seconds}
        await self._redis.set(self.key(model), json.dumps(rule), ex=duration_seconds)
        logger.warning(
            "chaos_enabled",
            extra={"model": model, "failure_type": failure_type.value, "duration_seconds": duration_seconds},
        )
        return ChaosRule(model, failure_type, now, now + duration_seconds, duration_seconds)

    async def clear(self, model: str) -> bool:
        removed = await self._redis.delete(self.key(model))
        if removed:
            logger.warning("chaos_cleared", extra={"model": model})
        return bool(removed)

    async def get(self, model: str) -> ChaosRule | None:
        pipe = self._redis.pipeline(transaction=False)
        pipe.get(self.key(model))
        pipe.ttl(self.key(model))
        raw, ttl = await pipe.execute()
        if raw is None:
            return None
        try:
            data = json.loads(raw)
            return ChaosRule(
                model,
                FailureType(data["failure_type"]),
                float(data["created_at"]),
                float(data["expires_at"]),
                max(int(ttl), 0),
            )
        except (KeyError, ValueError, TypeError) as exc:
            logger.error("chaos_rule_corrupt", extra={"model": model, "error": type(exc).__name__})
            return None

    async def list(self) -> list[ChaosRule]:
        rules: list[ChaosRule] = []
        async for key in self._redis.scan_iter(match=f"{CHAOS_PREFIX}*", count=100):
            model = (key.decode() if isinstance(key, bytes) else key)[len(CHAOS_PREFIX) :]
            rule = await self.get(model)
            if rule:
                rules.append(rule)
        return sorted(rules, key=lambda r: r.model)


class ChaosAwareProvider:
    """Decorator that injects configured failures before delegating to the real provider."""

    def __init__(self, inner: InferenceProvider, store: ChaosStore, *, enabled: bool, timeout_delay: float) -> None:
        self._inner = inner
        self._store = store
        self._enabled = enabled
        self._timeout_delay = timeout_delay

    @property
    def config(self) -> ProviderConfig:
        return self._inner.config

    @property
    def inner(self) -> InferenceProvider:
        return self._inner

    async def _maybe_inject(self) -> None:
        if not self._enabled:
            return
        model = self.config.model_id
        rule = await self._store.get(model)
        if rule is None:
            return
        logger.warning("chaos_injected", extra={"model": model, "failure_type": rule.failure_type.value})
        if rule.failure_type is FailureType.RATE_LIMIT:
            raise RateLimitedError(f"[chaos] Simulated rate limit for '{model}'", model=model, upstream_status=429)
        if rule.failure_type is FailureType.UNAVAILABLE:
            raise ProviderUnavailableError(f"[chaos] Simulated outage for '{model}'", model=model, upstream_status=503)
        await asyncio.sleep(min(self._timeout_delay, self.config.timeout_seconds))
        raise ProviderTimeoutError(f"[chaos] Simulated timeout for '{model}'", model=model)

    async def chat(self, payload: dict[str, Any]) -> ProviderResponse:
        await self._maybe_inject()
        return await self._inner.chat(payload)

    async def open_stream(self, payload: dict[str, Any]) -> ProviderStream:
        await self._maybe_inject()
        return await self._inner.open_stream(payload)
