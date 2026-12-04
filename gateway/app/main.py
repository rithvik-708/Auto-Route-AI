"""FastAPI application factory and lifespan management."""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager

import httpx
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from redis.asyncio import Redis
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.api import admin, analytics, chat, evals, events, health
from app.api.events import StreamSlots
from app.config import Settings, get_settings
from app.core.complexity import ComplexityClassifier, HeuristicComplexityClassifier
from app.core.exceptions import GatewayError
from app.core.fallback import FallbackExecutor
from app.db.session import check_migrations, create_engine, create_sessionmaker, init_schema, ping
from app.dependencies import Container
from app.logging_config import configure_logging
from app.middleware.body_limit import BodySizeLimitMiddleware
from app.middleware.logging import AccessLogMiddleware
from app.middleware.request_id import RequestIDMiddleware
from app.providers.base import InferenceProvider, ProviderConfig
from app.providers.nvidia import NimProvider
from app.providers.registry import ProviderRegistry, load_provider_configs
from app.resilience.chaos import ChaosAwareProvider, ChaosStore
from app.resilience.circuit_breaker import BreakerConfig, CircuitBreakerRegistry, CircuitState
from app.resilience.redis_store import ThresholdStore, create_redis
from app.services.analytics import AnalyticsService
from app.services.event_publisher import EventPublisher, EventType
from app.services.inference import InferenceService
from app.services.telemetry import PostgresTelemetrySink, TelemetrySink
from app.shadow_eval.adaptation import ControllerConfig, ThresholdController
from app.shadow_eval.dispatcher import ShadowEvalDispatcher
from app.shadow_eval.evaluator import Evaluator
from app.shadow_eval.judge import Judge
from app.shadow_eval.queue import EvalQueue
from app.shadow_eval.repository import EvaluationRepository, MemoryEvaluationRepository, PostgresEvaluationRepository
from app.shadow_eval.runtime import ShadowEvalConfigStore
from app.shadow_eval.worker import ShadowEvalWorker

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


def breaker_observer(publisher: EventPublisher) -> Callable[[str, str, dict[str, object]], None]:
    """Turn breaker transitions (``CLOSED->OPEN`` ...) into dashboard events."""

    def observe(model: str, transition: str, extra: dict[str, object]) -> None:
        new_state = transition.split("->")[-1]
        if new_state == CircuitState.OPEN.value:
            publisher.publish(
                EventType.CIRCUIT_BREAKER_OPENED, model=model, transition=transition, kind=extra.get("kind")
            )
        elif new_state == CircuitState.CLOSED.value:
            publisher.publish(EventType.CIRCUIT_BREAKER_CLOSED, model=model, transition=transition)
        publisher.publish(EventType.PROVIDER_HEALTH_CHANGED, model=model, state=new_state, transition=transition)

    return observe


def create_blocking_redis(url: str) -> Redis:
    # No socket timeout: XREAD/XREADGROUP BLOCK calls legitimately wait longer than 5 s.
    # redis-py 8 applies a 5 s socket timeout by default, so disable it explicitly.
    return Redis.from_url(
        url, decode_responses=True, socket_timeout=None, socket_connect_timeout=5, health_check_interval=30
    )


def create_app(
    settings: Settings | None = None,
    *,
    telemetry_sink: TelemetrySink | None = None,
    clock: Callable[[], float] | None = None,
    classifier: ComplexityClassifier | None = None,
    eval_repository: EvaluationRepository | None = None,
) -> FastAPI:
    """Build the application.

    ``telemetry_sink`` replaces the PostgreSQL sink (tests); ``clock`` drives the circuit
    breakers (tests); ``eval_repository`` replaces PostgreSQL evaluation storage (tests). When no
    PostgreSQL is configured, evaluations are kept in memory and analytics endpoints return 503.
    """
    settings = settings or get_settings()
    settings.check_startup()
    configure_logging(settings.log_level)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        redis = create_redis(settings.redis_url)
        blocking_redis = create_blocking_redis(settings.redis_url)
        publisher = EventPublisher(
            redis,
            maxlen=settings.events_stream_maxlen,
            queue_size=settings.events_queue_size,
            enabled=settings.events_enabled,
        )
        dispatcher: ShadowEvalDispatcher | None = None
        worker: ShadowEvalWorker | None = None
        http_client = httpx.AsyncClient(
            limits=httpx.Limits(
                max_connections=settings.http_max_connections,
                max_keepalive_connections=settings.http_max_keepalive_connections,
            ),
            timeout=httpx.Timeout(settings.request_timeout_seconds, connect=10.0),
        )
        engine = None
        sink = telemetry_sink
        try:
            await redis.ping()
            logger.info("redis_connected")
            if sink is None:
                engine = create_engine(
                    settings.database_url, pool_size=settings.db_pool_size, max_overflow=settings.db_max_overflow
                )
                await ping(engine)
                if settings.schema_auto_create:
                    await init_schema(engine)
                else:
                    await check_migrations(engine)
                logger.info("postgres_connected")
                sink = PostgresTelemetrySink(
                    create_sessionmaker(engine),
                    queue_size=settings.telemetry_queue_size,
                    batch_size=settings.telemetry_batch_size,
                    flush_interval=settings.telemetry_flush_interval_seconds,
                )
            await sink.start()
            await publisher.start()
            sessionmaker = create_sessionmaker(engine) if engine is not None else None
            repository: EvaluationRepository = eval_repository or (
                PostgresEvaluationRepository(sessionmaker) if sessionmaker else MemoryEvaluationRepository()
            )

            breakers = CircuitBreakerRegistry(
                redis,
                breaker_config(settings),
                **({"clock": clock} if clock else {}),
                on_transition=breaker_observer(publisher),
            )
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
            thresholds = ThresholdStore(redis, settings.initial_threshold, **({"clock": clock} if clock else {}))
            await thresholds.seed()
            clf = classifier or HeuristicComplexityClassifier()
            executor = FallbackExecutor(
                registry,
                breakers,
                max_attempts=settings.gateway_max_fallback_attempts,
                base_delay=settings.gateway_retry_base_delay_seconds,
                max_delay=settings.gateway_retry_max_delay_seconds,
            )
            # --- Shadow-Eval + adaptive routing ------------------------------------------
            shadow_config = ShadowEvalConfigStore(redis, settings)
            eval_queue = EvalQueue(redis, max_size=settings.shadow_eval_queue_max_size, blocking_redis=blocking_redis)
            dispatcher = ShadowEvalDispatcher(
                settings=settings, queue=eval_queue, config_store=shadow_config, publisher=publisher
            )
            await dispatcher.start()
            controller = ThresholdController(
                redis=redis,
                store=thresholds,
                repository=repository,
                config=ControllerConfig.from_settings(settings),
                tiers=settings.shadow_eval_tier_set,
                publisher=publisher,
            )
            judge_model = settings.shadow_eval_judge_model or registry.frontier.model_id
            judge_provider = registry.get(judge_model)
            if judge_provider is None:
                raise RuntimeError(f"SHADOW_EVAL_JUDGE_MODEL '{judge_model}' is not a registered model")

            async def judge_available() -> bool:
                states = await breakers.effective_states([judge_model])
                return states[judge_model] is not CircuitState.OPEN

            evaluator = Evaluator(
                judge=Judge(
                    judge_provider,
                    max_tokens=settings.shadow_eval_judge_max_tokens,
                    timeout_seconds=settings.shadow_eval_judge_timeout_seconds,
                    malformed_retries=settings.shadow_eval_malformed_retries,
                    is_available=judge_available,
                ),
                repository=repository,
                controller=controller,
                publisher=publisher,
                store_payloads=settings.shadow_eval_store_payloads,
            )
            worker = ShadowEvalWorker(
                queue=eval_queue,
                evaluator=evaluator,
                config_store=shadow_config,
                repository=repository,
                concurrency=settings.shadow_eval_max_concurrency,
                max_attempts=settings.shadow_eval_max_attempts,
                retry_base_delay=settings.shadow_eval_retry_base_delay_seconds,
                retry_max_delay=settings.shadow_eval_retry_max_delay_seconds,
                visibility_timeout_seconds=settings.shadow_eval_visibility_timeout_seconds,
                retention_days=settings.shadow_eval_retention_days,
                heartbeat_redis=redis,
            )
            if settings.shadow_eval_worker_enabled:
                await worker.start()

            inference = InferenceService(
                settings=settings,
                registry=registry,
                breakers=breakers,
                thresholds=thresholds,
                classifier=clf,
                executor=executor,
                telemetry=sink,
                events=publisher,
                shadow=dispatcher,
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
                blocking_redis=blocking_redis,
                sessionmaker=sessionmaker,
                analytics=AnalyticsService(sessionmaker) if sessionmaker else None,
                events=publisher,
                sse_slots=StreamSlots(settings.events_max_connections),
                shadow_config=shadow_config,
                eval_queue=eval_queue,
                dispatcher=dispatcher,
                eval_worker=worker,
                eval_repository=repository,
                controller=controller,
            )
            logger.info(
                "gateway_started",
                extra={
                    "providers": len(registry),
                    "threshold": await thresholds.get(),
                    "chaos_enabled": settings.gateway_chaos_enabled,
                    "shadow_eval_worker": bool(worker and worker.running),
                    "judge_model": judge_model,
                },
            )
            yield
        finally:
            logger.info("gateway_stopping")
            # Order: stop producing evaluation work, finish in-flight evaluations, then flush
            # telemetry/events, then release connections.
            if dispatcher is not None:
                await dispatcher.stop()
            if worker is not None:
                await worker.stop()
            if sink is not None:
                await sink.stop()
            await publisher.stop()
            await http_client.aclose()
            if engine is not None:
                await engine.dispose()
            await blocking_redis.aclose()
            await redis.aclose()

    app = FastAPI(title="LLM Inference Gateway", version="0.2.0", lifespan=lifespan)
    if settings.cors_origins:
        # Explicit origins only; the dashboard normally calls through its own server-side proxy.
        app.add_middleware(
            CORSMiddleware,
            allow_origins=settings.cors_origins,
            allow_credentials=False,
            allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE"],
            allow_headers=["Content-Type", "X-Admin-Token", "Authorization", "Last-Event-ID"],
            max_age=600,
        )
    app.add_middleware(BodySizeLimitMiddleware, max_bytes=settings.max_request_body_bytes)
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
    app.include_router(analytics.router)
    app.include_router(evals.router)
    app.include_router(events.router)
    return app


def app_factory() -> FastAPI:
    return create_app()
