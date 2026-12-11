"""Reproducible benchmark runner: cost, judge-estimated quality, latency and reliability.

Runs a fixed prompt dataset through a *running* gateway (local or deployed) in three
configurations and records every request:

  all-frontier      every prompt sent explicitly to the frontier model (the baseline)
  static-routing    model=auto, threshold pinned (manual mode), Shadow-Eval off
  adaptive-routing  model=auto, adaptive mode on, Shadow-Eval sampling Fast-tier answers;
                    the controller may move the threshold while the run is in progress
  reliability       controlled 429 and 503 chaos on the Fast model: fallback, breaker, recovery
  quality           one consistent judge pass over a common prompt subset from all three
                    configurations (same rubric, same judge model, temperature 0)

    pip install -r scripts/requirements.txt          # plus the gateway deps for --config quality
    python benchmarks/run_benchmarks.py --config all --base-url http://127.0.0.1:8000 \\
        --api-key <client key> --admin-token <admin token>
    python benchmarks/run_benchmarks.py --config static-routing --limit 10 --concurrency 1

Environment fallbacks: GATEWAY_URL, GATEWAY_API_KEY, GATEWAY_ADMIN_TOKEN.

Each run writes a new timestamped directory under --output-dir; existing result files are never
overwritten (add configurations to an earlier run with --run-dir). The runner restores the
routing threshold/mode, Shadow-Eval settings and chaos rules it changes, also on failure.

Rate limits: a global start-interval limiter (--rpm or --interval) plus a concurrency cap
(--concurrency) bound every request this script sends. NVIDIA NIM trial endpoints allow about
40 requests/min; judge calls made by the gateway's worker count against the same budget.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import os
import platform
import subprocess
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
from analysis import compare_costs, summarize_quality, summarize_requests

ROOT = Path(__file__).resolve().parent
REPO = ROOT.parent
CONFIGS = ("all-frontier", "static-routing", "adaptive-routing", "reliability", "quality")
RESULT_FILES = {
    "all-frontier": "baseline.json",
    "static-routing": "gateway.json",
    "adaptive-routing": "adaptive.json",
    "reliability": "reliability.json",
    "quality": "quality.json",
}


def now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _float(value: str | None) -> float | None:
    try:
        return float(value) if value not in (None, "") else None
    except ValueError:
        return None


class RateLimiter:
    """Spaces request *starts* at least ``interval`` seconds apart across all coroutines."""

    def __init__(self, interval: float) -> None:
        self.interval = interval
        self._lock = asyncio.Lock()
        self._next = 0.0

    async def wait(self) -> None:
        async with self._lock:
            delay = self._next - time.monotonic()
            if delay > 0:
                await asyncio.sleep(delay)
            self._next = time.monotonic() + self.interval


class Bench:
    def __init__(self, args: argparse.Namespace, run_dir: Path) -> None:
        self.args = args
        self.run_dir = run_dir
        self.base = args.base_url.rstrip("/")
        timeout = httpx.Timeout(args.request_timeout, connect=10.0)
        self.http = httpx.AsyncClient(base_url=self.base, timeout=timeout)
        self.admin = {"X-Admin-Token": args.admin_token}
        self.auth = {"Authorization": f"Bearer {args.api_key}"} if args.api_key else {}
        interval = args.interval if args.interval is not None else 60.0 / args.rpm
        self.limiter = RateLimiter(interval)
        self.sem = asyncio.Semaphore(args.concurrency)
        self.dataset = load_dataset(Path(args.dataset), args.limit)
        self.providers: list[dict[str, Any]] = []

    # ------------------------------------------------------------------ gateway helpers
    async def admin_get(self, path: str, **params: Any) -> Any:
        r = await self.http.get(path, headers=self.admin, params=params)
        r.raise_for_status()
        return r.json()

    async def admin_send(self, method: str, path: str, body: dict[str, Any] | None = None) -> Any:
        r = await self.http.request(method, path, headers=self.admin, json=body)
        r.raise_for_status()
        return r.json() if r.content else None

    def model_for(self, tier: str) -> str:
        return next(p["model"] for p in self.providers if p["tier"] == tier)

    async def reset_breakers(self) -> None:
        for p in self.providers:
            await self.admin_send("POST", f"/admin/circuit-breakers/{p['model']}/reset")

    async def snapshot(self) -> dict[str, Any]:
        routing = await self.admin_get("/admin/routing")
        shadow = await self.admin_get("/admin/shadow-eval/config")
        return {"routing": routing, "shadow": shadow}

    async def restore(self, snap: dict[str, Any]) -> None:
        routing, shadow = snap["routing"], snap["shadow"]
        with contextlib.suppress(Exception):
            await self.admin_send(
                "PATCH",
                "/admin/shadow-eval/config",
                {"enabled": shadow["enabled"], "sample_rate": shadow["sample_rate"]},
            )
        with contextlib.suppress(Exception):
            await self.admin_send(
                "PATCH",
                "/admin/routing/threshold",
                {"threshold": routing["current_threshold"], "reason": "benchmark restore"},
            )
            if routing["mode"] == "adaptive":
                await self.admin_send("POST", "/admin/routing/adaptive-mode", {"enabled": True})
        with contextlib.suppress(Exception):
            for rule in (await self.admin_get("/admin/chaos")).get("active", []):
                await self.admin_send("DELETE", f"/admin/chaos/{rule['model']}")

    async def pin_threshold(self, value: float, reason: str) -> None:
        await self.admin_send("PATCH", "/admin/routing/threshold", {"threshold": value, "reason": reason})

    # ------------------------------------------------------------------ requests
    def payload(self, model: str, prompt: str, *, stream: bool = False) -> dict[str, Any]:
        body: dict[str, Any] = {
            "model": model,
            "messages": [{"role": "user", "content": prompt}],
            "max_tokens": self.args.max_tokens,
            "stream": stream,
        }
        if self.args.temperature is not None:
            body["temperature"] = self.args.temperature
        if stream:
            body["stream_options"] = {"include_usage": True}
        return body

    async def send(self, item: dict[str, Any], model: str, repetition: int) -> dict[str, Any]:
        async with self.sem:
            await self.limiter.wait()
            started = time.perf_counter()
            rec: dict[str, Any] = {
                "prompt_id": item["id"],
                "category": item["category"],
                "repetition": repetition,
                "requested_model": model,
                "started_at": now(),
            }
            try:
                r = await self.http.post(
                    "/v1/chat/completions", json=self.payload(model, item["prompt"]), headers=self.auth
                )
            except httpx.TimeoutException:
                rec.update(success=False, http_status="client_timeout", latency_ms=None, error="client_timeout")
                return rec
            except httpx.HTTPError as exc:
                rec.update(success=False, http_status="network_error", latency_ms=None, error=type(exc).__name__)
                return rec
            latency = (time.perf_counter() - started) * 1000
        h = r.headers
        overhead = _float(h.get("x-gateway-overhead-ms"))
        cost = _float(h.get("x-gateway-cost-usd"))
        savings = _float(h.get("x-gateway-savings-usd"))
        rec.update(
            http_status=r.status_code,
            success=r.status_code == 200,
            latency_ms=round(latency, 2),
            request_id=h.get("x-gateway-request-id"),
            model=h.get("x-gateway-model"),
            tier=h.get("x-gateway-tier"),
            complexity=_float(h.get("x-gateway-complexity")),
            threshold=_float(h.get("x-gateway-threshold")),
            fallback=h.get("x-gateway-fallback") == "true",
            fallback_reason=h.get("x-gateway-fallback-reason"),
            overhead_ms=overhead,
            classifier_ms=_float(h.get("x-gateway-classifier-ms")),
            routing_ms=_float(h.get("x-gateway-routing-ms")),
            provider_latency_ms=round(latency - overhead, 2) if overhead is not None else None,
            cost_usd=cost,
            # The gateway reports savings = frontier cost - actual cost for the same token usage.
            frontier_baseline_usd=round(cost + savings, 10) if cost is not None and savings is not None else None,
        )
        try:
            body = r.json()
        except ValueError:
            body = {}
        if r.status_code == 200:
            usage = body.get("usage") or {}
            choice = (body.get("choices") or [{}])[0]
            msg = choice.get("message") or {}
            rec.update(
                input_tokens=usage.get("prompt_tokens"),
                output_tokens=usage.get("completion_tokens"),
                finish_reason=choice.get("finish_reason"),
                response_text=msg.get("content") or "",
            )
        else:
            err = body.get("error") if isinstance(body, dict) else None
            rec["error"] = (err or {}).get("code") or (err or {}).get("type") or f"http_{r.status_code}"
        return rec

    async def run_pass(self, model: str, label: str) -> list[dict[str, Any]]:
        records: list[dict[str, Any]] = []
        total = len(self.dataset) * self.args.repetitions
        done = 0

        async def one(item: dict[str, Any], rep: int) -> None:
            nonlocal done
            rec = await self.send(item, model, rep)
            records.append(rec)
            done += 1
            tag = rec.get("tier") or rec.get("error")
            print(
                f"  [{label}] {done:3}/{total} {item['id']:9} {rec.get('http_status')} {tag} {rec.get('latency_ms')} ms"
            )

        for rep in range(self.args.repetitions):
            await asyncio.gather(*(one(item, rep) for item in self.dataset))
        order = {item["id"]: i for i, item in enumerate(self.dataset)}
        records.sort(key=lambda r: (r["repetition"], order[r["prompt_id"]]))
        return records

    async def ttft_probe(self, model: str) -> list[dict[str, Any]]:
        """Stream the first --ttft-samples prompts sequentially and time the first chunk/content."""
        out = []
        for item in self.dataset[: self.args.ttft_samples]:
            await self.limiter.wait()
            started = time.perf_counter()
            first_chunk = first_content = None
            status: Any = None
            tier = None
            try:
                async with self.http.stream(
                    "POST",
                    "/v1/chat/completions",
                    json=self.payload(model, item["prompt"], stream=True),
                    headers=self.auth,
                ) as r:
                    status, tier = r.status_code, r.headers.get("x-gateway-tier")
                    async for line in r.aiter_lines():
                        if not line.startswith("data:") or line.strip() == "data: [DONE]":
                            continue
                        t = (time.perf_counter() - started) * 1000
                        first_chunk = first_chunk or t
                        if first_content is None:
                            with contextlib.suppress(ValueError, KeyError, IndexError, TypeError):
                                delta = json.loads(line[5:])["choices"][0]["delta"]
                                if delta.get("content") or delta.get("reasoning_content"):
                                    first_content = t
            except httpx.HTTPError as exc:
                status = type(exc).__name__
            total = (time.perf_counter() - started) * 1000
            out.append(
                {
                    "prompt_id": item["id"],
                    "http_status": status,
                    "tier": tier,
                    "first_chunk_ms": None if first_chunk is None else round(first_chunk, 2),
                    "first_token_ms": None if first_content is None else round(first_content, 2),
                    "total_ms": round(total, 2),
                }
            )
            print(f"  [ttft] {item['id']:9} {status} {tier} first token {out[-1]['first_token_ms']} ms")
        return out

    # ------------------------------------------------------------------ configurations
    async def all_frontier(self) -> dict[str, Any]:
        frontier = self.model_for("frontier")
        await self.admin_send("PATCH", "/admin/shadow-eval/config", {"enabled": False})
        await self.reset_breakers()
        started = now()
        records = await self.run_pass(frontier, "all-frontier")
        ttft = await self.ttft_probe(frontier)
        return {"model": frontier, "started_at": started, "finished_at": now(), "requests": records, "ttft": ttft}

    async def static_routing(self) -> dict[str, Any]:
        await self.pin_threshold(self.args.threshold, "benchmark: static routing")
        await self.admin_send("PATCH", "/admin/shadow-eval/config", {"enabled": False})
        await self.reset_breakers()
        started = now()
        records = await self.run_pass("auto", "static")
        ttft = await self.ttft_probe("auto")
        return {
            "threshold": self.args.threshold,
            "started_at": started,
            "finished_at": now(),
            "requests": records,
            "ttft": ttft,
        }

    async def adaptive_routing(self) -> dict[str, Any]:
        await self.pin_threshold(self.args.threshold, "benchmark: adaptive start")
        await self.admin_send("POST", "/admin/routing/adaptive-mode", {"enabled": True})
        await self.admin_send(
            "PATCH",
            "/admin/shadow-eval/config",
            {"enabled": True, "paused": False, "sample_rate": self.args.adaptive_sample_rate},
        )
        await self.reset_breakers()
        routing_before = await self.admin_get("/admin/routing")
        started = now()
        records = await self.run_pass("auto", "adaptive")
        print("  waiting for the Shadow-Eval queue to drain ...")
        drained, queue = await self.wait_for_drain()
        evaluations = await self.collect_evaluations(records)
        history = [
            h
            for h in (await self.admin_get("/admin/routing/history", limit=500))["items"]
            if h["created_at"] >= started
        ]
        routing_after = await self.admin_get("/admin/routing")
        # TTFT probe with sampling off: probe requests must not add judge calls to the cost totals.
        await self.admin_send("PATCH", "/admin/shadow-eval/config", {"enabled": False})
        ttft = await self.ttft_probe("auto")
        return {
            "initial_threshold": self.args.threshold,
            "sample_rate": self.args.adaptive_sample_rate,
            "controller": {
                k: routing_before.get(k)
                for k in (
                    "quality_target",
                    "window_size",
                    "min_evaluations",
                    "cooldown_seconds",
                    "adjustment_step",
                    "increase_margin",
                    "threshold_bounds",
                    "controller_version",
                )
            },
            "started_at": started,
            "finished_at": now(),
            "queue_drained": drained,
            "queue_stats": queue,
            "threshold_before": routing_before["current_threshold"],
            "threshold_after": routing_after["current_threshold"],
            "mode_after": routing_after["mode"],
            "threshold_history": history,
            "requests": records,
            "evaluations": evaluations,
            "ttft": ttft,
        }

    async def wait_for_drain(self) -> tuple[bool, dict[str, Any]]:
        deadline = time.monotonic() + self.args.eval_drain_timeout
        stats: dict[str, Any] = {}
        while time.monotonic() < deadline:
            stats = await self.admin_get("/admin/evaluations/queue")
            dispatcher = stats.get("dispatcher") or {}
            pending = (
                stats["queued"]
                + stats["in_flight"]
                + stats["retry_scheduled"]
                + int(dispatcher.get("inbox_depth") or 0)
            )
            if pending == 0:
                await asyncio.sleep(2)  # let the last commit + controller step land
                return True, stats
            await asyncio.sleep(3)
        return False, stats

    async def collect_evaluations(self, records: list[dict[str, Any]]) -> list[dict[str, Any]]:
        out = []
        keep = (
            "request_id",
            "status",
            "candidate_model",
            "candidate_tier",
            "judge_model",
            "overall_score",
            "dimensions",
            "reason",
            "needs_stronger_model",
            "evaluation_latency_ms",
            "queue_wait_ms",
            "judge_input_tokens",
            "judge_output_tokens",
            "judge_cost",
            "error_type",
            "attempts",
        )
        for rec in records:
            rid = rec.get("request_id")
            if not rid or not rec.get("success"):
                continue
            r = await self.http.get(f"/admin/evaluations/{rid}", headers=self.admin)
            if r.status_code == 200:
                ev = r.json()
                out.append({k: ev.get(k) for k in keep} | {"prompt_id": rec["prompt_id"]})
        return out

    async def reliability(self) -> dict[str, Any]:
        fast = self.model_for("fast")
        await self.pin_threshold(self.args.threshold, "benchmark: reliability")
        await self.admin_send("PATCH", "/admin/shadow-eval/config", {"enabled": False})
        breaker_cfg = (await self.admin_get("/admin/circuit-breakers"))["config"]
        simple = [i for i in load_dataset(Path(self.args.dataset), None) if i["difficulty"] == "simple"]
        scenarios = []
        for failure in ("429", "503"):
            print(f"  scenario: injected {failure} on {fast}")
            await self.reset_breakers()
            scenarios.append(await self.chaos_scenario(fast, failure, simple))
        return {"fast_model": fast, "breaker_config": breaker_cfg, "scenarios": scenarios}

    async def breaker_state(self, model: str) -> str:
        data = await self.admin_get("/admin/circuit-breakers")
        return next(b["effective_state"] for b in data["breakers"] if b["model"] == model)

    async def chaos_scenario(self, fast: str, failure: str, prompts: list[dict[str, Any]]) -> dict[str, Any]:
        n = self.args.reliability_requests
        states = [await self.breaker_state(fast)]
        await self.admin_send(
            "POST",
            "/admin/chaos",
            {"model": fast, "failure_type": failure, "enabled": True, "duration_seconds": self.args.chaos_duration},
        )
        injected_at = time.monotonic()
        during = []
        for i in range(n):
            rec = await self.send(prompts[i % len(prompts)], "auto", 0)
            rec["breaker_state_after"] = await self.breaker_state(fast)
            states.append(rec["breaker_state_after"])
            during.append(rec)
            print(
                f"    {i + 1}/{n} {rec.get('http_status')} served by {rec.get('model')} fallback={rec.get('fallback')}"
            )
        await self.admin_send("DELETE", f"/admin/chaos/{fast}")
        cleared_at = time.monotonic()
        recovery = []
        recovered_after = None
        while time.monotonic() - cleared_at < self.args.recovery_timeout:
            await asyncio.sleep(self.args.recovery_probe_interval)
            rec = await self.send(prompts[0], "auto", 0)
            rec["seconds_since_clear"] = round(time.monotonic() - cleared_at, 2)
            rec["breaker_state_after"] = await self.breaker_state(fast)
            states.append(rec["breaker_state_after"])
            recovery.append(rec)
            if rec.get("success") and rec.get("model") == fast and not rec.get("fallback"):
                recovered_after = rec["seconds_since_clear"]
                break
        transitions = [s for i, s in enumerate(states) if i == 0 or s != states[i - 1]]
        ok = [r for r in during if r.get("success")]
        needed_fallback = [r for r in during if r.get("model") != fast]
        statuses = [str(r.get("http_status")) for r in during]
        return {
            "failure_type": failure,
            "workload": {
                "requests": n,
                "pacing": f"sequential, start interval {self.limiter.interval:.1f} s",
                "prompt_ids": [prompts[i % len(prompts)]["id"] for i in range(n)],
                "chaos_duration_seconds": self.args.chaos_duration,
            },
            "chaos_active_seconds": round(cleared_at - injected_at, 2),
            "requests_during_chaos": during,
            "recovery_probes": recovery,
            "summary": {
                "client_success_rate": round(len(ok) / n, 4) if n else None,
                "client_failures": n - len(ok),
                "client_http_429": statuses.count("429"),
                "client_http_5xx": sum(1 for s in statuses if s.startswith("5")),
                "client_timeouts": statuses.count("client_timeout"),
                "served_by_fallback": sum(1 for r in ok if r.get("fallback")),
                "fallback_success_rate": (
                    round(sum(1 for r in needed_fallback if r.get("success")) / len(needed_fallback), 4)
                    if needed_fallback
                    else None
                ),
                "fallback_models": sorted({r.get("model") for r in ok if r.get("fallback") and r.get("model")}),
                "breaker_transitions": transitions,
                "recovery_seconds_after_clear": recovered_after,
            },
        }

    async def quality(self) -> dict[str, Any]:
        """Judge the same prompt subset from every configuration with one rubric and judge."""
        sources = {}
        for cfg in ("all-frontier", "static-routing", "adaptive-routing"):
            path = self.run_dir / RESULT_FILES[cfg]
            if path.exists():
                sources[cfg] = json.loads(path.read_text(encoding="utf-8"))
        if len(sources) < 2:
            raise SystemExit("quality needs at least two configuration results in the run directory")
        ok_ids = None
        for data in sources.values():
            ids = {
                r["prompt_id"] for r in data["requests"] if r.get("success") and (r.get("response_text") or "").strip()
            }
            ok_ids = ids if ok_ids is None else ok_ids & ids
        subset = select_subset([i for i in self.dataset if i["id"] in (ok_ids or set())], self.args.quality_subset)
        judge, judge_model, close = await build_judge()
        items: list[dict[str, Any]] = []
        try:
            for item in subset:
                for cfg, data in sources.items():
                    rec = next(
                        r for r in data["requests"] if r["prompt_id"] == item["id"] and r.get("repetition", 0) == 0
                    )
                    await self.limiter.wait()
                    items.append(await judge_one(judge, item, rec, cfg))
                    v = items[-1].get("verdict")
                    print(f"  [quality] {item['id']:9} {cfg:16} {rec.get('tier')!s:9} score {v and v['score']}")
        finally:
            await close()
        return {
            "judge_model": judge_model,
            "rubric": "gateway/app/shadow_eval/rubric.py (same as Shadow-Eval), temperature 0",
            "subset": [i["id"] for i in subset],
            "items": items,
        }


# ---------------------------------------------------------------------- quality helpers
def select_subset(items: list[dict[str, Any]], n: int) -> list[dict[str, Any]]:
    """Deterministic, category-stratified subset: round-robin across categories in dataset order."""
    by_cat: dict[str, list[dict[str, Any]]] = {}
    for it in items:
        by_cat.setdefault(it["category"], []).append(it)
    out: list[dict[str, Any]] = []
    while len(out) < n and any(by_cat.values()):
        for cat in list(by_cat):
            if by_cat[cat] and len(out) < n:
                out.append(by_cat[cat].pop(0))
    return out


async def build_judge() -> tuple[Any, str, Any]:
    sys.path.insert(0, str(REPO / "gateway"))
    from app.config import get_settings
    from app.providers.nvidia import NimProvider
    from app.providers.registry import load_provider_configs
    from app.shadow_eval.judge import Judge

    settings = get_settings()
    key = settings.nvidia_nim_api_key.get_secret_value()
    if not key:
        raise SystemExit("quality judging needs NVIDIA_NIM_API_KEY in the environment or .env")
    configs = load_provider_configs(settings.providers_file, settings)
    wanted = settings.shadow_eval_judge_model
    cfg = next((c for c in configs if c.model_id == wanted), None) or next(c for c in configs if c.tier == "frontier")
    client = httpx.AsyncClient(timeout=httpx.Timeout(settings.shadow_eval_judge_timeout_seconds, connect=10.0))
    judge = Judge(
        NimProvider(cfg, client, settings.nvidia_nim_base_url, key),
        max_tokens=settings.shadow_eval_judge_max_tokens,
        timeout_seconds=settings.shadow_eval_judge_timeout_seconds,
        malformed_retries=settings.shadow_eval_malformed_retries,
    )
    return judge, cfg.model_id, client.aclose


async def judge_one(judge: Any, item: dict[str, Any], rec: dict[str, Any], cfg: str) -> dict[str, Any]:
    from app.shadow_eval.schemas import EvalJob

    # Same input as production Shadow-Eval: the original request and the candidate answer only.
    # The dataset's criteria/reference fields document intent for human review; they are not
    # injected, because the judge treats everything inside the request fence as untrusted data.
    job = EvalJob(
        request_id=f"bench-{cfg}-{item['id']}"[:64],
        prompt=item["prompt"],
        candidate_response=rec.get("response_text") or "",
        candidate_model=rec.get("model") or "unknown",
        candidate_tier=rec.get("tier") or "unknown",
        complexity_score=rec.get("complexity"),
        sampled_at=datetime.now(UTC),
    )
    out: dict[str, Any] = {
        "config": cfg,
        "prompt_id": item["id"],
        "category": item["category"],
        "candidate_model": rec.get("model"),
        "candidate_tier": rec.get("tier"),
    }
    try:
        result = await judge.evaluate(job)
    except Exception as exc:  # a judge failure is a recorded result, not a crash
        out["error"] = getattr(exc, "code", type(exc).__name__)
        return out
    out.update(
        verdict=result.verdict.model_dump(),
        judge_latency_ms=round(result.latency_ms, 2),
        judge_calls=result.calls,
        judge_input_tokens=result.input_tokens,
        judge_output_tokens=result.output_tokens,
        judge_cost=result.cost,
    )
    return out


# ---------------------------------------------------------------------- driver
def load_dataset(path: Path, limit: int | None) -> list[dict[str, Any]]:
    items = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    return items[:limit] if limit else items


def git_commit() -> str | None:
    try:
        return subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],  # noqa: S607 - git from PATH
            cwd=REPO,
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        return None


async def main(args: argparse.Namespace) -> int:
    if not args.admin_token:
        raise SystemExit("--admin-token (or GATEWAY_ADMIN_TOKEN) is required: the runner sets routing modes")
    if args.run_dir:
        run_dir = Path(args.run_dir)
        run_dir.mkdir(parents=True, exist_ok=True)  # noqa: ASYNC240 - one-off setup
    else:
        run_dir = Path(args.output_dir) / datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
        run_dir.mkdir(parents=True, exist_ok=False)
    configs = [c for c in CONFIGS if args.config in ("all", c)]
    for cfg in configs:
        if (run_dir / RESULT_FILES[cfg]).exists():
            raise SystemExit(f"{run_dir / RESULT_FILES[cfg]} exists; results are never overwritten (use a new run)")
    bench = Bench(args, run_dir)
    try:
        health = await bench.http.get("/health/providers")
        health.raise_for_status()
        bench.providers = health.json()["providers"]
        snap = await bench.snapshot()
        manifest_path = run_dir / "manifest.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8")) if manifest_path.exists() else {}
        manifest.setdefault("runs", []).append(
            {
                "configs": configs,
                "started_at": now(),
                "target": bench.base,
                "git_commit": git_commit(),
                "client": {"python": sys.version.split()[0], "platform": platform.platform()},
                "args": {k: v for k, v in vars(args).items() if k not in ("api_key", "admin_token")},
                "dataset_size": len(bench.dataset),
                "providers": [
                    {"model": p["model"], "tier": p["tier"], "simulated_price_per_m": p.get("simulated_price_per_m")}
                    for p in bench.providers
                ],
                "gateway_routing_at_start": {
                    k: snap["routing"].get(k)
                    for k in ("mode", "current_threshold", "min_evaluations", "window_size", "cooldown_seconds")
                },
                "shadow_eval_at_start": snap["shadow"],
            }
        )
        manifest_path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
        handlers = {
            "all-frontier": bench.all_frontier,
            "static-routing": bench.static_routing,
            "adaptive-routing": bench.adaptive_routing,
            "reliability": bench.reliability,
            "quality": bench.quality,
        }
        for cfg in configs:
            if cfg == "quality" and args.quality_subset <= 0:
                continue
            print(f"\n=== {cfg} ===")
            try:
                data = await handlers[cfg]()
            finally:
                await bench.restore(snap)
            data["config"] = cfg
            if "requests" in data:
                data["summary"] = summarize_requests(
                    data["requests"], data.get("evaluations") if cfg == "adaptive-routing" else None
                )
            if cfg == "quality":
                data["summary"] = summarize_quality(data["items"])
            path = run_dir / RESULT_FILES[cfg]
            path.write_text(json.dumps(data, indent=2, default=str), encoding="utf-8")
            print(f"  wrote {path}")
            if "summary" in data:
                print(json.dumps(data["summary"].get("cost", data["summary"]), indent=2)[:1500])
        write_comparison(run_dir)
        (Path(args.output_dir) / "latest.txt").write_text(run_dir.name + "\n", encoding="utf-8")
    finally:
        await bench.http.aclose()
    print(f"\nResults: {run_dir}")
    return 0


def write_comparison(run_dir: Path) -> None:
    loaded = {
        cfg: json.loads((run_dir / f).read_text(encoding="utf-8"))
        for cfg, f in RESULT_FILES.items()
        if (run_dir / f).exists() and cfg in ("all-frontier", "static-routing", "adaptive-routing")
    }
    if "all-frontier" in loaded:
        others = {k: v for k, v in loaded.items() if k != "all-frontier"}
        comparison = compare_costs(loaded["all-frontier"], others)
        (run_dir / "comparison.json").write_text(json.dumps(comparison, indent=2), encoding="utf-8")


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--config", default="all", choices=("all", *CONFIGS))
    ap.add_argument("--base-url", default=os.environ.get("GATEWAY_URL", "http://127.0.0.1:8000"))
    ap.add_argument("--api-key", default=os.environ.get("GATEWAY_API_KEY", ""))
    ap.add_argument("--admin-token", default=os.environ.get("GATEWAY_ADMIN_TOKEN", ""))
    ap.add_argument("--dataset", default=str(ROOT / "dataset.jsonl"))
    ap.add_argument("--limit", type=int, default=None, help="use only the first N prompts")
    ap.add_argument("--repetitions", type=int, default=1, help="passes over the dataset per configuration")
    ap.add_argument("--concurrency", type=int, default=2, help="max requests in flight")
    ap.add_argument("--rpm", type=float, default=20.0, help="max request starts per minute (all requests)")
    ap.add_argument("--interval", type=float, default=None, help="seconds between request starts (overrides --rpm)")
    ap.add_argument("--output-dir", default=str(ROOT / "results"))
    ap.add_argument("--run-dir", default=None, help="add configurations to an existing run directory")
    ap.add_argument("--max-tokens", type=int, default=1024, help="same for every configuration")
    ap.add_argument("--temperature", type=float, default=None, help="omit to use each model's default")
    ap.add_argument("--request-timeout", type=float, default=240.0)
    ap.add_argument("--threshold", type=float, default=0.55, help="starting routing threshold (static/adaptive)")
    ap.add_argument("--adaptive-sample-rate", type=float, default=0.5)
    ap.add_argument("--eval-drain-timeout", type=float, default=900.0)
    ap.add_argument("--ttft-samples", type=int, default=5, help="streamed requests per config for TTFT (0 = off)")
    ap.add_argument("--quality-subset", type=int, default=20, help="prompts judged per configuration (0 = off)")
    ap.add_argument("--reliability-requests", type=int, default=8)
    ap.add_argument("--chaos-duration", type=int, default=300, help="chaos rule TTL; cleared explicitly earlier")
    ap.add_argument("--recovery-timeout", type=float, default=120.0)
    ap.add_argument("--recovery-probe-interval", type=float, default=5.0)
    args = ap.parse_args(argv)
    if args.concurrency < 1 or args.concurrency > 4:
        ap.error("--concurrency must be between 1 and 4 (NIM rate limits)")
    if args.interval is None and not 0 < args.rpm <= 40:
        ap.error("--rpm must be in (0, 40]")
    return args


if __name__ == "__main__":
    sys.exit(asyncio.run(main(parse_args())))
