"""Failover executor and streaming relay, with scriptable fake providers and real Redis."""

from __future__ import annotations

import pytest
from redis.asyncio import Redis

from app.core.complexity import HeuristicComplexityClassifier
from app.core.exceptions import (
    InvalidRequestError,
    ProviderNetworkError,
    ProviderTimeoutError,
    ProviderUnavailableError,
    RateLimitedError,
)
from app.core.fallback import AllProvidersFailedError, AllProvidersRateLimitedError, FallbackExecutor
from app.providers.base import SSEEvent, Usage
from app.providers.registry import ProviderRegistry
from app.resilience.circuit_breaker import BreakerConfig, CircuitBreakerRegistry, CircuitState
from app.resilience.redis_store import ThresholdStore
from app.schemas.openai import ChatCompletionRequest
from app.services.inference import InferenceService
from app.services.telemetry import MemoryTelemetrySink
from tests.conftest import (
    BACKUP,
    BALANCED,
    FAST,
    FRONTIER,
    FakeClock,
    FakeProvider,
    FakeStream,
    chunk,
    make_settings,
    standard_configs,
)

pytestmark = pytest.mark.redis
CHAIN = [FAST, BALANCED, BACKUP]


def err429(m: str) -> RateLimitedError:
    return RateLimitedError("rate limited", model=m, upstream_status=429)


def err503(m: str) -> ProviderUnavailableError:
    return ProviderUnavailableError("down", model=m, upstream_status=503)


class Env:
    def __init__(self, redis: Redis, clock: FakeClock, *, max_attempts: int = 3, threshold: int = 5) -> None:
        self.providers = {c.model_id: FakeProvider(c) for c in standard_configs()}
        self.registry = ProviderRegistry(self.providers.values())
        self.breakers = CircuitBreakerRegistry(
            redis, BreakerConfig(failure_threshold=threshold, recovery_seconds=30), clock=clock
        )
        self.executor = FallbackExecutor(
            self.registry, self.breakers, max_attempts=max_attempts, base_delay=0.0, max_delay=0.0
        )

    def script(self, model: str, *outcomes: object) -> FakeProvider:
        self.providers[model].outcomes = list(outcomes)
        return self.providers[model]


@pytest.fixture
def env(redis: Redis, clock: FakeClock) -> Env:
    return Env(redis, clock)


async def test_429_causes_fallback(env: Env) -> None:
    fast = env.script(FAST, err429(FAST))
    _, meta = await env.executor.execute_chat(CHAIN, {"messages": []})
    assert meta.config.model_id == BALANCED
    assert fast.calls == 1  # 429 is not retried on the same provider
    assert [a.outcome for a in meta.attempts] == ["error", "success"]
    assert "upstream_rate_limited" in meta.fallback_reason()
    snap = await env.breakers.snapshot(FAST)
    assert snap.rate_limit_count == 1


async def test_503_causes_fallback_after_bounded_retry(env: Env) -> None:
    fast = env.script(FAST, err503(FAST))
    _, meta = await env.executor.execute_chat(CHAIN, {"messages": []})
    assert meta.config.model_id == BALANCED
    assert fast.calls == 2  # 1 attempt + max_retries=1
    assert (await env.breakers.snapshot(FAST)).server_error_count == 2


async def test_retry_recovers_on_same_provider(env: Env) -> None:
    fast = env.script(FAST, err503(FAST), None)
    _, meta = await env.executor.execute_chat(CHAIN, {"messages": []})
    assert meta.config.model_id == FAST and fast.calls == 2


async def test_timeout_causes_fallback(env: Env) -> None:
    env.script(FAST, ProviderTimeoutError("slow", model=FAST))
    _, meta = await env.executor.execute_chat(CHAIN, {"messages": []})
    assert meta.config.model_id == BALANCED
    assert (await env.breakers.snapshot(FAST)).timeout_count >= 1


async def test_permanent_400_no_retry_no_fallback(env: Env) -> None:
    fast = env.script(FAST, InvalidRequestError("bad", model=FAST, upstream_status=400))
    with pytest.raises(InvalidRequestError):
        await env.executor.execute_chat(CHAIN, {"messages": []})
    assert fast.calls == 1
    assert env.providers[BALANCED].calls == 0
    snap = await env.breakers.snapshot(FAST)
    assert snap.request_count == 0  # client errors do not count against provider health


async def test_no_duplicate_provider_attempts(env: Env) -> None:
    for m in CHAIN:
        env.script(m, err429(m))
    with pytest.raises(AllProvidersRateLimitedError) as ei:
        await env.executor.execute_chat([FAST, FAST, BALANCED, FAST, BACKUP, BALANCED], {"messages": []})
    assert [p.calls for p in env.providers.values()] == [1, 1, 0, 1]
    assert ei.value.http_status == 429
    assert len(ei.value.attempts) == 3


async def test_bounded_attempts_no_infinite_loop(redis: Redis, clock: FakeClock) -> None:
    env = Env(redis, clock, max_attempts=2)
    for m in (FAST, BALANCED, FRONTIER, BACKUP):
        env.script(m, ProviderNetworkError("net", model=m))
    with pytest.raises(AllProvidersFailedError) as ei:
        await env.executor.execute_chat([FAST, BALANCED, FRONTIER, BACKUP], {"messages": []})
    assert ei.value.http_status == 503
    called = [m for m, p in env.providers.items() if p.calls]
    assert called == [FAST, BALANCED]


async def test_open_circuit_is_skipped(env: Env) -> None:
    for _ in range(5):
        await env.breakers.record_failure(FAST, "5xx")
    _, meta = await env.executor.execute_chat(CHAIN, {"messages": []})
    assert env.providers[FAST].calls == 0
    assert meta.attempts[0].outcome == "skipped"
    assert meta.config.model_id == BALANCED


async def test_repeated_429_opens_circuit_then_reroutes(env: Env) -> None:
    env.script(FAST, err429(FAST))
    for _ in range(5):
        await env.executor.execute_chat(CHAIN, {"messages": []})
    assert (await env.breakers.snapshot(FAST)).state is CircuitState.OPEN
    calls_before = env.providers[FAST].calls
    await env.executor.execute_chat(CHAIN, {"messages": []})
    assert env.providers[FAST].calls == calls_before  # no longer even attempted


async def test_half_open_probe_success_closes(env: Env, clock: FakeClock) -> None:
    for _ in range(5):
        await env.breakers.record_failure(FAST, "5xx")
    clock.advance(31)
    _, meta = await env.executor.execute_chat(CHAIN, {"messages": []})
    assert meta.config.model_id == FAST and meta.permit.is_probe
    assert (await env.breakers.snapshot(FAST)).state is CircuitState.CLOSED


async def test_half_open_probe_is_not_retried(env: Env, clock: FakeClock) -> None:
    for _ in range(5):
        await env.breakers.record_failure(FAST, "5xx")
    clock.advance(31)
    fast = env.script(FAST, err503(FAST))
    _, meta = await env.executor.execute_chat(CHAIN, {"messages": []})
    assert fast.calls == 1
    assert meta.config.model_id == BALANCED
    assert (await env.breakers.snapshot(FAST)).state is CircuitState.OPEN


# ----------------------------------------------------------------------------- streaming
async def test_stream_falls_back_before_first_chunk(env: Env) -> None:
    env.script(FAST, err429(FAST))
    opened = await env.executor.open_stream(CHAIN, {"messages": []})
    assert opened.meta.config.model_id == BALANCED
    await opened.stream.aclose()


async def test_stream_failure_before_first_event_falls_back(env: Env) -> None:
    broken = FakeStream([SSEEvent(chunk(FAST, "x"))], fail_after=0, error=ProviderNetworkError("reset", model=FAST))
    env.script(FAST, broken)
    opened = await env.executor.open_stream(CHAIN, {"messages": []})
    assert opened.meta.config.model_id == BALANCED
    assert broken.closed
    await opened.stream.aclose()


def make_service(env: Env, redis: Redis, sink: MemoryTelemetrySink) -> InferenceService:
    return InferenceService(
        settings=make_settings(),
        registry=env.registry,
        breakers=env.breakers,
        thresholds=ThresholdStore(redis, 0.55),
        classifier=HeuristicComplexityClassifier(),
        executor=env.executor,
        telemetry=sink,
    )


def req(stream: bool = True) -> ChatCompletionRequest:
    return ChatCompletionRequest(model="auto", messages=[{"role": "user", "content": "What is HTTP?"}], stream=stream)


async def test_stream_failure_after_first_chunk_does_not_switch(env: Env, redis: Redis) -> None:
    events = [SSEEvent(chunk(FAST, "partial")), SSEEvent(chunk(FAST, "more")), SSEEvent("[DONE]")]
    stream = FakeStream(events, fail_after=1, error=ProviderNetworkError("reset", model=FAST))
    env.script(FAST, stream)
    sink = MemoryTelemetrySink()
    service = make_service(env, redis, sink)
    result = await service.stream("00000000-0000-0000-0000-0000000000aa", req())
    body = b"".join([part async for part in result.body]).decode()

    assert "partial" in body and "more" not in body
    assert "Upstream stream interrupted" in body
    assert body.endswith("data: [DONE]\n\n")
    assert env.providers[BALANCED].calls == 0  # never switched mid-stream
    assert stream.closed
    rec = sink.records[-1]
    assert rec.streaming and not rec.success and rec.error_type == "upstream_network_error"
    assert (await env.breakers.snapshot(FAST)).error_count == 1


async def test_stream_success_relays_in_order_with_usage(env: Env, redis: Redis) -> None:
    usage_chunk = '{"id":"x","choices":[],"usage":{"prompt_tokens":7,"completion_tokens":3,"total_tokens":10}}'
    events = [SSEEvent(chunk(FAST, "one")), SSEEvent(chunk(FAST, "two")), SSEEvent(usage_chunk), SSEEvent("[DONE]")]
    env.script(FAST, FakeStream(events))
    sink = MemoryTelemetrySink()
    service = make_service(env, redis, sink)
    result = await service.stream("00000000-0000-0000-0000-0000000000ab", req())
    body = b"".join([part async for part in result.body]).decode()

    assert body.index("one") < body.index("two") < body.index("gateway-usage") < body.index("[DONE]")
    assert '"usage"' not in body.split(": gateway-usage")[0]  # usage-only chunk hidden unless requested
    assert body.count("[DONE]") == 1
    rec = sink.records[-1]
    assert rec.success and (rec.input_tokens, rec.output_tokens) == (7, 3)
    assert rec.simulated_savings is not None and rec.simulated_savings > 0
    assert rec.time_to_first_token_ms is not None


async def test_stream_client_disconnect_releases_resources(env: Env, redis: Redis) -> None:
    events = [SSEEvent(chunk(FAST, str(i))) for i in range(10)] + [SSEEvent("[DONE]")]
    stream = FakeStream(events)
    env.script(FAST, stream)
    sink = MemoryTelemetrySink()
    service = make_service(env, redis, sink)
    result = await service.stream("00000000-0000-0000-0000-0000000000ac", req())
    gen = result.body
    await gen.__anext__()  # client receives one chunk then disconnects
    await gen.aclose()
    assert stream.closed
    rec = sink.records[-1]
    assert rec.http_status == 499 and rec.error_type == "client_disconnected" and not rec.success


async def test_missing_usage_is_never_invented(env: Env, redis: Redis) -> None:
    from app.providers.base import ProviderResponse
    from tests.conftest import completion

    env.script(FAST, ProviderResponse(completion(FAST, usage=None), 5.0, None))
    sink = MemoryTelemetrySink()
    service = make_service(env, redis, sink)
    result = await service.chat("00000000-0000-0000-0000-0000000000ad", req(stream=False))
    assert "X-Gateway-Savings-USD" not in result.headers
    rec = sink.records[-1]
    assert rec.input_tokens is None and rec.simulated_total_cost is None and rec.simulated_savings is None


async def test_savings_computed_from_real_usage(env: Env, redis: Redis) -> None:
    from app.providers.base import ProviderResponse
    from tests.conftest import completion

    env.script(FAST, ProviderResponse(completion(FAST), 5.0, Usage(1000, 1000)))
    service = make_service(env, redis, MemoryTelemetrySink())
    result = await service.chat("00000000-0000-0000-0000-0000000000ae", req(stream=False))
    # frontier (3 + 12) - fast (0.15 + 0.45) per 1M tokens, for 1000 + 1000 tokens
    assert float(result.headers["X-Gateway-Savings-USD"]) == pytest.approx((3.0 + 12.0 - 0.15 - 0.45) / 1000)
