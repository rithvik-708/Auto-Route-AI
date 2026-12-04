"""Blocking reads (SSE XREAD, worker XREADGROUP) must not hit a client-side socket timeout."""

from __future__ import annotations

import asyncio

import pytest
from redis.asyncio import Redis

from app.main import create_blocking_redis


def test_blocking_client_has_no_socket_timeout() -> None:
    client = create_blocking_redis("redis://localhost:6379/0")
    assert client.connection_pool.connection_kwargs.get("socket_timeout") is None


@pytest.mark.redis
async def test_block_longer_than_redis_py_default_timeout(redis: Redis) -> None:
    url = redis.connection_pool.connection_kwargs
    client = create_blocking_redis(f"redis://{url['host']}:{url['port']}/{url.get('db', 0)}")
    try:
        # redis-py's default socket timeout is 5 s; a 6 s BLOCK must return empty, not raise.
        resp = await asyncio.wait_for(client.xread({"gateway:test:blocking": "$"}, block=6000), timeout=10)
        assert not resp
    finally:
        await client.aclose()
