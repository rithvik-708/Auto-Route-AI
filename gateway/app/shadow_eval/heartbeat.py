"""Worker heartbeats in Redis.

The Shadow-Eval worker may run in a separate process (``python -m app.worker``) from the API.
Each worker writes its stats to ``gateway:shadow_eval:workers:<name>`` with a short TTL, so the
API reports live workers wherever they run, and a stopped or crashed worker disappears on its own.
"""

from __future__ import annotations

import json
import time
from typing import Any

from redis.asyncio import Redis

HEARTBEAT_PREFIX = "gateway:shadow_eval:workers:"
HEARTBEAT_INTERVAL_SECONDS = 10.0
HEARTBEAT_TTL_SECONDS = 30


async def write_heartbeat(redis: Redis, name: str, stats: dict[str, Any], *, now: float | None = None) -> None:
    payload = json.dumps({**stats, "name": name, "heartbeat_at": now if now is not None else time.time()})
    await redis.set(HEARTBEAT_PREFIX + name, payload, ex=HEARTBEAT_TTL_SECONDS)


async def clear_heartbeat(redis: Redis, name: str) -> None:
    await redis.delete(HEARTBEAT_PREFIX + name)


async def live_workers(redis: Redis) -> list[dict[str, Any]]:
    keys = [k async for k in redis.scan_iter(match=HEARTBEAT_PREFIX + "*", count=100)]
    if not keys:
        return []
    out: list[dict[str, Any]] = []
    for raw in await redis.mget(keys):
        if not raw:
            continue  # expired between SCAN and MGET
        try:
            out.append(json.loads(raw))
        except ValueError:
            continue
    return sorted(out, key=lambda w: str(w.get("name")))


def summarize(workers: list[dict[str, Any]]) -> dict[str, Any]:
    """Aggregate live workers for the dashboard (same keys the in-process stats used)."""
    if not workers:
        return {"running": False, "instances": 0, "concurrency": 0, "busy": 0}
    first = workers[0]
    return {
        **first,
        "running": True,
        "instances": len(workers),
        "concurrency": sum(int(w.get("concurrency") or 0) for w in workers),
        "busy": sum(int(w.get("busy") or 0) for w in workers),
        "workers": [
            {k: w.get(k) for k in ("name", "concurrency", "busy", "paused", "heartbeat_at", "judge_model")}
            for w in workers
        ],
    }
