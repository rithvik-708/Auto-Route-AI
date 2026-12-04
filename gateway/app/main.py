"""FastAPI application factory and lifespan management."""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager

import httpx
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.api import admin, chat, health
from app.config import Settings, get_settings
from app.core.complexity import ComplexityClassifier, HeuristicComplexityClassifier
from app.core.exceptions import GatewayError
from app.core.fallback import FallbackExecutor
from app.db.session import create_engine, create_sessionmaker, init_schema, ping
from app.dependencies import Container
from app.logging_config import configure_logging
from app.middleware.logging import AccessLogMiddleware
from app.middleware.request_id import RequestIDMiddleware
from app.providers.base import InferenceProvider, ProviderConfig
from app.providers.nvidia import NimProvider
from app.providers.registry import ProviderRegistry, load_provider_configs
from app.resilience.chaos import ChaosAwareProvider, ChaosStore
from app.resilience.circuit_breaker import BreakerConfig, CircuitBreakerRegistry
from app.resilience.redis_store import ThresholdStore, create_redis
from app.services.inference import InferenceService
from app.services.telemetry import PostgresTelemetrySink, TelemetrySink

logger = logging.getLogger("gateway.app")


def breaker_config(settings: Settings) -> BreakerConfig:
    return BreakerConfig(
        failure_threshold=settings.gateway_circuit_failure_threshold,
        recovery_seconds=settings.gateway_circuit_recovery_seconds,
        window_seconds=settings.gateway_error_window_seconds,
        half_open_max_probes=settings.gateway_circuit_half_open_max_probes,
        half_open_success_threshold=settings.gateway_circuit_half_open_success_threshold,
        latency_sample_size=settings.gateway_latency_sample_size,
        p95_min_samples=settings.gateway_p95_min_samples,
    )


def create_app(
    settings: Settings | None = None,
    *,
    telemetry_sink: TelemetrySink | None = None,
    clock: Callable[[], float] | None = None,
    classifier: ComplexityClassifier | None = None,
) -> FastAPI:
    """Build the application.

    ``telemetry_sink`` replaces the PostgreSQL sink (tests); ``clock`` drives the circuit
    breakers (tests). Everything else is built from ``settings``.
    """
    settings = settings or get_settings()
    configure_logging(settings.log_level)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        redis = create_redis(settings.redis_url)
        http_client = httpx.AsyncClient(
            limits=httpx.Limits(
                max_connections=settings.http_max_connections,
                max_keepalive_connections=settings.http_max_keepalive_connections,
            ),
            timeout=httpx.Timeout(60.0, connect=10.0),
        )
        engine = None
        sink = telemetry_sink
        try:
            await redis.ping()
            logger.info("redis_connected")
            if sink is None:
                engine = create_engine(settings.database_url)
                await ping(engine)
                await init_schema(engine)
                logger.info("postgres_connected")
                sink = PostgresTelemetrySink(
                    create_sessionmaker(engine),
                    queue_size=settings.telemetry_queue_size,
                    batch_size=settings.telemetry_batch_size,
                    flush_interval=settings.telemetry_flush_interval_seconds,
                )
            await sink.start()

            breakers = CircuitBreakerRegistry(redis, breaker_config(settings), **({"clock": clock} if clock else {}))
            chaos = ChaosStore(redis)
            api_key = settings.nvidia_nim_api_key.get_secret_value()
            if not api_key:
                logger.warning("nvidia_api_key_missing", extra={"hint": "upstream calls will fail with auth errors"})

            def factory(cfg: ProviderConfig) -> InferenceProvider:
                return ChaosAwareProvider(
                    NimProvider(cfg, http_client, settings.nvidia_nim_base_url, api_key),
                    chaos,
                    enabled=settings.gateway_chaos_enabled,
                    timeout_delay=settings.gateway_chaos_timeout_delay,
                )

            registry = ProviderRegistry.from_configs(load_provider_configs(settings.providers_file, settings), factory)
            thresholds = ThresholdStore(redis, settings.gateway_default_threshold)
            await thresholds.seed()
            clf = classifier or HeuristicComplexityClassifier()
            executor = FallbackExecutor(
                registry,
                breakers,
                max_attempts=settings.gateway_max_fallback_attempts,
                base_delay=settings.gateway_retry_base_delay_seconds,
                max_delay=settings.gateway_retry_max_delay_seconds,
            )
            inference = InferenceService(
                settings=settings,
                registry=registry,
                breakers=breakers,
                thresholds=thresholds,
                classifier=clf,
                executor=executor,
                telemetry=sink,
            )
            app.state.container = Container(
                settings=settings,
                redis=redis,
                http_client=http_client,
                registry=registry,
                breakers=breakers,
                chaos=chaos,
                thresholds=thresholds,
                classifier=clf,
                executor=executor,
                telemetry=sink,
                inference=inference,
                db_engine=engine,
            )
            logger.info(
                "gateway_started",
                extra={
                    "providers": len(registry),
                    "threshold": await thresholds.get(),
                    "chaos_enabled": settings.gateway_chaos_enabled,
                },
            )
            yield
        finally:
            logger.info("gateway_stopping")
            if sink is not None:
                await sink.stop()
            await http_client.aclose()
            if engine is not None:
                await engine.dispose()
            await redis.aclose()

    app = FastAPI(title="LLM Inference Gateway", version="0.1.0", lifespan=lifespan)
    app.add_middleware(AccessLogMiddleware)
    app.add_middleware(RequestIDMiddleware)  # outermost: request ID exists for all logs

    @app.exception_handler(GatewayError)
    async def gateway_error_handler(_: Request, exc: GatewayError) -> JSONResponse:
        return JSONResponse(exc.to_openai(), status_code=exc.http_status)

    @app.exception_handler(RequestValidationError)
    async def validation_handler(_: Request, exc: RequestValidationError) -> JSONResponse:
        errors = exc.errors()
        first = errors[0] if errors else {}
        param = ".".join(str(p) for p in first.get("loc", ())[1:]) or None
        return JSONResponse(
            {
                "error": {
                    "message": f"Invalid request: {first.get('msg', 'validation failed')}"
                    + (f" ({param})" if param else ""),
                    "type": "invalid_request_error",
                    "code": "invalid_request",
                    "param": param,
                }
            },
            status_code=400,
        )

    @app.exception_handler(StarletteHTTPException)
    async def http_error_handler(_: Request, exc: StarletteHTTPException) -> JSONResponse:
        return JSONResponse(
            {
                "error": {
                    "message": str(exc.detail),
                    "type": "invalid_request_error",
                    "code": f"http_{exc.status_code}",
                    "param": None,
                }
            },
            status_code=exc.status_code,
            headers=getattr(exc, "headers", None),
        )

    @app.exception_handler(Exception)
    async def unhandled_handler(_: Request, exc: Exception) -> JSONResponse:
        logger.exception("unhandled_error", extra={"error_type": type(exc).__name__})
        return JSONResponse(
            {
                "error": {
                    "message": "Internal gateway error",
                    "type": "server_error",
                    "code": "internal_error",
                    "param": None,
                }
            },
            status_code=500,
        )

    app.include_router(health.router)
    app.include_router(chat.router)
    app.include_router(admin.router)
    return app


def app_factory() -> FastAPI:
    return create_app()
