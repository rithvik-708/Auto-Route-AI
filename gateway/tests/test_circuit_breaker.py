"""Redis-backed circuit breaker: transitions, rolling window, metrics, concurrency."""

from __future__ import annotations

import asyncio

import pytest
from redis.asyncio import Redis

from app.resilience.circuit_breaker import BreakerConfig, CircuitBreakerRegistry, CircuitState
from tests.conftest import FakeClock

pytestmark = pytest.mark.redis

M = "test/model"
CONFIG = BreakerConfig(
    failure_threshold=3,
    recovery_seconds=30,
    window_seconds=60,
    half_open_max_probes=1,
    half_open_success_threshold=1,
    latency_sample_size=50,
    p95_min_samples=5,
)


@pytest.fixture
def breakers(redis: Redis, clock: FakeClock) -> CircuitBreakerRegistry:
    return CircuitBreakerRegistry(redis, CONFIG, clock=clock)


async def trip(b: CircuitBreakerRegistry, n: int = CONFIG.failure_threshold) -> None:
    for _ in range(n):
        await b.record_failure(M, "5xx")


async def test_starts_closed(breakers: CircuitBreakerRegistry) -> None:
    snap = await breakers.snapshot(M)
    assert snap.state is CircuitState.CLOSED
    assert snap.accepting
    permit = await breakers.acquire(M)
    assert permit.allowed and not permit.is_probe


async def test_opens_after_configured_failures(breakers: CircuitBreakerRegistry) -> None:
    await trip(breakers, CONFIG.failure_threshold - 1)
    assert (await breakers.snapshot(M)).state is CircuitState.CLOSED
    assert await breakers.record_failure(M, "429") is CircuitState.OPEN
    snap = await breakers.snapshot(M)
    assert snap.state is CircuitState.OPEN
    assert snap.last_transition == "CLOSED->OPEN"
    assert not (await breakers.acquire(M)).allowed


async def test_failures_outside_window_do_not_count(breakers: CircuitBreakerRegistry, clock: FakeClock) -> None:
    await trip(breakers, 2)
    clock.advance(CONFIG.window_seconds + 1)
    await breakers.record_failure(M, "5xx")
    assert (await breakers.snapshot(M)).state is CircuitState.CLOSED


async def test_half_open_after_recovery_timeout(breakers: CircuitBreakerRegistry, clock: FakeClock) -> None:
    await trip(breakers)
    clock.advance(CONFIG.recovery_seconds - 1)
    assert not (await breakers.acquire(M)).allowed
    clock.advance(2)
    assert (await breakers.snapshot(M)).effective_state is CircuitState.HALF_OPEN
    permit = await breakers.acquire(M)
    assert permit.allowed and permit.is_probe
    assert permit.transition == "OPEN->HALF_OPEN"
    assert (await breakers.snapshot(M)).state is CircuitState.HALF_OPEN


async def test_successful_probe_closes(breakers: CircuitBreakerRegistry, clock: FakeClock) -> None:
    await trip(breakers)
    clock.advance(CONFIG.recovery_seconds)
    permit = await breakers.acquire(M)
    assert await breakers.record_success(M, 100.0, is_probe=permit.is_probe) is CircuitState.CLOSED
    snap = await breakers.snapshot(M)
    assert snap.state is CircuitState.CLOSED
    assert snap.last_transition == "HALF_OPEN->CLOSED"
    # The failure history was cleared, so one new failure must not immediately re-open.
    await breakers.record_failure(M, "5xx")
    assert (await breakers.snapshot(M)).state is CircuitState.CLOSED


async def test_failed_probe_reopens(breakers: CircuitBreakerRegistry, clock: FakeClock) -> None:
    await trip(breakers)
    clock.advance(CONFIG.recovery_seconds)
    permit = await breakers.acquire(M)
    assert await breakers.record_failure(M, "timeout", is_probe=permit.is_probe) is CircuitState.OPEN
    snap = await breakers.snapshot(M)
    assert snap.last_transition == "HALF_OPEN->OPEN"
    assert snap.half_open_inflight == 0
    # Recovery timer restarted from the failed probe.
    clock.advance(CONFIG.recovery_seconds - 1)
    assert not (await breakers.acquire(M)).allowed


async def test_half_open_limits_probes(breakers: CircuitBreakerRegistry, clock: FakeClock) -> None:
    await trip(breakers)
    clock.advance(CONFIG.recovery_seconds)
    first, second = await breakers.acquire(M), await breakers.acquire(M)
    assert first.allowed and not second.allowed
    await breakers.release_probe(M)  # e.g. client disconnected mid-probe
    assert (await breakers.acquire(M)).allowed


async def test_concurrent_failures_single_transition(breakers: CircuitBreakerRegistry, clock: FakeClock) -> None:
    states = await asyncio.gather(*(breakers.record_failure(M, "5xx") for _ in range(50)))
    assert states.count(CircuitState.OPEN) == 50 - (CONFIG.failure_threshold - 1)
    snap = await breakers.snapshot(M)
    assert snap.state is CircuitState.OPEN
    assert snap.error_count == 50  # no lost updates
    assert snap.last_transition == "CLOSED->OPEN"
    assert snap.opened_at == clock()


async def test_concurrent_half_open_acquires_admit_exactly_max_probes(redis: Redis, clock: FakeClock) -> None:
    b = CircuitBreakerRegistry(
        redis, BreakerConfig(failure_threshold=1, recovery_seconds=1, half_open_max_probes=3), clock=clock
    )
    await b.record_failure(M, "5xx")
    clock.advance(2)
    permits = await asyncio.gather(*(b.acquire(M) for _ in range(40)))
    assert sum(p.allowed for p in permits) == 3
    assert sum(p.transition == "OPEN->HALF_OPEN" for p in permits) == 1


async def test_two_registries_share_state(redis: Redis, clock: FakeClock) -> None:
    """Two gateway instances (two registries on one Redis) see the same breaker."""
    a = CircuitBreakerRegistry(redis, CONFIG, clock=clock)
    b = CircuitBreakerRegistry(redis, CONFIG, clock=clock)
    await trip(a)
    assert not (await b.acquire(M)).allowed


async def test_models_are_independent(breakers: CircuitBreakerRegistry) -> None:
    await trip(breakers)
    assert (await breakers.acquire("test/other")).allowed


async def test_metrics_and_p95(breakers: CircuitBreakerRegistry) -> None:
    for ms in (100, 200, 300, 400):
        await breakers.record_success(M, ms)
    snap = await breakers.snapshot(M)
    assert snap.sample_count == 4
    assert snap.p95_latency_ms is None and not snap.p95_reliable  # too few samples to claim p95
    for ms in range(500, 2100, 100):
        await breakers.record_success(M, ms)
    await breakers.record_failure(M, "429")
    await breakers.record_failure(M, "timeout")
    snap = await breakers.snapshot(M)
    assert snap.p95_reliable and snap.sample_count == 20
    assert snap.p95_latency_ms == 1900.0
    assert (snap.success_count, snap.rate_limit_count, snap.timeout_count) == (20, 1, 1)
    assert snap.error_rate == round(2 / 22, 4)
    assert snap.last_failure_ts is not None


async def test_latency_sample_is_bounded(breakers: CircuitBreakerRegistry) -> None:
    for i in range(CONFIG.latency_sample_size + 25):
        await breakers.record_success(M, float(i))
    assert (await breakers.snapshot(M)).sample_count == CONFIG.latency_sample_size


async def test_keys_namespaced_and_expire(breakers: CircuitBreakerRegistry, redis: Redis) -> None:
    await breakers.record_failure(M, "5xx")
    await breakers.record_success(M, 10)
    keys = breakers.keys(M)
    for name in ("state", "failures", "requests", "latency"):
        assert keys[name] == f"gateway:circuit:{M}:{name}"
        assert await redis.ttl(keys[name]) > 0, name


async def test_reset(breakers: CircuitBreakerRegistry) -> None:
    await trip(breakers)
    await breakers.reset(M)
    assert (await breakers.snapshot(M)).state is CircuitState.CLOSED
