"""Dependency container and FastAPI dependency getters.

The container is built once in the application lifespan and stored on ``app.state``. Tests
build the app with substitutes (in-memory telemetry, a fixed clock, a test Redis DB) through
``create_app`` parameters instead of monkey-patching globals.
"""

from __future__ import annotations

import hashlib
import secrets
import time
from dataclasses import dataclass
from typing import Any

import httpx
from fastapi import Request
from redis.asyncio import Redis
from redis.exceptions import RedisError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from app.config import Settings
from app.core.complexity import ComplexityClassifier
from app.core.exceptions import AuthenticationError, GatewayError
from app.core.fallback import FallbackExecutor
from app.providers.registry import ProviderRegistry
from app.resilience.chaos import ChaosStore
from app.resilience.circuit_breaker import CircuitBreakerRegistry
from app.resilience.redis_store import ThresholdStore
from app.services.analytics import AnalyticsService
from app.services.event_publisher import EventPublisher
from app.services.inference import InferenceService
from app.services.telemetry import TelemetrySink
from app.shadow_eval.adaptation import ThresholdController
from app.shadow_eval.dispatcher import ShadowEvalDispatcher
from app.shadow_eval.queue import EvalQueue
from app.shadow_eval.repository import EvaluationRepository
from app.shadow_eval.runtime import ShadowEvalConfigStore
from app.shadow_eval.worker import ShadowEvalWorker


@dataclass(slots=True)
class Container:
    settings: Settings
    redis: Redis
    http_client: httpx.AsyncClient
    registry: ProviderRegistry
    breakers: CircuitBreakerRegistry
    chaos: ChaosStore
    thresholds: ThresholdStore
    classifier: ComplexityClassifier
    executor: FallbackExecutor
    telemetry: TelemetrySink
    inference: InferenceService
    db_engine: AsyncEngine | None = None
    # --- Day 2 ---------------------------------------------------------------------------
    blocking_redis: Redis | None = None  # no socket timeout: XREAD/XREADGROUP BLOCK
    sessionmaker: async_sessionmaker[AsyncSession] | None = None
    analytics: AnalyticsService | None = None
    events: EventPublisher | None = None
    sse_slots: Any = None
    shadow_config: ShadowEvalConfigStore | None = None
    eval_queue: EvalQueue | None = None
    dispatcher: ShadowEvalDispatcher | None = None
    eval_worker: ShadowEvalWorker | None = None
    eval_repository: EvaluationRepository | None = None
    controller: ThresholdController | None = None


def get_container(request: Request) -> Container:
    return request.app.state.container


class AnalyticsUnavailableError(GatewayError):
    http_status = 503
    error_type = "service_unavailable"
    code = "analytics_unavailable"


class AdminRateLimitedError(GatewayError):
    http_status = 429
    error_type = "rate_limit_error"
    code = "admin_rate_limited"


def get_analytics(request: Request) -> AnalyticsService:
    analytics = get_container(request).analytics
    if analytics is None:
        raise AnalyticsUnavailableError("Analytics require PostgreSQL, which is not configured for this instance")
    return analytics


async def admin_rate_limit(request: Request) -> None:
    """Fixed-window limit on state-changing admin calls (shared across instances via Redis)."""
    c = get_container(request)
    window = int(time.time() // 60)
    key = f"gateway:admin:ratelimit:{window}"
    pipe = c.redis.pipeline(transaction=True)
    pipe.incr(key)
    pipe.expire(key, 120)
    count, _ = await pipe.execute()
    if int(count) > c.settings.gateway_admin_rate_limit_per_min:
        raise AdminRateLimitedError("Too many admin changes; try again in a minute")


class ClientRateLimitedError(GatewayError):
    http_status = 429
    error_type = "rate_limit_error"
    code = "rate_limit_exceeded"


async def client_rate_limit(request: Request) -> None:
    """Per-client fixed-window limit on /v1 (GATEWAY_RATE_LIMIT_PER_MIN, 0 = off).

    Keyed by a hash of the bearer key when one is sent, else by client IP, and shared across
    instances through Redis. If Redis is unreachable the request is allowed (fail open): the
    limit protects the NIM quota, and inference already depends on Redis for routing anyway.
    """
    c = get_container(request)
    limit = c.settings.gateway_rate_limit_per_min
    if limit <= 0:
        return
    auth = request.headers.get("authorization", "")
    ident = auth.partition(" ")[2] or (request.client.host if request.client else "unknown")
    digest = hashlib.sha256(ident.encode()).hexdigest()[:16]
    key = f"gateway:v1:ratelimit:{digest}:{int(time.time() // 60)}"
    try:
        pipe = c.redis.pipeline(transaction=True)
        pipe.incr(key)
        pipe.expire(key, 120)
        count, _ = await pipe.execute()
    except (RedisError, OSError):
        return
    if int(count) > limit:
        raise ClientRateLimitedError(f"Rate limit of {limit} requests per minute exceeded; retry shortly")


def get_inference(request: Request) -> InferenceService:
    return get_container(request).inference


class AdminDisabledError(GatewayError):
    http_status = 503
    error_type = "service_unavailable"
    code = "admin_disabled"


class AdminForbiddenError(GatewayError):
    http_status = 401
    error_type = "invalid_request_error"
    code = "invalid_admin_token"


def require_admin(request: Request) -> None:
    """Admin endpoints require ``X-Admin-Token`` matching ``GATEWAY_ADMIN_TOKEN`` (constant-time)."""
    expected = get_container(request).settings.gateway_admin_token.get_secret_value()
    if not expected:
        raise AdminDisabledError("Admin API is disabled: set GATEWAY_ADMIN_TOKEN to enable it")
    provided = request.headers.get("x-admin-token", "")
    if not secrets.compare_digest(provided.encode(), expected.encode()):
        raise AdminForbiddenError("Missing or invalid admin token")


def require_client_auth(request: Request) -> None:
    """If GATEWAY_API_KEYS is configured, require ``Authorization: Bearer <key>``."""
    keys = get_container(request).settings.api_keys
    if not keys:
        return
    auth = request.headers.get("authorization", "")
    scheme, _, token = auth.partition(" ")
    if scheme.lower() != "bearer" or not token:
        raise AuthenticationError("Missing bearer token. Provide 'Authorization: Bearer <gateway key>'.")
    if not any(secrets.compare_digest(token.encode(), k.encode()) for k in keys):
        raise AuthenticationError("Incorrect API key provided.")
