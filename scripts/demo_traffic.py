"""Rate-limited demo traffic generator for a running gateway.

Sends a realistic mix of simple and complex prompts to ``/v1/chat/completions`` (model=auto),
prints per-request routing (tier, model, complexity, fallback, savings) and a summary. It stays
well under NVIDIA's free-tier limit (~40 RPM per model) by default: requests are paced by
``--rpm`` across the whole run.

Optional chaos scenario (``--chaos``): after the first third of requests it injects a 429 on the
Fast model through the admin API, so you can watch the circuit breaker open and traffic fail
over to Balanced, then clears it. Requires GATEWAY_ADMIN_TOKEN (and GATEWAY_CHAOS_ENABLED=true
on the gateway).

Usage:
  python scripts/demo_traffic.py --requests 12 --rpm 12
  python scripts/demo_traffic.py --requests 15 --chaos --admin-token "$GATEWAY_ADMIN_TOKEN"
"""

from __future__ import annotations

import argparse
import asyncio
import os
import random
import sys
import time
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
]
COMPLEX = [
    "Design a distributed inference gateway with adaptive routing, queue management, and circuit breakers.",
    "Prove that there are infinitely many prime numbers, then explain the proof step by step.",
    "Analyze the trade-offs between Raft and Paxos for a geo-replicated key-value store and recommend one.",
    "I get `RuntimeError: Event loop is closed` in my Python FastAPI service under load. Debug the likely "
    "race condition and refactor the connection pool so it is safe under concurrency.",
]


@dataclass
class Result:
    prompt: str
    status: int
    tier: str | None
    model: str | None
    complexity: str | None
    fallback: str | None
    savings: float | None
    latency_ms: float
    error: str | None = None


async def send(client: httpx.AsyncClient, prompt: str, max_tokens: int, key: str | None) -> Result:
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
        return Result(prompt, 0, None, None, None, None, None, (time.perf_counter() - t) * 1000, type(exc).__name__)
    ms = (time.perf_counter() - t) * 1000
    h = r.headers
    savings = h.get("x-gateway-savings-usd")
    error = None
    if r.status_code != 200:
        try:
            error = r.json()["error"]["code"]
        except (ValueError, KeyError, TypeError):
            error = f"HTTP {r.status_code}"
    return Result(
        prompt,
        r.status_code,
        h.get("x-gateway-tier"),
        h.get("x-gateway-model"),
        h.get("x-gateway-complexity"),
        h.get("x-gateway-fallback"),
        float(savings) if savings else None,
        ms,
        error,
    )


async def chaos(client: httpx.AsyncClient, token: str, model: str, enable: bool) -> None:
    headers = {"X-Admin-Token": token}
    if enable:
        r = await client.post(
            "/admin/chaos", json={"model": model, "failure_type": "429", "duration_seconds": 120}, headers=headers
        )
    else:
        r = await client.delete(f"/admin/chaos/{model}", headers=headers)
    print(f"  [chaos] {'inject 429 on' if enable else 'clear'} {model}: HTTP {r.status_code}")
    r.raise_for_status()


async def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--url", default=os.environ.get("GATEWAY_URL", "http://127.0.0.1:8000"))
    ap.add_argument("--requests", type=int, default=12)
    ap.add_argument("--rpm", type=float, default=12.0, help="overall request rate (keep well below 40)")
    ap.add_argument("--complex-ratio", type=float, default=0.3)
    ap.add_argument("--max-tokens", type=int, default=256)
    ap.add_argument("--seed", type=int, default=7)
    ap.add_argument("--chaos", action="store_true", help="inject a 429 on the Fast model mid-run")
    ap.add_argument("--admin-token", default=os.environ.get("GATEWAY_ADMIN_TOKEN"))
    ap.add_argument("--api-key", default=os.environ.get("GATEWAY_CLIENT_KEY"), help="gateway client key, if enabled")
    args = ap.parse_args()
    if args.rpm <= 0 or args.rpm > 40:
        ap.error("--rpm must be in (0, 40] to respect the NIM free tier")
    if args.chaos and not args.admin_token:
        ap.error("--chaos needs --admin-token or GATEWAY_ADMIN_TOKEN")

    rng = random.Random(args.seed)
    prompts = [
        rng.choice(COMPLEX) if rng.random() < args.complex_ratio else rng.choice(SIMPLE) for _ in range(args.requests)
    ]
    interval = 60.0 / args.rpm
    results: list[Result] = []

    async with httpx.AsyncClient(base_url=args.url, timeout=180) as client:
        fast_model = None
        if args.chaos:
            r = await client.get("/health/providers")
            r.raise_for_status()
            fast_model = next(p["model"] for p in r.json()["providers"] if p["tier"] == "fast")
        tasks: list[asyncio.Task[Result]] = []
        start = time.monotonic()
        for i, prompt in enumerate(prompts):
            await asyncio.sleep(max(0.0, start + i * interval - time.monotonic()))
            if args.chaos and fast_model and i == len(prompts) // 3:
                await chaos(client, args.admin_token, fast_model, True)
            tasks.append(asyncio.create_task(send(client, prompt, args.max_tokens, args.api_key)))
        for task in asyncio.as_completed(tasks):
            res = await task
            results.append(res)
            print(
                f"{res.status:>3} {res.tier or '-':<9} cx={res.complexity or '-':<7} fb={res.fallback or '-':<5} "
                f"{res.latency_ms:>8.0f}ms  save=${res.savings if res.savings is not None else '-'}  "
                f"{res.error or ''} {res.prompt[:50]!r}"
            )
        if args.chaos and fast_model:
            await chaos(client, args.admin_token, fast_model, False)

    ok = [r for r in results if r.status == 200]
    by_tier: dict[str, int] = {}
    for r in ok:
        by_tier[r.tier or "?"] = by_tier.get(r.tier or "?", 0) + 1
    known = [r.savings for r in ok if r.savings is not None]
    print("\nsummary")
    print(f"  requests: {len(results)}  success: {len(ok)}  failed: {len(results) - len(ok)}")
    print(f"  by tier: {by_tier}")
    print(f"  fallbacks: {sum(r.fallback == 'true' for r in ok)}")
    print(f"  simulated savings vs all-frontier: ${sum(known):.6f} (from {len(known)} responses with usage)")
    if ok:
        print(f"  latency p50: {sorted(r.latency_ms for r in ok)[len(ok) // 2]:.0f} ms")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
