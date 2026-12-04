"""Redis connection management and the dynamic routing-threshold store.

Redis is the shared source of truth for circuit-breaker state, chaos rules and the routing
threshold, so several gateway instances behave consistently.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from enum import StrEnum

from redis.asyncio import Redis

logger = logging.getLogger("gateway.redis")

THRESHOLD_KEY = "gateway:routing:threshold"
THRESHOLD_META_KEY = "gateway:routing:threshold_meta"
MODE_KEY = "gateway:routing:mode"


class RoutingMode(StrEnum):
    ADAPTIVE = "adaptive"
    MANUAL = "manual"


# KEYS: threshold, meta, mode   ARGV: expected, new, meta k1, v1, k2, v2, ...
_COMPARE_AND_SET = """
if redis.call('GET', KEYS[3]) == 'manual' then return 'manual' end
local cur = redis.call('GET', KEYS[1])
if cur and math.abs(tonumber(cur) - tonumber(ARGV[1])) > 1e-9 then return 'conflict' end
redis.call('SET', KEYS[1], ARGV[2])
for i = 3, #ARGV, 2 do redis.call('HSET', KEYS[2], ARGV[i], ARGV[i + 1]) end
return 'ok'
"""


def _parse_threshold(raw: str | None) -> float | None:
    if raw is None:
        return None
    try:
        value = float(raw)
    except ValueError:
        return None
    return value if 0.0 <= value <= 1.0 else None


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

    def __init__(self, redis: Redis, default: float, *, clock: Callable[[], float] = time.time) -> None:
        self._redis = redis
        self._clock = clock
        self.default = default
        self._cas = redis.register_script(_COMPARE_AND_SET)

    async def seed(self) -> bool:
        """Initialise the threshold only if absent (never clobbers a tuned value)."""
        created = await self._redis.set(THRESHOLD_KEY, repr(self.default), nx=True)
        if created:
            await self._redis.hset(THRESHOLD_META_KEY, mapping={"updated_at": self._clock(), "source": "default"})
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
        pipe.hset(THRESHOLD_META_KEY, mapping={"updated_at": self._clock(), "source": source})
        await pipe.execute()
        logger.info("threshold_updated", extra={"threshold": value, "source": source})
        return value

    async def meta(self) -> dict[str, str]:
        return await self._redis.hgetall(THRESHOLD_META_KEY)

    # ------------------------------------------------------------------ Day 2: modes + adaptive updates
    async def mode(self) -> RoutingMode:
        raw = await self._redis.get(MODE_KEY)
        return RoutingMode.MANUAL if raw == RoutingMode.MANUAL.value else RoutingMode.ADAPTIVE

    async def set_manual(self, value: float, *, reason: str = "Manual override") -> float | None:
        """Pin the threshold and switch to manual mode atomically. Returns the previous value."""
        if not 0.0 <= value <= 1.0:
            raise ValueError("threshold must be within [0, 1]")
        now = self._clock()
        pipe = self._redis.pipeline(transaction=True)
        pipe.get(THRESHOLD_KEY)
        pipe.set(THRESHOLD_KEY, repr(value))
        pipe.set(MODE_KEY, RoutingMode.MANUAL.value)
        pipe.hset(
            THRESHOLD_META_KEY,
            mapping={
                "updated_at": now,
                "source": "manual",
                "last_adjustment_reason": reason[:200],
                "last_adjustment_at": now,
            },
        )
        previous_raw, *_ = await pipe.execute()
        previous = _parse_threshold(previous_raw)
        if previous is not None:
            await self._redis.hset(THRESHOLD_META_KEY, "previous_threshold", repr(previous))
        logger.info("threshold_manual_override", extra={"threshold": value})
        return previous

    async def set_adaptive(self, *, eval_marker: int) -> None:
        """Resume adaptive updates. The quality window restarts after ``eval_marker`` so evaluations
        gathered under the manual threshold do not trigger an immediate adjustment."""
        pipe = self._redis.pipeline(transaction=True)
        pipe.set(MODE_KEY, RoutingMode.ADAPTIVE.value)
        pipe.hset(THRESHOLD_META_KEY, mapping={"eval_marker": eval_marker, "mode_changed_at": self._clock()})
        await pipe.execute()
        logger.info("routing_adaptive_mode_resumed", extra={"eval_marker": eval_marker})

    async def compare_and_set(self, *, expected: float, new: float, meta: dict[str, str | float | int]) -> str:
        """Adaptive update: applied only if the threshold is still ``expected`` and mode is adaptive.

        Returns ``ok``, ``conflict`` (someone else changed it) or ``manual``.
        """
        if not 0.0 <= new <= 1.0:
            raise ValueError("threshold must be within [0, 1]")
        args: list[str | float | int] = [repr(expected), repr(new)]
        for k, v in meta.items():
            args.extend([k, v])
        return str(await self._cas(keys=[THRESHOLD_KEY, THRESHOLD_META_KEY, MODE_KEY], args=args))

    async def note_observation(self, *, average: float | None, count: int) -> None:
        """Record the latest window the controller looked at (dashboard display only)."""
        await self._redis.hset(
            THRESHOLD_META_KEY,
            mapping={
                "observed_average": "" if average is None else repr(round(average, 4)),
                "observed_count": count,
                "observed_at": self._clock(),
            },
        )
