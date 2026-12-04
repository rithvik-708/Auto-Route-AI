"""Rate-limited demo traffic generator for a running gateway.

Sends a mix of simple, medium and complex prompts to ``/v1/chat/completions`` (model=auto), logs
each request (tier, model, complexity, fallback, latency, cost) and prints a summary: success
rate, latency p50/p95/p99, tier distribution, fallbacks and cost. Costs are the gateway's own
simulated figures (provider-reported tokens x configured prices); responses without usage are
counted separately rather than guessed.

Rate limiting: a token bucket caps the overall rate at ``--rpm`` (max 40, NVIDIA's free-tier
limit per model) and ``--concurrency`` caps requests in flight. Run either a fixed number of
requests (``--requests``) or for a fixed time (``--duration`` seconds).

Optional chaos scenario (``--chaos``): after the first third of the run it injects a 429 on the
Fast model through the admin API so you can watch the circuit breaker open and traffic fail over,
then clears it. Requires GATEWAY_ADMIN_TOKEN (and GATEWAY_CHAOS_ENABLED=true on the gateway).

Usage:
  python scripts/demo_traffic.py --requests 100 --concurrency 2 --rpm 30
  python scripts/demo_traffic.py --duration 300 --mix 6:3:1 --interval 3
  python scripts/demo_traffic.py --requests 30 --chaos --admin-token "$GATEWAY_ADMIN_TOKEN"
"""

from __future__ import annotations

import argparse
import asyncio
import math
import os
import random
import sys
import time
from collections import Counter
from dataclasses import dataclass
from typing import Any

import httpx

SIMPLE = [
    "What is HTTP?",
    "What is the capital of Japan?",
    "Define latency in one sentence.",
    "Translate 'good morning' into Spanish.",
    "Who wrote Pride and Prejudice?",
    "Summarize: The meeting was moved to Thursday because the room was booked.",
    "What does CPU stand for?",
    "Give me a synonym for 'quick'.",
]
MEDIUM = [
    "Explain the difference between a process and a thread, with one example of each.",
    "Write a Python function that checks whether a string is a palindrome, ignoring punctuation.",
    "Compare REST and GraphQL for a mobile app backend in a short paragraph.",
    "Explain how HTTPS protects data in transit, in about five sentences.",
    "List three causes of memory leaks in long-running Node.js services and how to detect them.",
    "Summarize the main idea of the CAP theorem and give a practical example.",
]
COMPLEX = [
    "Design a distributed inference gateway with adaptive routing, queue management, and circuit breakers.",
    "Prove that there are infinitely many prime numbers, then explain the proof step by step.",
    "Analyze the trade-offs between Raft and Paxos for a geo-replicated key-value store and recommend one.",
    "I get `RuntimeError: Event loop is closed` in my Python FastAPI service under load. Debug the likely "
    "race condition and refactor the connection pool so it is safe under concurrency.",
    "Derive the time complexity of building a binary heap bottom-up and explain why it is linear.",
]
CATEGORIES = {"simple": SIMPLE, "medium": MEDIUM, "complex": COMPLEX}


@dataclass
class Result:
    index: int
    category: str
    status: int
    tier: str | None
    model: str | None
    complexity: str | None
    fallback: bool
    cost: float | None
    savings: float | None
    latency_ms: float
    request_id: str | None
    error: str | None = None


class TokenBucket:
    """Allows ``rate_per_min`` requests per minute with a burst of ``burst``."""

    def __init__(self, rate_per_min: float, burst: int = 1) -> None:
        self.rate = rate_per_min / 60.0
        self.capacity = float(burst)
        self.tokens = float(burst)
        self.updated = time.monotonic()
        self._lock = asyncio.Lock()

    async def acquire(self) -> None:
        async with self._lock:
            while True:
                now = time.monotonic()
                self.tokens = min(self.capacity, self.tokens + (now - self.updated) * self.rate)
                self.updated = now
                if self.tokens >= 1:
                    self.tokens -= 1
                    return
                await asyncio.sleep((1 - self.tokens) / self.rate)


def parse_mix(text: str) -> dict[str, float]:
    parts = text.split(":")
    if len(parts) != 3:
        raise argparse.ArgumentTypeError("--mix must be simple:medium:complex, e.g. 6:3:1")
    try:
        weights = [float(p) for p in parts]
    except ValueError as exc:
        raise argparse.ArgumentTypeError("--mix weights must be numbers") from exc
    if any(w < 0 for w in weights) or sum(weights) <= 0:
        raise argparse.ArgumentTypeError("--mix weights must be non-negative and not all zero")
    return dict(zip(CATEGORIES, weights, strict=True))


def percentile(values: list[float], p: float) -> float | None:
    """Nearest-rank percentile (no interpolation): honest for small samples."""
    if not values:
        return None
    ordered = sorted(values)
    rank = max(1, math.ceil(p / 100 * len(ordered)))
    return ordered[rank - 1]


def _float(value: str | None) -> float | None:
    try:
        return float(value) if value else None
    except ValueError:
        return None


async def send(
    client: httpx.AsyncClient, index: int, category: str, prompt: str, max_tokens: int, key: str | None
) -> Result:
    headers = {"Authorization": f"Bearer {key}"} if key else {}
    body: dict[str, Any] = {
        "model": "auto",
        "messages": [{"role": "user", "content": prompt}],
        "max_tokens": max_tokens,
    }
    t = time.perf_counter()
    try:
        r = await client.post("/v1/chat/completions", json=body, headers=headers)
    except httpx.HTTPError as exc:
        ms = (time.perf_counter() - t) * 1000
        return Result(index, category, 0, None, None, None, False, None, None, ms, None, type(exc).__name__)
    ms = (time.perf_counter() - t) * 1000
    h = r.headers
    error = None
    if r.status_code != 200:
        try:
            error = r.json()["error"]["code"]
        except (ValueError, KeyError, TypeError):
            error = f"HTTP {r.status_code}"
    return Result(
        index=index,
        category=category,
        status=r.status_code,
        tier=h.get("x-gateway-tier"),
        model=h.get("x-gateway-model"),
        complexity=h.get("x-gateway-complexity"),
        fallback=h.get("x-gateway-fallback") == "true",
        cost=_float(h.get("x-gateway-cost-usd")),
        savings=_float(h.get("x-gateway-savings-usd")),
        latency_ms=ms,
        request_id=h.get("x-gateway-request-id"),
        error=error,
    )


async def chaos(client: httpx.AsyncClient, token: str, model: str, enable: bool) -> None:
    headers = {"X-Admin-Token": token}
    if enable:
        r = await client.post(
            "/admin/chaos", json={"model": model, "failure_type": "429", "duration_seconds": 120}, headers=headers
        )
    else:
        r = await client.delete(f"/admin/chaos/{model}", headers=headers)
    print(f"  [chaos] {'inject 429 on' if enable else 'clear'} {model}: HTTP {r.status_code}", flush=True)
    r.raise_for_status()


def log(res: Result) -> None:
    cost = f"${res.cost:.6f}" if res.cost is not None else "-"
    model = (res.model or "-").split("/")[-1][:28]
    print(
        f"#{res.index:<4} {res.status:>3} {res.category:<7} -> {res.tier or '-':<9} {model:<28} "
        f"cx={res.complexity or '-':<7} fb={'yes' if res.fallback else 'no':<3} "
        f"{res.latency_ms:>8.0f}ms cost={cost:<10} id={(res.request_id or '-')[:8]} {res.error or ''}",
        flush=True,
    )


def summarize(results: list[Result], elapsed_s: float) -> None:
    ok = [r for r in results if r.status == 200]
    latencies = [r.latency_ms for r in ok]
    with_usage = [r for r in ok if r.cost is not None]
    actual = sum(r.cost or 0.0 for r in with_usage)
    savings = sum(r.savings or 0.0 for r in with_usage)
    errors = Counter(r.error or f"HTTP {r.status}" for r in results if r.status != 200)

    def fmt(v: float | None) -> str:
        return f"{v:.0f} ms" if v is not None else "-"

    print("\nsummary")
    rate = f"{len(ok) / len(results):.1%}" if results else "-"
    failed = len(results) - len(ok)
    print(f"  requests: {len(results)} in {elapsed_s:.0f}s   success: {len(ok)} ({rate})   failed: {failed}")
    if errors:
        print(f"  errors: {dict(errors)}")
    print(
        f"  latency (successful, client-measured): p50 {fmt(percentile(latencies, 50))}  "
        f"p95 {fmt(percentile(latencies, 95))}  p99 {fmt(percentile(latencies, 99))}"
    )
    print(f"  sent by category: {dict(Counter(r.category for r in results))}")
    print(f"  served by tier:   {dict(Counter(r.tier or '?' for r in ok))}")
    print(f"  fallbacks: {sum(r.fallback for r in ok)}")
    print(
        f"  cost (gateway-simulated from provider token usage, {len(with_usage)}/{len(ok)} responses had usage):\n"
        f"    actual ${actual:.6f}   all-frontier baseline ${actual + savings:.6f}   savings ${savings:.6f}"
    )
    if len(with_usage) < len(ok):
        print(f"    {len(ok) - len(with_usage)} responses reported no usage and are excluded (not estimated)")


async def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--url", default=os.environ.get("GATEWAY_URL", "http://127.0.0.1:8000"))
    ap.add_argument("--requests", type=int, default=12, help="number of requests (ignored with --duration)")
    ap.add_argument("--duration", type=float, default=None, help="run for this many seconds instead")
    ap.add_argument("--rpm", type=float, default=12.0, help="overall request rate cap (max 40)")
    ap.add_argument("--interval", type=float, default=None, help="seconds between request starts (overrides --rpm)")
    ap.add_argument("--concurrency", type=int, default=2, help="max requests in flight")
    ap.add_argument("--mix", type=parse_mix, default=parse_mix("6:3:1"), help="simple:medium:complex weights")
    ap.add_argument("--max-tokens", type=int, default=256)
    ap.add_argument("--seed", type=int, default=7)
    ap.add_argument("--chaos", action="store_true", help="inject a 429 on the Fast model mid-run")
    ap.add_argument("--admin-token", default=os.environ.get("GATEWAY_ADMIN_TOKEN"))
    ap.add_argument("--api-key", default=os.environ.get("GATEWAY_CLIENT_KEY"), help="gateway client key, if enabled")
    args = ap.parse_args()
    if args.interval is not None:
        if args.interval <= 0:
            ap.error("--interval must be > 0")
        args.rpm = 60.0 / args.interval
    if args.rpm <= 0 or args.rpm > 40:
        ap.error("--rpm must be in (0, 40] (--interval >= 1.5 s) to respect the NIM free tier")
    if args.concurrency < 1:
        ap.error("--concurrency must be >= 1")
    if args.duration is None and args.requests < 1:
        ap.error("--requests must be >= 1")
    if args.duration is not None and args.duration <= 0:
        ap.error("--duration must be > 0")
    if args.chaos and not args.admin_token:
        ap.error("--chaos needs --admin-token or GATEWAY_ADMIN_TOKEN")

    rng = random.Random(args.seed)
    names = list(args.mix)
    weights = [args.mix[n] for n in names]
    bucket = TokenBucket(args.rpm)
    slots = asyncio.Semaphore(args.concurrency)
    results: list[Result] = []
    start = time.monotonic()
    planned = args.requests if args.duration is None else math.ceil(args.duration * args.rpm / 60)
    chaos_at = planned // 3

    async def one(i: int, category: str, prompt: str) -> None:
        try:
            res = await send(client, i, category, prompt, args.max_tokens, args.api_key)
            results.append(res)
            log(res)
        finally:
            slots.release()

    async with httpx.AsyncClient(base_url=args.url, timeout=180) as client:
        fast_model = None
        if args.chaos:
            r = await client.get("/health/providers")
            r.raise_for_status()
            fast_model = next(p["model"] for p in r.json()["providers"] if p["tier"] == "fast")
        tasks: list[asyncio.Task[None]] = []
        i = 0
        try:
            while True:
                if args.duration is None and i >= args.requests:
                    break
                if args.duration is not None and time.monotonic() - start >= args.duration:
                    break
                await slots.acquire()
                await bucket.acquire()
                if args.chaos and fast_model and i == chaos_at:
                    await chaos(client, args.admin_token, fast_model, True)
                category = rng.choices(names, weights)[0]
                prompt = rng.choice(CATEGORIES[category])
                tasks.append(asyncio.create_task(one(i, category, prompt)))
                i += 1
            await asyncio.gather(*tasks)
        finally:
            if args.chaos and fast_model:
                await chaos(client, args.admin_token, fast_model, False)

    summarize(results, time.monotonic() - start)
    return 0 if any(r.status == 200 for r in results) else 1


if __name__ == "__main__":
    try:
        sys.exit(asyncio.run(main()))
    except KeyboardInterrupt:
        sys.exit(130)
