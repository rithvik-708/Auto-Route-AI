"""Async SQLAlchemy engine/session management."""

from __future__ import annotations

import logging
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine

from app.db.models import Base

logger = logging.getLogger("gateway.db")

# libpq sslmode values -> asyncpg "ssl" argument.
_SSLMODES = {
    "disable": False,
    "allow": "allow",
    "prefer": "prefer",
    "require": "require",
    "verify-ca": "verify-ca",
    "verify-full": "verify-full",
}


def normalize_database_url(url: str) -> tuple[str, dict[str, Any]]:
    """Accept the URL formats managed providers hand out.

    ``postgres://`` / ``postgresql://`` get the asyncpg driver, and libpq-only query parameters
    (``sslmode``, ``channel_binding``) are removed from the URL because asyncpg rejects them;
    ``sslmode`` becomes asyncpg's ``ssl`` connect argument instead.
    """
    parts = urlsplit(url)
    scheme = parts.scheme
    if scheme in {"postgres", "postgresql"}:
        scheme = "postgresql+asyncpg"
    query = parse_qsl(parts.query, keep_blank_values=True)
    connect_args: dict[str, Any] = {}
    kept: list[tuple[str, str]] = []
    for key, value in query:
        if key == "sslmode":
            if value in _SSLMODES:
                connect_args["ssl"] = _SSLMODES[value]
        elif key == "channel_binding":
            continue
        else:
            kept.append((key, value))
    return urlunsplit((scheme, parts.netloc, parts.path, urlencode(kept), parts.fragment)), connect_args


def create_engine(url: str, *, pool_size: int = 5, max_overflow: int = 5) -> AsyncEngine:
    url, connect_args = normalize_database_url(url)
    return create_async_engine(
        url,
        pool_size=pool_size,
        max_overflow=max_overflow,
        pool_pre_ping=True,
        pool_recycle=1800,
        connect_args=connect_args,
    )


def create_sessionmaker(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(engine, expire_on_commit=False)


async def init_schema(engine: AsyncEngine) -> None:
    """Create tables if missing. (Day 1 trade-off: ``create_all`` instead of Alembic migrations.)"""
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)


async def check_migrations(engine: AsyncEngine) -> str | None:
    """Production startup does not create tables; warn loudly if migrations were not applied."""
    try:
        async with engine.connect() as conn:
            version = (await conn.execute(text("SELECT version_num FROM alembic_version"))).scalar()
    except SQLAlchemyError:  # table missing or unreadable: report, do not crash
        version = None
    if version is None:
        logger.error("database_not_migrated", extra={"hint": "run `alembic upgrade head` before starting"})
    else:
        logger.info("database_migration_version", extra={"version": version})
    return version


async def ping(engine: AsyncEngine) -> None:
    async with engine.connect() as conn:
        await conn.execute(text("SELECT 1"))
