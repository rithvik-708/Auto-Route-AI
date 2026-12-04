"""Automatic failover across the router's candidate chain.

For each candidate (in order, each at most once, bounded by ``max_attempts`` upstream calls):

  1. ask the circuit breaker for a permit (OPEN → skip; HALF_OPEN → probe slot or skip)
  2. call the provider with bounded retry (retryable errors only)
  3. on success record it in the breaker and return
  4. on failure normalise → record in the breaker → fall back if the error allows it

Non-fallbackable errors (HTTP 400, upstream auth failures) abort immediately. For streaming,
"success" here means the first upstream event arrived; after that the caller owns the stream
and must never switch providers (the client may already have partial output).
"""

from __future__ import annotations

import logging
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any, ClassVar, TypeVar

import anyio

from app.core.exceptions import (
    GatewayError,
    MalformedResponseError,
    ProviderError,
)
from app.providers.base import InferenceProvider, ProviderConfig, ProviderResponse, ProviderStream, SSEEvent
from app.providers.registry import ProviderRegistry
from app.resilience.circuit_breaker import CircuitBreakerRegistry, Permit
from app.resilience.retry import RetryPolicy, call_with_retry

logger = logging.getLogger("gateway.fallback")
T = TypeVar("T")


class AllProvidersFailedError(GatewayError):
    http_status = 503
    error_type = "service_unavailable"
    code = "all_providers_failed"

    def __init__(self, message: str, attempts: list[Attempt], last_error: ProviderError | None) -> None:
        super().__init__(message)
        self.attempts = attempts
        self.last_error = last_error


class AllProvidersRateLimitedError(AllProvidersFailedError):
    http_status = 429
    error_type = "rate_limit_error"
    code = "all_providers_rate_limited"


@dataclass(slots=True)
class Attempt:
    model: str
    tier: str
    outcome: str  # success | error | skipped
    error_code: str | None = None
    detail: str | None = None
    latency_ms: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "model": self.model,
            "tier": self.tier,
            "outcome": self.outcome,
            "error_code": self.error_code,
            "detail": self.detail,
            "latency_ms": self.latency_ms,
        }


@dataclass(slots=True)
class ExecutionMeta:
    config: ProviderConfig
    permit: Permit
    attempts: list[Attempt] = field(default_factory=list)

    @property
    def upstream_calls(self) -> int:
        return sum(1 for a in self.attempts if a.outcome != "skipped")

    def fallback_reason(self) -> str | None:
        failed = [a for a in self.attempts if a.outcome != "success"]
        if not failed:
            return None
        return "; ".join(f"{a.model}: {a.error_code or a.outcome}" for a in failed)


@dataclass(slots=True)
class OpenedStream:
    meta: ExecutionMeta
    stream: ProviderStream
    events: AsyncIterator[SSEEvent]
    first_event: SSEEvent
    started_at: float
    first_event_at: float


class FallbackExecutor:
    PERMIT_DENIED: ClassVar[str] = "circuit_open"

    def __init__(
        self,
        registry: ProviderRegistry,
        breakers: CircuitBreakerRegistry,
        *,
        max_attempts: int,
        base_delay: float,
        max_delay: float,
    ) -> None:
        self._registry = registry
        self._breakers = breakers
        self._max_attempts = max_attempts
        self._base_delay = base_delay
        self._max_delay = max_delay

    def _policy(self, cfg: ProviderConfig, permit: Permit) -> RetryPolicy:
        # Probes are single-shot: a failed probe must reopen the breaker, not be retried.
        retries = 0 if permit.is_probe else cfg.max_retries
        return RetryPolicy(max_retries=retries, base_delay=self._base_delay, max_delay=self._max_delay)

    async def _release(self, model: str, permit: Permit) -> None:
        if permit.is_probe:
            with anyio.CancelScope(shield=True):
                await self._breakers.release_probe(model)

    async def _record_failure(self, model: str, exc: ProviderError, permit: Permit) -> None:
        if exc.counts_toward_breaker:
            await self._breakers.record_failure(model, exc.breaker_kind, is_probe=permit.is_probe)
        else:
            await self._release(model, permit)

    async def _run(
        self,
        candidates: list[str],
        attempt_fn: Callable[[InferenceProvider, Permit], Awaitable[T]],
    ) -> tuple[T, ExecutionMeta]:
        attempts: list[Attempt] = []
        tried: set[str] = set()
        last_error: ProviderError | None = None
        upstream_calls = 0

        for model in candidates:
            if model in tried:
                continue  # never call the same provider twice for one request
            if upstream_calls >= self._max_attempts:
                break
            tried.add(model)
            provider = self._registry.get(model)
            if provider is None:
                continue
            cfg = provider.config
            permit = await self._breakers.acquire(model)
            if not permit.allowed:
                attempts.append(Attempt(model, cfg.tier.value, "skipped", self.PERMIT_DENIED, permit.state.value))
                logger.info("provider_skipped", extra={"model": model, "state": permit.state.value})
                continue

            upstream_calls += 1
            start = time.perf_counter()

            async def on_retry(exc: ProviderError, attempt: int, _model: str = model) -> None:
                if exc.counts_toward_breaker:
                    await self._breakers.record_failure(_model, exc.breaker_kind, is_probe=False)

            try:
                logger.info(
                    "provider_invocation", extra={"model": model, "tier": cfg.tier.value, "probe": permit.is_probe}
                )
                result = await call_with_retry(
                    lambda p=provider, pm=permit: attempt_fn(p, pm),
                    self._policy(cfg, permit),
                    model=model,
                    on_retry=on_retry,
                )
            except ProviderError as exc:
                elapsed = round((time.perf_counter() - start) * 1000, 2)
                await self._record_failure(model, exc, permit)
                attempts.append(Attempt(model, cfg.tier.value, "error", exc.code, exc.message, elapsed))
                logger.warning(
                    "provider_failed",
                    extra={
                        "model": model,
                        "error_code": exc.code,
                        "upstream_status": exc.upstream_status,
                        "latency_ms": elapsed,
                        "fallbackable": exc.fallbackable,
                    },
                )
                if not exc.fallbackable:
                    raise
                last_error = exc
                continue
            except BaseException:
                # Cancellation / client disconnect / unexpected bug: never leak a probe slot.
                await self._release(model, permit)
                raise

            elapsed = round((time.perf_counter() - start) * 1000, 2)
            attempts.append(Attempt(model, cfg.tier.value, "success", latency_ms=elapsed))
            if len(attempts) > 1:
                logger.warning(
                    "fallback_succeeded", extra={"model": model, "attempts": [a.to_dict() for a in attempts]}
                )
            return result, ExecutionMeta(cfg, permit, attempts)

        called = [a for a in attempts if a.outcome == "error"]
        summary = "; ".join(f"{a.model}: {a.error_code}" for a in attempts) or "no candidates"
        logger.error("all_providers_failed", extra={"attempts": [a.to_dict() for a in attempts]})
        if called and all(a.error_code == "upstream_rate_limited" for a in called):
            raise AllProvidersRateLimitedError(
                f"All eligible providers are rate limited ({summary})", attempts, last_error
            )
        raise AllProvidersFailedError(f"All eligible providers failed ({summary})", attempts, last_error)

    async def execute_chat(
        self, candidates: list[str], payload: dict[str, Any]
    ) -> tuple[ProviderResponse, ExecutionMeta]:
        async def attempt(provider: InferenceProvider, permit: Permit) -> ProviderResponse:
            response = await provider.chat(payload)
            await self._breakers.record_success(provider.config.model_id, response.latency_ms, is_probe=permit.is_probe)
            return response

        return await self._run(candidates, attempt)

    async def open_stream(self, candidates: list[str], payload: dict[str, Any]) -> OpenedStream:
        """Open a stream and wait for its first event, failing over until one succeeds."""

        async def attempt(provider: InferenceProvider, permit: Permit) -> OpenedStream:
            started = time.perf_counter()
            stream = await provider.open_stream(payload)
            events = stream.events().__aiter__()
            try:
                first = await events.__anext__()
            except StopAsyncIteration:
                await stream.aclose()
                raise MalformedResponseError(
                    f"Empty stream from '{provider.config.model_id}'", model=provider.config.model_id
                ) from None
            except BaseException:
                with anyio.CancelScope(shield=True):
                    await stream.aclose()
                raise
            if first.is_done:
                await stream.aclose()
                raise MalformedResponseError(
                    f"Stream from '{provider.config.model_id}' ended before any data", model=provider.config.model_id
                )
            # Placeholder meta; replaced by _run's meta below.
            return OpenedStream(
                ExecutionMeta(provider.config, permit), stream, events, first, started, time.perf_counter()
            )

        opened, meta = await self._run(candidates, attempt)
        opened.meta = meta
        return opened
