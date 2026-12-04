"""Telemetry: real PostgreSQL persistence through the bounded background queue."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator

import pytest
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncEngine

from app.db.models import InferenceRequest
from app.db.session import create_engine, create_sessionmaker, init_schema, ping
from app.schemas.telemetry import TelemetryRecord
from app.services.telemetry import PostgresTelemetrySink, sanitize_snippet
from tests.conftest import TEST_DATABASE_URL, unavailable

pytestmark = pytest.mark.postgres


@pytest.fixture
async def engine() -> AsyncIterator[AsyncEngine]:
    eng = create_engine(TEST_DATABASE_URL)
    try:
        await ping(eng)
    except Exception as exc:
        await eng.dispose()
        unavailable(f"PostgreSQL unavailable at test database: {type(exc).__name__}")
    await init_schema(eng)
    async with eng.begin() as conn:
        await conn.execute(delete(InferenceRequest))
    try:
        yield eng
    finally:
        await eng.dispose()


def record(**kw: object) -> TelemetryRecord:
    base: dict[str, object] = {
        "request_id": uuid.uuid4(),
        "requested_model": "auto",
        "selected_model": "test/fast",
        "selected_tier": "fast",
        "complexity_score": 0.1,
        "routing_reason": "complexity 0.100 < threshold 0.550",
        "input_tokens": 10,
        "output_tokens": 20,
        "latency_ms": 123.4,
        "simulated_total_cost": 0.0000105,
        "frontier_baseline_cost": 0.00027,
        "simulated_savings": 0.0002595,
        "http_status": 200,
        "success": True,
    }
    base.update(kw)
    return TelemetryRecord(**base)


async def test_records_persisted_via_background_worker(engine: AsyncEngine) -> None:
    sink = PostgresTelemetrySink(create_sessionmaker(engine), batch_size=10, flush_interval=0.05)
    await sink.start()
    records = [record() for _ in range(25)] + [
        record(success=False, http_status=503, error_type="all_providers_failed")
    ]
    assert all(sink.submit(r) for r in records)
    await sink.stop()  # drains the queue

    async with create_sessionmaker(engine)() as s:
        total = await s.scalar(select(func.count()).select_from(InferenceRequest))
        failed = await s.scalar(select(func.count()).where(InferenceRequest.success.is_(False)))
        row = await s.scalar(select(InferenceRequest).where(InferenceRequest.request_id == records[0].request_id))
    assert total == 26 and failed == 1
    assert row is not None and row.selected_tier == "fast" and row.input_tokens == 10
    assert row.prompt_snippet is None  # prompts are never persisted by default
    assert sink.stats()["persisted"] == 26 and sink.stats()["dropped_db_error"] == 0


async def test_queue_is_bounded_and_drops_are_counted(engine: AsyncEngine) -> None:
    sink = PostgresTelemetrySink(create_sessionmaker(engine), queue_size=10)  # worker not started
    results = [sink.submit(record()) for _ in range(15)]
    assert results.count(True) == 10 and results.count(False) == 5
    assert sink.stats()["dropped_queue_full"] == 5
    await sink.flush()
    assert sink.stats()["persisted"] == 10


async def test_db_failure_is_counted_not_silent() -> None:
    bad = create_engine("postgresql+asyncpg://postgres:wrong@127.0.0.1:1/nope")
    sink = PostgresTelemetrySink(create_sessionmaker(bad), retry_delay=0)
    sink.submit(record())
    await sink.flush()
    stats = sink.stats()
    assert stats["db_errors"] == 2 and stats["dropped_db_error"] == 1 and stats["persisted"] == 0
    await bad.dispose()


async def test_indexes_exist(engine: AsyncEngine) -> None:
    from sqlalchemy import text

    async with engine.connect() as conn:
        rows = await conn.execute(text("SELECT indexname FROM pg_indexes WHERE tablename = 'inference_requests'"))
        names = {r[0] for r in rows}
    for col in ("timestamp", "selected_model", "selected_tier", "success"):
        assert f"ix_inference_requests_{col}" in names


def test_snippet_sanitizer() -> None:
    s = sanitize_snippet("mail me at a.b@example.com, card 4111 1111 1111 1111, key nvapi-ABCDEFGH12345 " + "x" * 500)
    assert "example.com" not in s and "4111" not in s and "nvapi-ABCDEFGH" not in s
    assert len(s) <= 120
