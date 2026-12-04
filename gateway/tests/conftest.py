"""Shared fixtures.

Hermeticity rules:
  * Settings are built with ``_env_file=None``, a dummy API key and a fake NIM base URL
    (``https://nim.test/v1``), so a missing mock fails loudly instead of reaching NVIDIA.
  * Redis tests use a dedicated logical DB (15 by default) and refuse to flush DB 0.
  * Tests needing Redis/Postgres skip when those are down, unless ``REQUIRE_SERVICES=1``
    (``make test`` sets it), in which case they fail.
"""

from __future__ import annotations

import os
from collections.abc import AsyncIterator, Iterable
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import pytest
from redis.asyncio import Redis
from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncEngine

from app.config import Settings
from app.core.exceptions import ProviderError
from app.db.models import Base, InferenceRequest, RoutingThresholdHistory, ShadowEvaluation
from app.db.session import create_engine, init_schema, ping
from app.providers.base import ProviderConfig, ProviderResponse, SSEEvent, Tier, Usage

TESTS_DIR = Path(__file__).resolve().parent
TEST_PROVIDERS_FILE = TESTS_DIR / "providers.test.yaml"
TEST_REDIS_URL = os.environ.get("TEST_REDIS_URL", "redis://localhost:6379/15")
TEST_DATABASE_URL = os.environ.get(
    "TEST_DATABASE_URL", "postgresql+asyncpg://postgres:postgres@localhost:5433/gateway_test"
)
FAKE_BASE_URL = "https://nim.test/v1"
ADMIN_TOKEN = "test-admin-token"
_schema_reset = False  # the engine fixture rebuilds the test schema once per run

FAST, BALANCED, FRONTIER, BACKUP = "test/fast", "test/balanced", "test/frontier", "test/backup"


def _require_services() -> bool:
    return os.environ.get("REQUIRE_SERVICES", "").lower() in ("1", "true", "yes")


def unavailable(reason: str) -> None:
    if _require_services():
        pytest.fail(f"{reason} (REQUIRE_SERVICES=1)")
    pytest.skip(reason)


def make_settings(**overrides: Any) -> Settings:
    values: dict[str, Any] = {
        "nvidia_nim_api_key": "nvapi-test-key-should-never-leak",
        "nvidia_nim_base_url": FAKE_BASE_URL,
        "providers_file": TEST_PROVIDERS_FILE,
        "redis_url": TEST_REDIS_URL,
        "database_url": TEST_DATABASE_URL,
        "gateway_model_fast": "",
        "gateway_model_balanced": "",
        "gateway_model_frontier": "",
        "gateway_model_backup": "",
        "gateway_retry_base_delay_seconds": 0.0,
        "gateway_retry_max_delay_seconds": 0.0,
        "gateway_chaos_enabled": True,
        "gateway_chaos_timeout_delay": 0.0,
        "gateway_admin_token": ADMIN_TOKEN,
        "gateway_api_keys": "",
        "gateway_explicit_fallback": False,
        "log_level": "WARNING",
        # Day 2: off by default so Day 1 tests see exactly their own upstream calls.
        "shadow_eval_enabled": False,
        "shadow_eval_worker_enabled": False,
        "routing_threshold_initial": None,
    }
    values.update(overrides)
    return Settings(_env_file=None, **values)


# --------------------------------------------------------------------------- clock
class FakeClock:
    def __init__(self, start: float = 1_700_000_000.0) -> None:
        self.t = start

    def __call__(self) -> float:
        return self.t

    def advance(self, seconds: float) -> None:
        self.t += seconds


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


# --------------------------------------------------------------------------- redis
@pytest.fixture
async def redis() -> AsyncIterator[Redis]:
    db = int((urlparse(TEST_REDIS_URL).path or "/0").lstrip("/") or 0)
    if db == 0:
        pytest.fail("TEST_REDIS_URL must not point at Redis DB 0 (the tests flush it)")
    client = Redis.from_url(TEST_REDIS_URL, decode_responses=True, socket_connect_timeout=2)
    try:
        await client.ping()
    except Exception as exc:
        await client.aclose()
        unavailable(f"Redis unavailable at {TEST_REDIS_URL}: {type(exc).__name__}")
    await client.flushdb()
    try:
        yield client
    finally:
        await client.flushdb()
        await client.aclose()


# --------------------------------------------------------------------------- postgres
@pytest.fixture
async def engine() -> AsyncIterator[AsyncEngine]:
    """Clean test database (all gateway tables emptied before each test)."""
    eng = create_engine(TEST_DATABASE_URL)
    try:
        await ping(eng)
    except Exception as exc:
        await eng.dispose()
        unavailable(f"PostgreSQL unavailable at test database: {type(exc).__name__}")
    global _schema_reset
    if not _schema_reset:
        # The test DB may predate new columns (create_all never alters tables): rebuild it once.
        async with eng.begin() as conn:
            await conn.run_sync(Base.metadata.drop_all)
        _schema_reset = True
    await init_schema(eng)
    async with eng.begin() as conn:
        for table in (InferenceRequest, ShadowEvaluation, RoutingThresholdHistory):
            await conn.execute(delete(table))
    try:
        yield eng
    finally:
        await eng.dispose()


# --------------------------------------------------------------------------- fake providers
def cfg(model: str, tier: Tier, *, priority: int = 100, **kw: Any) -> ProviderConfig:
    prices = {
        Tier.FAST: (0.15, 0.45),
        Tier.BALANCED: (0.30, 0.90),
        Tier.FRONTIER: (3.0, 12.0),
        Tier.BACKUP: (0.6, 0.6),
    }[tier]
    return ProviderConfig(model, tier, *prices, priority=priority, **kw)


def standard_configs() -> list[ProviderConfig]:
    return [
        cfg(FAST, Tier.FAST, priority=10),
        cfg(BALANCED, Tier.BALANCED, priority=20),
        cfg(FRONTIER, Tier.FRONTIER, priority=30),
        cfg(BACKUP, Tier.BACKUP, priority=40),
    ]


def completion(model: str, text: str = "hello", usage: tuple[int, int] | None = (10, 20)) -> dict[str, Any]:
    body: dict[str, Any] = {
        "id": "chatcmpl-test",
        "object": "chat.completion",
        "created": 1,
        "model": model,
        "choices": [{"index": 0, "message": {"role": "assistant", "content": text}, "finish_reason": "stop"}],
    }
    if usage is not None:
        body["usage"] = {"prompt_tokens": usage[0], "completion_tokens": usage[1], "total_tokens": sum(usage)}
    return body


def chunk(model: str, text: str) -> str:
    import json

    return json.dumps(
        {
            "id": "chatcmpl-test",
            "object": "chat.completion.chunk",
            "model": model,
            "choices": [{"index": 0, "delta": {"content": text}, "finish_reason": None}],
        }
    )


class FakeStream:
    def __init__(self, events: list[SSEEvent], fail_after: int | None = None, error: ProviderError | None = None):
        self._events = events
        self._fail_after = fail_after
        self._error = error
        self.closed = False

    async def events(self) -> AsyncIterator[SSEEvent]:
        for i, ev in enumerate(self._events):
            if self._fail_after is not None and i >= self._fail_after:
                assert self._error is not None
                raise self._error
            yield ev

    async def aclose(self) -> None:
        self.closed = True


class FakeProvider:
    """Scriptable provider. ``outcomes`` is consumed one per call; the last one repeats."""

    def __init__(self, config: ProviderConfig, outcomes: Iterable[Any] | None = None) -> None:
        self.config = config
        self.outcomes = list(outcomes or [None])
        self.calls = 0
        self.streams: list[FakeStream] = []

    def _next(self) -> Any:
        outcome = self.outcomes[min(self.calls, len(self.outcomes) - 1)]
        self.calls += 1
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    async def chat(self, payload: dict[str, Any]) -> ProviderResponse:
        outcome = self._next()
        if outcome is None:
            body = completion(self.config.model_id)
            return ProviderResponse(body, 12.0, Usage(10, 20))
        return outcome

    async def open_stream(self, payload: dict[str, Any]) -> FakeStream:
        outcome = self._next()
        if outcome is None:
            m = self.config.model_id
            outcome = FakeStream([SSEEvent(chunk(m, "a")), SSEEvent(chunk(m, "b")), SSEEvent("[DONE]")])
        self.streams.append(outcome)
        return outcome
