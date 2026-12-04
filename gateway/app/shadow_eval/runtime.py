"""Runtime Shadow-Eval settings shared through Redis (dashboard-adjustable).

Environment variables provide defaults; ``PATCH /admin/shadow-eval/config`` writes overrides to
the ``gateway:shadow_eval:config`` hash so every gateway instance picks them up. Reads are
cached for a second so the hot path never waits on Redis for configuration.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from dataclasses import dataclass

from redis.asyncio import Redis
from redis.exceptions import RedisError

from app.config import Settings
from app.shadow_eval.sampler import SamplingConfig

logger = logging.getLogger("gateway.shadow_eval.runtime")

CONFIG_KEY = "gateway:shadow_eval:config"


@dataclass(frozen=True, slots=True)
class RuntimeConfig:
    enabled: bool
    sample_rate: float
    paused: bool

    def sampling(self, tiers: frozenset[str]) -> SamplingConfig:
        return SamplingConfig(enabled=self.enabled, sample_rate=self.sample_rate, tiers=tiers)


def _as_bool(raw: str | None, default: bool) -> bool:
    if raw is None:
        return default
    return raw.lower() in ("1", "true", "yes", "on")


class ShadowEvalConfigStore:
    def __init__(
        self, redis: Redis, settings: Settings, *, ttl: float = 1.0, clock: Callable[[], float] = time.monotonic
    ) -> None:
        self._redis = redis
        self._settings = settings
        self._ttl = ttl
        self._clock = clock
        self.tiers = settings.shadow_eval_tier_set
        self._cached = self.defaults()
        self._loaded_at = float("-inf")

    def defaults(self) -> RuntimeConfig:
        s = self._settings
        return RuntimeConfig(enabled=s.shadow_eval_enabled, sample_rate=s.shadow_eval_sample_rate, paused=False)

    def cached(self) -> RuntimeConfig:
        return self._cached

    async def get(self, *, force: bool = False) -> RuntimeConfig:
        if not force and self._clock() - self._loaded_at < self._ttl:
            return self._cached
        try:
            raw = await self._redis.hgetall(CONFIG_KEY)
        except RedisError as exc:
            # Keep the last known configuration rather than flipping behaviour on a blip.
            logger.warning("shadow_eval_config_read_failed", extra={"error_type": type(exc).__name__})
            return self._cached
        d = self.defaults()
        try:
            rate = float(raw["sample_rate"]) if "sample_rate" in raw else d.sample_rate
        except ValueError:
            rate = d.sample_rate
        self._cached = RuntimeConfig(
            enabled=_as_bool(raw.get("enabled"), d.enabled),
            sample_rate=min(max(rate, 0.0), 1.0),
            paused=_as_bool(raw.get("paused"), d.paused),
        )
        self._loaded_at = self._clock()
        return self._cached

    async def update(
        self, *, enabled: bool | None = None, sample_rate: float | None = None, paused: bool | None = None
    ) -> RuntimeConfig:
        mapping: dict[str, str] = {}
        if enabled is not None:
            mapping["enabled"] = "true" if enabled else "false"
        if sample_rate is not None:
            if not 0.0 <= sample_rate <= 1.0:
                raise ValueError("sample_rate must be within [0, 1]")
            mapping["sample_rate"] = repr(float(sample_rate))
        if paused is not None:
            mapping["paused"] = "true" if paused else "false"
        if mapping:
            await self._redis.hset(CONFIG_KEY, mapping=mapping)
            logger.info("shadow_eval_config_updated", extra={"fields": sorted(mapping)})
        return await self.get(force=True)
