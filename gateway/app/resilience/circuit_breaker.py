"""Redis-backed, per-model circuit breaker.

Every state transition happens inside a Lua script, so concurrent gateway workers/instances
can never interleave a read-modify-write (no GET-then-SET races).

Keys (per model):
    gateway:circuit:{model}:state             HASH  state, opened_at, last_failure_ts,
                                                    last_transition, last_transition_ts,
                                                    half_open_successes
    gateway:circuit:{model}:failures          ZSET  failures in the rolling window (score = ts)
    gateway:circuit:{model}:requests          ZSET  all outcomes in the rolling window
    gateway:circuit:{model}:latency           LIST  last N successful-request latencies (ms)
    gateway:circuit:{model}:half_open_probes  STR   in-flight HALF_OPEN probes (short TTL backstop)
    gateway:circuit:{model}:seq               STR   monotonic counter for unique ZSET members

ZSET members are ``"{ts}:{seq}:{kind}"``; the per-model sequence guarantees uniqueness even
when many events share a timestamp.

Transitions:
    CLOSED    -> OPEN       failures in window >= failure_threshold
    OPEN      -> HALF_OPEN  on the first acquire() after recovery_seconds
    HALF_OPEN -> CLOSED     after success_threshold successful probes
    HALF_OPEN -> OPEN       on any failure while half-open

The clock is supplied by the caller (ARGV) so tests can drive time deterministically. In a
multi-instance deployment instance clocks must be roughly synchronised (NTP); skew of a few
hundred ms only shifts window edges slightly.
"""

from __future__ import annotations

import logging
import math
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass
from enum import StrEnum
from typing import Any

from redis.asyncio import Redis

logger = logging.getLogger("gateway.circuit")


class CircuitState(StrEnum):
    CLOSED = "CLOSED"
    OPEN = "OPEN"
    HALF_OPEN = "HALF_OPEN"


@dataclass(frozen=True, slots=True)
class BreakerConfig:
    failure_threshold: int = 5
    recovery_seconds: float = 30.0
    window_seconds: float = 60.0
    half_open_max_probes: int = 1
    half_open_success_threshold: int = 1
    latency_sample_size: int = 200
    p95_min_samples: int = 20
    probe_ttl_seconds: int = 60
    state_ttl_seconds: int = 7 * 24 * 3600


@dataclass(frozen=True, slots=True)
class Permit:
    allowed: bool
    state: CircuitState
    is_probe: bool
    transition: str | None = None


@dataclass(frozen=True, slots=True)
class BreakerSnapshot:
    model: str
    state: CircuitState
    effective_state: CircuitState
    accepting: bool
    request_count: int
    success_count: int
    error_count: int
    rate_limit_count: int
    server_error_count: int
    timeout_count: int
    other_error_count: int
    error_rate: float | None
    p95_latency_ms: float | None
    p50_latency_ms: float | None
    sample_count: int
    p95_reliable: bool
    half_open_inflight: int
    opened_at: float | None
    last_failure_ts: float | None
    last_transition: str | None
    last_transition_ts: float | None
    window_seconds: float

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["state"] = self.state.value
        d["effective_state"] = self.effective_state.value
        return d


# KEYS: 1=state 2=half_open_probes
# ARGV: 1=now 2=recovery_seconds 3=max_probes 4=probe_ttl 5=state_ttl
_ACQUIRE = """
local state = redis.call('HGET', KEYS[1], 'state') or 'CLOSED'
local now = tonumber(ARGV[1])
local transition = ''
if state == 'CLOSED' then
  return {'CLOSED', 1, 0, ''}
end
if state == 'OPEN' then
  local opened = tonumber(redis.call('HGET', KEYS[1], 'opened_at') or '0')
  if now - opened < tonumber(ARGV[2]) then
    return {'OPEN', 0, 0, ''}
  end
  redis.call('HSET', KEYS[1], 'state', 'HALF_OPEN', 'last_transition', 'OPEN->HALF_OPEN',
             'last_transition_ts', ARGV[1], 'half_open_successes', 0)
  redis.call('EXPIRE', KEYS[1], tonumber(ARGV[5]))
  redis.call('DEL', KEYS[2])
  transition = 'OPEN->HALF_OPEN'
end
local inflight = redis.call('INCR', KEYS[2])
if inflight == 1 then
  redis.call('EXPIRE', KEYS[2], tonumber(ARGV[4]))
end
if inflight > tonumber(ARGV[3]) then
  redis.call('DECR', KEYS[2])
  return {'HALF_OPEN', 0, 0, transition}
end
return {'HALF_OPEN', 1, 1, transition}
"""

# KEYS: 1=state 2=requests 3=latency 4=half_open_probes 5=seq 6=failures
# ARGV: 1=now 2=window 3=latency_ms 4=sample_size 5=success_threshold 6=is_probe 7=state_ttl
_RECORD_SUCCESS = """
local now = tonumber(ARGV[1])
local window = tonumber(ARGV[2])
local seq = redis.call('INCR', KEYS[5])
redis.call('EXPIRE', KEYS[5], math.ceil(window * 2))
redis.call('ZADD', KEYS[2], now, ARGV[1] .. ':' .. seq .. ':ok')
redis.call('ZREMRANGEBYSCORE', KEYS[2], '-inf', '(' .. (now - window))
redis.call('EXPIRE', KEYS[2], math.ceil(window * 2))
redis.call('LPUSH', KEYS[3], ARGV[3])
redis.call('LTRIM', KEYS[3], 0, tonumber(ARGV[4]) - 1)
redis.call('EXPIRE', KEYS[3], tonumber(ARGV[7]))
local state = redis.call('HGET', KEYS[1], 'state') or 'CLOSED'
local transition = ''
if state == 'HALF_OPEN' and ARGV[6] == '1' then
  local inflight = tonumber(redis.call('GET', KEYS[4]) or '0')
  if inflight > 0 then redis.call('DECR', KEYS[4]) end
  local ok = redis.call('HINCRBY', KEYS[1], 'half_open_successes', 1)
  if ok >= tonumber(ARGV[5]) then
    redis.call('HSET', KEYS[1], 'state', 'CLOSED', 'last_transition', 'HALF_OPEN->CLOSED',
               'last_transition_ts', ARGV[1], 'half_open_successes', 0)
    redis.call('DEL', KEYS[6], KEYS[4])
    state = 'CLOSED'
    transition = 'HALF_OPEN->CLOSED'
  end
end
if redis.call('EXISTS', KEYS[1]) == 1 then redis.call('EXPIRE', KEYS[1], tonumber(ARGV[7])) end
return {state, transition}
"""

# KEYS: 1=state 2=requests 3=failures 4=half_open_probes 5=seq
# ARGV: 1=now 2=window 3=failure_threshold 4=kind 5=is_probe 6=state_ttl
_RECORD_FAILURE = """
local now = tonumber(ARGV[1])
local window = tonumber(ARGV[2])
local seq = redis.call('INCR', KEYS[5])
redis.call('EXPIRE', KEYS[5], math.ceil(window * 2))
local member = ARGV[1] .. ':' .. seq .. ':' .. ARGV[4]
local floor = '(' .. (now - window)
redis.call('ZADD', KEYS[2], now, member)
redis.call('ZREMRANGEBYSCORE', KEYS[2], '-inf', floor)
redis.call('EXPIRE', KEYS[2], math.ceil(window * 2))
redis.call('ZADD', KEYS[3], now, member)
redis.call('ZREMRANGEBYSCORE', KEYS[3], '-inf', floor)
redis.call('EXPIRE', KEYS[3], math.ceil(window * 2))
redis.call('HSET', KEYS[1], 'last_failure_ts', ARGV[1])
local state = redis.call('HGET', KEYS[1], 'state') or 'CLOSED'
local transition = ''
if state == 'HALF_OPEN' then
  if ARGV[5] == '1' then
    local inflight = tonumber(redis.call('GET', KEYS[4]) or '0')
    if inflight > 0 then redis.call('DECR', KEYS[4]) end
  end
  redis.call('HSET', KEYS[1], 'state', 'OPEN', 'opened_at', ARGV[1], 'last_transition', 'HALF_OPEN->OPEN',
             'last_transition_ts', ARGV[1], 'half_open_successes', 0)
  state = 'OPEN'
  transition = 'HALF_OPEN->OPEN'
elseif state == 'CLOSED' then
  if redis.call('ZCARD', KEYS[3]) >= tonumber(ARGV[3]) then
    redis.call('HSET', KEYS[1], 'state', 'OPEN', 'opened_at', ARGV[1], 'last_transition', 'CLOSED->OPEN',
               'last_transition_ts', ARGV[1])
    state = 'OPEN'
    transition = 'CLOSED->OPEN'
  end
end
redis.call('EXPIRE', KEYS[1], tonumber(ARGV[6]))
return {state, transition}
"""

# KEYS: 1=half_open_probes
_RELEASE_PROBE = """
local inflight = tonumber(redis.call('GET', KEYS[1]) or '0')
if inflight > 0 then return redis.call('DECR', KEYS[1]) end
return 0
"""


def _percentile(sorted_values: list[float], pct: float) -> float:
    """Nearest-rank percentile on an ascending list."""
    rank = max(1, math.ceil(pct / 100 * len(sorted_values)))
    return sorted_values[rank - 1]


class CircuitBreakerRegistry:
    """Per-model breakers sharing one Redis client and one set of registered Lua scripts."""

    PREFIX = "gateway:circuit:"

    def __init__(
        self,
        redis: Redis,
        config: BreakerConfig,
        clock: Callable[[], float] = time.time,
        on_transition: Callable[[str, str, dict[str, Any]], None] | None = None,
    ) -> None:
        self._redis = redis
        self.config = config
        self._clock = clock
        # Synchronous, non-blocking observer (e.g. the dashboard event publisher).
        self.on_transition = on_transition
        self._acquire = redis.register_script(_ACQUIRE)
        self._success = redis.register_script(_RECORD_SUCCESS)
        self._failure = redis.register_script(_RECORD_FAILURE)
        self._release = redis.register_script(_RELEASE_PROBE)

    def now(self) -> float:
        return self._clock()

    @classmethod
    def keys(cls, model: str) -> dict[str, str]:
        base = f"{cls.PREFIX}{model}"
        return {
            "state": f"{base}:state",
            "failures": f"{base}:failures",
            "requests": f"{base}:requests",
            "latency": f"{base}:latency",
            "half_open_probes": f"{base}:half_open_probes",
            "seq": f"{base}:seq",
        }

    def _log_transition(self, model: str, transition: str | None, **extra: Any) -> None:
        if transition:
            level = (
                logging.WARNING
                if transition.endswith("OPEN") and not transition.endswith("HALF_OPEN")
                else logging.INFO
            )
            logger.log(level, "circuit_transition", extra={"model": model, "transition": transition, **extra})
            if self.on_transition is not None:
                try:
                    self.on_transition(model, transition, extra)
                except Exception as exc:  # an observer must never break breaker bookkeeping
                    logger.error("circuit_observer_failed", extra={"error_type": type(exc).__name__})

    async def reset(self, model: str) -> None:
        await self._redis.delete(*self.keys(model).values())
        logger.info("circuit_reset", extra={"model": model})
        if self.on_transition is not None:
            try:
                self.on_transition(model, "RESET->CLOSED", {})
            except Exception as exc:
                logger.error("circuit_observer_failed", extra={"error_type": type(exc).__name__})

    async def acquire(self, model: str) -> Permit:
        k, c = self.keys(model), self.config
        state, allowed, probe, transition = await self._acquire(
            keys=[k["state"], k["half_open_probes"]],
            args=[
                repr(self.now()),
                c.recovery_seconds,
                c.half_open_max_probes,
                c.probe_ttl_seconds,
                c.state_ttl_seconds,
            ],
        )
        self._log_transition(model, transition or None)
        return Permit(bool(int(allowed)), CircuitState(state), bool(int(probe)), transition or None)

    async def record_success(self, model: str, latency_ms: float, *, is_probe: bool = False) -> CircuitState:
        k, c = self.keys(model), self.config
        state, transition = await self._success(
            keys=[k["state"], k["requests"], k["latency"], k["half_open_probes"], k["seq"], k["failures"]],
            args=[
                repr(self.now()),
                c.window_seconds,
                round(latency_ms, 2),
                c.latency_sample_size,
                c.half_open_success_threshold,
                "1" if is_probe else "0",
                c.state_ttl_seconds,
            ],
        )
        self._log_transition(model, transition or None)
        return CircuitState(state)

    async def record_failure(self, model: str, kind: str, *, is_probe: bool = False) -> CircuitState:
        k, c = self.keys(model), self.config
        state, transition = await self._failure(
            keys=[k["state"], k["requests"], k["failures"], k["half_open_probes"], k["seq"]],
            args=[
                repr(self.now()),
                c.window_seconds,
                c.failure_threshold,
                kind,
                "1" if is_probe else "0",
                c.state_ttl_seconds,
            ],
        )
        self._log_transition(model, transition or None, kind=kind)
        return CircuitState(state)

    async def release_probe(self, model: str) -> None:
        await self._release(keys=[self.keys(model)["half_open_probes"]])

    async def snapshot(self, model: str) -> BreakerSnapshot:
        """Read-only view of a breaker (does not mutate state)."""
        k, c = self.keys(model), self.config
        now = self.now()
        floor = now - c.window_seconds
        pipe = self._redis.pipeline(transaction=False)
        pipe.hgetall(k["state"])
        pipe.zrangebyscore(k["requests"], floor, "+inf")
        pipe.lrange(k["latency"], 0, -1)
        pipe.get(k["half_open_probes"])
        state_h, requests, latencies, inflight = await pipe.execute()

        state = CircuitState(state_h.get("state", "CLOSED"))
        opened_at = float(state_h["opened_at"]) if "opened_at" in state_h else None
        effective = state
        if state is CircuitState.OPEN and opened_at is not None and now - opened_at >= c.recovery_seconds:
            effective = CircuitState.HALF_OPEN  # next acquire() will transition and admit a probe

        kinds = {"ok": 0, "429": 0, "5xx": 0, "timeout": 0, "other": 0}
        for member in requests:
            kind = member.rsplit(":", 1)[-1]
            kinds[kind if kind in kinds else "other"] += 1
        total = len(requests)
        errors = total - kinds["ok"]
        samples = sorted(float(x) for x in latencies)
        n = len(samples)
        reliable = n >= c.p95_min_samples
        return BreakerSnapshot(
            model=model,
            state=state,
            effective_state=effective,
            accepting=effective is not CircuitState.OPEN,
            request_count=total,
            success_count=kinds["ok"],
            error_count=errors,
            rate_limit_count=kinds["429"],
            server_error_count=kinds["5xx"],
            timeout_count=kinds["timeout"],
            other_error_count=kinds["other"],
            error_rate=round(errors / total, 4) if total else None,
            p95_latency_ms=round(_percentile(samples, 95), 1) if reliable else None,
            p50_latency_ms=round(_percentile(samples, 50), 1) if n else None,
            sample_count=n,
            p95_reliable=reliable,
            half_open_inflight=int(inflight or 0),
            opened_at=opened_at,
            last_failure_ts=float(state_h["last_failure_ts"]) if "last_failure_ts" in state_h else None,
            last_transition=state_h.get("last_transition"),
            last_transition_ts=float(state_h["last_transition_ts"]) if "last_transition_ts" in state_h else None,
            window_seconds=c.window_seconds,
        )

    async def effective_states(self, models: list[str]) -> dict[str, CircuitState]:
        """One round-trip read of every model's effective state (used on the routing hot path).

        An OPEN breaker whose recovery period has elapsed is reported as HALF_OPEN so the
        router keeps it eligible; ``acquire`` then performs the atomic transition.
        """
        pipe = self._redis.pipeline(transaction=False)
        for m in models:
            pipe.hmget(self.keys(m)["state"], "state", "opened_at")
        rows = await pipe.execute()
        now = self.now()
        result: dict[str, CircuitState] = {}
        for model, (state, opened_at) in zip(models, rows, strict=True):
            st = CircuitState(state or "CLOSED")
            if (
                st is CircuitState.OPEN
                and opened_at is not None
                and now - float(opened_at) >= self.config.recovery_seconds
            ):
                st = CircuitState.HALF_OPEN
            result[model] = st
        return result

    async def snapshots(self, models: list[str]) -> dict[str, BreakerSnapshot]:
        return {m: await self.snapshot(m) for m in models}
