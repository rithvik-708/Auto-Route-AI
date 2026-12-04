"""Measure gateway overheads locally. Nothing here is estimated: every number is timed.

Measures:
  1. complexity classifier execution time (pure CPU, in-process)
  2. router decision time (pure CPU, in-process)
  3. Redis circuit-breaker operation time (acquire / record_success / effective_states round trips)
  4. end-to-end gateway overhead: the full app (middleware, classify, route, breaker, telemetry
     queue, JSON) in-process against a zero-latency mocked upstream, so total time ≈ overhead
  5. optionally (--live URL), real provider latency through a running gateway (reads the
     X-Gateway-Overhead-Ms header the gateway computes as total minus upstream time)

Usage:
  python scripts/benchmark.py                 # 1–4 (needs Redis for 3–4)
  python scripts/benchmark.py --live http://127.0.0.1:8000 --live-requests 3
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import statistics
import sys
import time
import uuid
from collections.abc import Callable
from typing import Any

import _bootstrap  # noqa: F401  (adds gateway/ to sys.path)
import httpx
from pydantic import SecretStr

from app.config import Settings, get_settings
from app.core.complexity import HeuristicComplexityClassifier
from app.core.router import ProviderHealth, route
from app.providers.base import ProviderConfig, Tier
from app.resilience.circuit_breaker import BreakerConfig, CircuitBreakerRegistry

PROMPTS: dict[str, list[dict[str, str]]] = {
    "short_factual": [{"role": "user", "content": "What is HTTP?"}],
    "system_design": [
        {
            "role": "user",
            "content": "Design a distributed inference gateway with adaptive routing, queue management, "
            "and circuit breakers.",
        }
    ],
    "math_proof": [{"role": "user", "content": "Prove that the square root of 2 is irrational."}],
    "long_summary_8k_chars": [
        {"role": "user", "content": "Summarize this article:\n\n" + ("The council met to discuss the park. " * 220)}
    ],
    "long_conversation_20_turns": [
        {"role": "user" if i % 2 == 0 else "assistant", "content": "Tell me more about option two. " * 8}
        for i in range(20)
    ],
}


def stats(samples_ms: list[float]) -> dict[str, float]:
    s = sorted(samples_ms)
    pct = lambda p: s[min(len(s) - 1, max(0, round(p / 100 * len(s)) - 1))]  # noqa: E731
    return {
        "n": len(s),
        "mean": round(statistics.fmean(s), 4),
        "p50": round(pct(50), 4),
        "p95": round(pct(95), 4),
        "p99": round(pct(99), 4),
        "max": round(s[-1], 4),
    }


def time_sync(fn: Callable[[], Any], n: int) -> list[float]:
    for _ in range(min(50, n)):
        fn()  # warm-up (regex compilation, caches)
    out = []
    for _ in range(n):
        t = time.perf_counter()
        fn()
        out.append((time.perf_counter() - t) * 1000)
    return out


async def time_async(fn: Callable[[], Any], n: int) -> list[float]:
    for _ in range(min(20, n)):
        await fn()
    out = []
    for _ in range(n):
        t = time.perf_counter()
        await fn()
        out.append((time.perf_counter() - t) * 1000)
    return out


def bench_classifier(n: int) -> dict[str, Any]:
    clf = HeuristicComplexityClassifier()
    return {name: stats(time_sync(lambda m=msgs: clf.classify(m), n)) for name, msgs in PROMPTS.items()}


def bench_router(n: int) -> dict[str, Any]:
    configs = [
        ProviderConfig("bench/fast", Tier.FAST, 0.15, 0.45, priority=10),
        ProviderConfig("bench/balanced", Tier.BALANCED, 0.3, 0.9, priority=20),
        ProviderConfig("bench/frontier", Tier.FRONTIER, 3, 12, priority=30),
        ProviderConfig("bench/backup", Tier.BACKUP, 0.6, 0.6, priority=40),
    ]
    healthy: dict[str, ProviderHealth] = {}
    degraded = {"bench/fast": ProviderHealth(False, "OPEN")}

    def run(score: float, health: dict[str, ProviderHealth]) -> None:
        route(
            request_id="b",
            requested_model="auto",
            complexity_score=score,
            threshold=0.55,
            configs=configs,
            health=health,
        )

    return {
        "simple_healthy": stats(time_sync(lambda: run(0.1, healthy), n)),
        "complex_healthy": stats(time_sync(lambda: run(0.9, healthy), n)),
        "simple_fast_open": stats(time_sync(lambda: run(0.1, degraded), n)),
    }


async def bench_redis(settings: Settings, n: int) -> dict[str, Any]:
    from redis.asyncio import Redis

    redis = Redis.from_url(settings.redis_url, decode_responses=True, socket_connect_timeout=3)
    model = f"bench/{uuid.uuid4().hex[:8]}"
    try:
        await redis.ping()
        b = CircuitBreakerRegistry(redis, BreakerConfig())
        models = [model + s for s in ("-a", "-b", "-c", "-d")]
        result = {
            "acquire": stats(await time_async(lambda: b.acquire(model), n)),
            "record_success": stats(await time_async(lambda: b.record_success(model, 100.0), n)),
            "effective_states_4_models": stats(await time_async(lambda: b.effective_states(models), n)),
        }
        for m in [model, *models]:
            await b.reset(m)
        return result
    finally:
        await redis.aclose()


async def bench_gateway_overhead(settings: Settings, n: int) -> dict[str, Any]:
    """Full app in-process; upstream mocked with zero latency so the time measured is gateway time."""
    import respx
    from asgi_lifespan import LifespanManager

    from app.main import create_app
    from app.services.telemetry import MemoryTelemetrySink

    def upstream(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        return httpx.Response(
            200,
            json={
                "id": "x",
                "object": "chat.completion",
                "model": body["model"],
                "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
            },
        )

    # Dummy key + benchmark Redis DB: the mocked upstream needs no credential, and live breaker state is untouched.
    cfg = settings.model_copy(
        update={"log_level": "WARNING", "nvidia_nim_api_key": SecretStr("bench-dummy"), "redis_url": settings.redis_url}
    )
    app = create_app(cfg, telemetry_sink=MemoryTelemetrySink())
    url = cfg.nvidia_nim_base_url.rstrip("/") + "/chat/completions"
    headers_overhead: list[float] = []
    with respx.mock(assert_all_called=False) as mock:
        mock.post(url).mock(side_effect=upstream)
        async with (
            LifespanManager(app) as mgr,
            httpx.AsyncClient(transport=httpx.ASGITransport(app=mgr.app), base_url="http://gw") as client,
        ):
            # Reset breakers for the mocked models so a previous run's state can't skew routing.
            container = app.state.container
            for c in container.registry.configs():
                await container.breakers.reset(c.model_id)

            async def one() -> None:
                r = await client.post(
                    "/v1/chat/completions", json={"model": "auto", "messages": PROMPTS["short_factual"]}
                )
                r.raise_for_status()
                headers_overhead.append(float(r.headers["x-gateway-overhead-ms"]))

            totals = await time_async(one, n)
    return {
        "client_observed_total_ms (in-process, mocked upstream)": stats(totals),
        "gateway_reported_overhead_ms": stats(headers_overhead[-n:]),
    }


async def bench_live(url: str, requests: int, delay: float) -> dict[str, Any]:
    out: list[dict[str, Any]] = []
    async with httpx.AsyncClient(base_url=url, timeout=180) as client:
        for i, name in enumerate(("short_factual", "system_design")[: max(1, requests)]):
            if i:
                await asyncio.sleep(delay)
            t = time.perf_counter()
            r = await client.post(
                "/v1/chat/completions", json={"model": "auto", "messages": PROMPTS[name], "max_tokens": 256}
            )
            total = (time.perf_counter() - t) * 1000
            out.append(
                {
                    "prompt": name,
                    "status": r.status_code,
                    "model": r.headers.get("x-gateway-model"),
                    "client_total_ms": round(total, 1),
                    "gateway_overhead_ms": r.headers.get("x-gateway-overhead-ms"),
                    "classifier_ms": r.headers.get("x-gateway-classifier-ms"),
                    "routing_ms": r.headers.get("x-gateway-routing-ms"),
                }
            )
    return {"requests": out}


async def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("-n", type=int, default=1000, help="iterations for CPU benchmarks")
    ap.add_argument("--redis-n", type=int, default=300)
    ap.add_argument("--gateway-n", type=int, default=200)
    ap.add_argument("--live", metavar="URL", help="also measure a running gateway against real NIM")
    ap.add_argument("--live-requests", type=int, default=2)
    ap.add_argument("--delay", type=float, default=3.0)
    ap.add_argument(
        "--redis-url",
        default=os.environ.get("BENCH_REDIS_URL", "redis://localhost:6379/14"),
        help="Redis used for benchmarks 3-4 (separate DB so live gateway state is untouched)",
    )
    args = ap.parse_args()

    settings = get_settings().model_copy(update={"redis_url": args.redis_url})
    report: dict[str, Any] = {"units": "milliseconds"}
    report["1_classifier"] = bench_classifier(args.n)
    report["2_router"] = bench_router(args.n)
    for key, bench, n in (
        ("3_redis_breaker", bench_redis, args.redis_n),
        ("4_gateway_overhead", bench_gateway_overhead, args.gateway_n),
    ):
        try:
            report[key] = await bench(settings, n)
        except Exception as exc:  # reported in the output, never hidden (e.g. Redis down)
            report[key] = f"failed: {type(exc).__name__}: {exc}"
    if args.live:
        report["5_live"] = await bench_live(args.live, args.live_requests, args.delay)
    print(json.dumps(report, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
