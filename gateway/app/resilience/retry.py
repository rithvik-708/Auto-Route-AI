"""Bounded exponential backoff with full jitter for retryable provider errors."""

from __future__ import annotations

import asyncio
import logging
import random
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import TypeVar

from app.core.exceptions import ProviderError

logger = logging.getLogger("gateway.retry")
T = TypeVar("T")


@dataclass(frozen=True, slots=True)
class RetryPolicy:
    max_retries: int = 1
    base_delay: float = 0.2
    max_delay: float = 2.0

    def delay(self, attempt: int, rng: random.Random | None = None) -> float:
        """Full-jitter delay for retry number ``attempt`` (1-based)."""
        cap = min(self.max_delay, self.base_delay * (2 ** (attempt - 1)))
        return (rng or random).uniform(0, cap)


async def call_with_retry(
    fn: Callable[[], Awaitable[T]],
    policy: RetryPolicy,
    *,
    model: str,
    on_retry: Callable[[ProviderError, int], Awaitable[None]] | None = None,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> T:
    """Run ``fn``; retry only errors flagged ``retryable``, at most ``policy.max_retries`` times.

    ``on_retry`` is invoked with the failed attempt's error before sleeping, so callers can
    record the failure (e.g. in the circuit breaker). Non-retryable errors propagate at once.
    """
    attempt = 0
    while True:
        try:
            return await fn()
        except ProviderError as exc:
            if not exc.retryable or attempt >= policy.max_retries:
                raise
            attempt += 1
            delay = policy.delay(attempt)
            logger.info(
                "provider_retry",
                extra={"model": model, "attempt": attempt, "error_code": exc.code, "delay_s": round(delay, 3)},
            )
            if on_retry is not None:
                await on_retry(exc, attempt)
            await sleep(delay)
