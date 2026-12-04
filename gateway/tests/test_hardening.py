"""Day 3 production hardening: config validation, URL normalisation, body limit, rate limit,
worker heartbeats."""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest
from asgi_lifespan import LifespanManager
from redis.asyncio import Redis

from app.config import ConfigurationError
from app.db.session import normalize_database_url
from app.main import create_app
from app.services.telemetry import MemoryTelemetrySink
from app.shadow_eval.heartbeat import HEARTBEAT_PREFIX, live_workers, summarize, write_heartbeat
from tests.conftest import ADMIN_TOKEN, make_settings
from tests.test_eval_worker import Rig

ADMIN = {"X-Admin-Token": ADMIN_TOKEN}

PROD_OK: dict[str, Any] = {
    "app_env": "production",
    "nvidia_nim_api_key": "nvapi-x",
    "gateway_admin_token": "a" * 32,
    "gateway_api_keys": "client-key-1",
    "redis_url": "rediss://default:pw@redis.internal:6379",
    "database_url": "postgresql://u:p@db.internal:5432/gateway",
    "gateway_cors_origins": "https://dashboard.example.com",
}


# ----------------------------------------------------------------------------- configuration
def test_production_config_accepts_complete_settings() -> None:
    s = make_settings(**PROD_OK)
    s.check_startup()
    assert s.is_production and not s.schema_auto_create


@pytest.mark.parametrize(
    ("override", "message"),
    [
        ({"nvidia_nim_api_key": ""}, "NVIDIA_NIM_API_KEY"),
        ({"gateway_admin_token": "short"}, "GATEWAY_ADMIN_TOKEN"),
        ({"gateway_api_keys": ""}, "GATEWAY_API_KEYS"),
        ({"redis_url": "redis://localhost:6379/0"}, "REDIS_URL"),
        ({"database_url": "postgresql+asyncpg://u:p@127.0.0.1/db"}, "DATABASE_URL"),
        ({"gateway_cors_origins": "*"}, "GATEWAY_CORS_ORIGINS"),
    ],
)
def test_production_config_fails_clearly(override: dict[str, Any], message: str) -> None:
    settings = make_settings(**{**PROD_OK, **override})
    with pytest.raises(ConfigurationError) as exc:
        settings.check_startup()
    with pytest.raises(ConfigurationError):
        create_app(settings)  # the app factory (web and worker) refuses to build
    text = str(exc.value)
    assert message in text
    # The error names the setting, never any value.
    for secret in ("client-key-1", "a" * 32, "nvapi-x", ":pw@"):
        assert secret not in text


def test_development_defaults_keep_create_all() -> None:
    assert make_settings().schema_auto_create is True
    assert make_settings(database_auto_create=False).schema_auto_create is False


@pytest.mark.parametrize(
    ("url", "expected", "args"),
    [
        ("postgres://u:p@h:5432/db", "postgresql+asyncpg://u:p@h:5432/db", {}),
        ("postgresql://u:p@h/db?sslmode=require", "postgresql+asyncpg://u:p@h/db", {"ssl": "require"}),
        (
            "postgresql://u:p@h/db?sslmode=verify-full&channel_binding=require&application_name=gw",
            "postgresql+asyncpg://u:p@h/db?application_name=gw",
            {"ssl": "verify-full"},
        ),
        ("postgresql+asyncpg://u:p@h/db", "postgresql+asyncpg://u:p@h/db", {}),
        ("postgresql://u:p@h/db?sslmode=disable", "postgresql+asyncpg://u:p@h/db", {"ssl": False}),
    ],
)
def test_database_url_normalisation(url: str, expected: str, args: dict[str, Any]) -> None:
    assert normalize_database_url(url) == (expected, args)


# ----------------------------------------------------------------------------- HTTP limits
@pytest.fixture
async def gw(redis: Redis) -> AsyncIterator[httpx.AsyncClient]:
    settings = make_settings(max_request_body_bytes=2048, gateway_rate_limit_per_min=3, gateway_api_keys="k1,k2")
    app = create_app(settings, telemetry_sink=MemoryTelemetrySink())
    async with (
        LifespanManager(app) as manager,
        httpx.AsyncClient(transport=httpx.ASGITransport(app=manager.app), base_url="http://gw") as c,
    ):
        yield c


@pytest.mark.redis
async def test_oversized_body_rejected_by_content_length(gw: httpx.AsyncClient) -> None:
    big = {"model": "auto", "messages": [{"role": "user", "content": "x" * 5000}]}
    r = await gw.post("/v1/chat/completions", json=big, headers={"Authorization": "Bearer k1"})
    assert r.status_code == 413
    assert r.json()["error"]["code"] == "request_too_large"


@pytest.mark.redis
async def test_oversized_chunked_body_rejected(gw: httpx.AsyncClient) -> None:
    async def chunks() -> AsyncIterator[bytes]:
        yield b'{"model":"auto","messages":[{"role":"user","content":"'
        for _ in range(10):
            yield b"y" * 512
        yield b'"}]}'

    r = await gw.post(
        "/v1/chat/completions",
        content=chunks(),
        headers={"Authorization": "Bearer k1", "content-type": "application/json"},
    )
    assert r.status_code == 413
    assert r.json()["error"]["code"] == "request_too_large"


@pytest.mark.redis
async def test_client_rate_limit_is_per_key(gw: httpx.AsyncClient) -> None:
    # Invalid bodies are enough: the limiter runs before validation, so no upstream is needed.
    statuses = [
        (await gw.post("/v1/chat/completions", json={}, headers={"Authorization": "Bearer k1"})).status_code
        for _ in range(4)
    ]
    assert statuses == [400, 400, 400, 429]
    other = await gw.post("/v1/chat/completions", json={}, headers={"Authorization": "Bearer k2"})
    assert other.status_code == 400  # a different key has its own window
    unauth = await gw.post("/v1/chat/completions", json={})
    assert unauth.status_code == 401  # auth is checked before the limiter


@pytest.mark.redis
async def test_health_does_not_expose_secrets(gw: httpx.AsyncClient) -> None:
    for path in ("/health", "/health/ready", "/health/providers"):
        body = (await gw.get(path)).text
        assert "nvapi-test-key-should-never-leak" not in body and ADMIN_TOKEN not in body and "k1" not in body


# ----------------------------------------------------------------------------- heartbeats
@pytest.mark.redis
async def test_heartbeat_roundtrip_and_summary(redis: Redis) -> None:
    await write_heartbeat(redis, "w-a", {"concurrency": 2, "busy": 1, "paused": False, "judge_model": "m"})
    await write_heartbeat(redis, "w-b", {"concurrency": 3, "busy": 0, "paused": False, "judge_model": "m"})
    assert 0 < await redis.ttl(HEARTBEAT_PREFIX + "w-a") <= 30
    workers = await live_workers(redis)
    s = summarize(workers)
    assert s["running"] and s["instances"] == 2 and s["concurrency"] == 5 and s["busy"] == 1
    assert summarize([]) == {"running": False, "instances": 0, "concurrency": 0, "busy": 0}


@pytest.mark.redis
async def test_worker_heartbeat_visible_and_cleared_on_stop(redis: Redis) -> None:
    rig = Rig(redis, [])
    rig.worker._heartbeat_redis = redis  # same wiring create_app does
    await rig.worker.start()
    try:
        [w] = await live_workers(redis)
        assert w["name"] == rig.worker.name and w["concurrency"] == 2 and w["judge_model"] == "test/frontier"
    finally:
        await rig.worker.stop()
    assert await live_workers(redis) == []


@pytest.mark.redis
async def test_queue_endpoint_reports_worker_from_redis(redis: Redis) -> None:
    """An API-only instance (worker disabled) still reports a worker running elsewhere."""
    settings = make_settings(shadow_eval_enabled=True, shadow_eval_worker_enabled=False)
    app = create_app(settings, telemetry_sink=MemoryTelemetrySink())
    async with (
        LifespanManager(app) as manager,
        httpx.AsyncClient(transport=httpx.ASGITransport(app=manager.app), base_url="http://gw") as c,
    ):
        before = (await c.get("/admin/evaluations/queue", headers=ADMIN)).json()
        assert before["worker"]["running"] is False
        await write_heartbeat(redis, "remote-1", {"concurrency": 2, "busy": 0, "paused": False, "judge_model": "j"})
        after = (await c.get("/admin/evaluations/queue", headers=ADMIN)).json()
        assert after["worker"]["running"] is True and after["worker"]["instances"] == 1
        cfg = (await c.get("/admin/shadow-eval/config", headers=ADMIN)).json()
        assert cfg["worker_running"] is True
        ready = (await c.get("/health/ready")).json()
        assert ready["checks"]["shadow_eval_workers"]["live"] == 1


def test_settings_validation_errors_hide_secret_inputs() -> None:
    with pytest.raises(ValueError) as exc:
        make_settings(routing_threshold_min=0.9, routing_threshold_max=0.1, gateway_admin_token="s3cr3t-token-value")
    assert "s3cr3t-token-value" not in str(exc.value) and "nvapi-test-key" not in str(exc.value)
