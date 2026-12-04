"""Alembic migrations: upgrading an empty database yields exactly the ORM schema, and the
judge-cost migration (0002) preserves rows written under the baseline schema (0001)."""

from __future__ import annotations

import os
import subprocess
import sys
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import inspect, text
from sqlalchemy.engine import Connection, make_url
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from app.db.models import Base
from tests.conftest import TEST_DATABASE_URL, unavailable

GATEWAY_DIR = Path(__file__).resolve().parent.parent
DB_NAME = "gateway_migration_test"

pytestmark = pytest.mark.postgres


def alembic(*args: str, url: str) -> str:
    out = subprocess.run(  # noqa: S603 - fixed argv: this interpreter running alembic
        [sys.executable, "-m", "alembic", *args],
        cwd=GATEWAY_DIR,
        env={**os.environ, "DATABASE_URL": url},
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert out.returncode == 0, out.stderr[-2000:]
    return out.stdout + out.stderr


@pytest.fixture
async def scratch() -> AsyncIterator[tuple[str, AsyncEngine]]:
    base = make_url(TEST_DATABASE_URL).set(drivername="postgresql+asyncpg")
    admin = create_async_engine(base.set(database="postgres"), isolation_level="AUTOCOMMIT")
    try:
        async with admin.connect() as conn:
            await conn.execute(text(f'DROP DATABASE IF EXISTS "{DB_NAME}"'))
            await conn.execute(text(f'CREATE DATABASE "{DB_NAME}"'))
    except Exception as exc:  # any connection failure means "no Postgres here"
        await admin.dispose()
        unavailable(f"PostgreSQL unavailable: {type(exc).__name__}")
    target = base.set(database=DB_NAME)
    engine = create_async_engine(target)
    try:
        yield target.render_as_string(hide_password=False), engine
    finally:
        await engine.dispose()
        async with admin.connect() as conn:
            await conn.execute(text(f'DROP DATABASE IF EXISTS "{DB_NAME}"'))
        await admin.dispose()


def _describe(conn: Connection) -> dict[str, Any]:
    insp = inspect(conn)
    out: dict[str, Any] = {}
    for table in sorted(insp.get_table_names()):
        if table == "alembic_version":
            continue
        cols = {c["name"]: (str(c["type"]), c["nullable"]) for c in insp.get_columns(table)}
        idx = {i["name"]: tuple(i["column_names"]) for i in insp.get_indexes(table)}
        out[table] = (cols, idx)
    return out


async def test_upgrade_head_matches_orm_models(scratch: tuple[str, AsyncEngine]) -> None:
    url, engine = scratch
    alembic("upgrade", "head", url=url)
    assert "0002" in alembic("current", url=url)
    async with engine.connect() as conn:
        migrated = await conn.run_sync(_describe)
    async with engine.begin() as conn:
        await conn.execute(text("DROP TABLE alembic_version"))
        await conn.run_sync(Base.metadata.drop_all)
        await conn.run_sync(Base.metadata.create_all)
    async with engine.connect() as conn:
        assert await conn.run_sync(_describe) == migrated


async def test_upgrade_from_baseline_preserves_rows(scratch: tuple[str, AsyncEngine]) -> None:
    url, engine = scratch
    alembic("upgrade", "0001", url=url)
    async with engine.begin() as conn:
        await conn.execute(
            text(
                "INSERT INTO shadow_evaluations (request_id, candidate_model, candidate_tier, judge_model,"
                " evaluation_status, attempts, overall_score, created_at)"
                " VALUES (gen_random_uuid(), 'm', 'fast', 'j', 'completed', 1, 4, now())"
            )
        )
    alembic("upgrade", "head", url=url)
    async with engine.connect() as conn:
        row = (await conn.execute(text("SELECT overall_score, judge_cost FROM shadow_evaluations"))).one()
    assert tuple(row) == (4, None)
    history = alembic("history", url=url)
    assert "0001" in history and "0002" in history
