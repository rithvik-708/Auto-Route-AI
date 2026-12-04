"""Redis connection management and the dynamic routing-threshold store.

Redis is the shared source of truth for circuit-breaker state, chaos rules and the routing
threshold, so several gateway instances behave consistently.
"""

from __future__ import annotations

import logging
import time

from redis.asyncio import Redis

logger = logging.getLogger("gateway.redis")

THRESHOLD_KEY = "gateway:routing:threshold"
THRESHOLD_META_KEY = "gateway:routing:threshold_meta"


def create_redis(url: str) -> Redis:
    # One pooled client per process; decode to str for simpler Lua/HGETALL handling.
    return Redis.from_url(
        url, decode_responses=True, health_check_interval=30, socket_timeout=5, socket_connect_timeout=5
    )


class ThresholdStore:
    """Reads/writes the complexity threshold that splits Fast vs Frontier routing.

    Day 2's Shadow-Eval loop adjusts the threshold by calling ``set``; every routing decision
    reads the current value, so changes take effect on the next request across all instances.
    """

    def __init__(self, redis: Redis, default: float) -> None:
        self._redis = redis
        self.default = default

    async def seed(self) -> bool:
        """Initialise the threshold only if absent (never clobbers a tuned value)."""
        created = await self._redis.set(THRESHOLD_KEY, repr(self.default), nx=True)
        if created:
            await self._redis.hset(THRESHOLD_META_KEY, mapping={"updated_at": time.time(), "source": "default"})
        return bool(created)

    async def get(self) -> float:
        raw = await self._redis.get(THRESHOLD_KEY)
        if raw is None:
            return self.default
        try:
            value = float(raw)
        except ValueError:
            logger.error("threshold_corrupt", extra={"raw_length": len(raw)})
            return self.default
        if not 0.0 <= value <= 1.0:
            logger.error("threshold_out_of_range", extra={"value": value})
            return self.default
        return value

    async def set(self, value: float, source: str = "admin") -> float:
        if not 0.0 <= value <= 1.0:
            raise ValueError("threshold must be within [0, 1]")
        pipe = self._redis.pipeline(transaction=True)
        pipe.set(THRESHOLD_KEY, repr(value))
        pipe.hset(THRESHOLD_META_KEY, mapping={"updated_at": time.time(), "source": source})
        await pipe.execute()
        logger.info("threshold_updated", extra={"threshold": value, "source": source})
        return value

    async def meta(self) -> dict[str, str]:
        return await self._redis.hgetall(THRESHOLD_META_KEY)
