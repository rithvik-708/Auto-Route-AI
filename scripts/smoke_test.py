"""End-to-end smoke test for a running gateway (local or deployed).

Uses the official OpenAI Python SDK for inference (the gateway is OpenAI-compatible) and httpx
for health, admin and SSE checks. About 8-10 NIM calls in total, sent one at a time.

    pip install -r scripts/requirements.txt
    python scripts/smoke_test.py --base-url https://gw.example.com --api-key <client key> \\
        --admin-token <admin token>

Environment fallbacks: GATEWAY_URL, GATEWAY_API_KEY, GATEWAY_ADMIN_TOKEN.

Each check is CRITICAL (the product does not work without it) or OPTIONAL (depends on provider
availability, configuration or timing). The exit code is non-zero only for a CRITICAL failure.
A JSON and a Markdown report are written to scripts/reports/smoke-<UTC timestamp>.{json,md}.

The script restores what it changes: the Shadow-Eval sample rate, the routing mode/threshold
and chaos rules are put back (best effort, also on failure).
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import os
import sys
import time
import traceback
from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
from openai import AsyncOpenAI

REPORT_DIR = Path(__file__).resolve().parent / "reports"
SIMPLE = "What is the capital of France? Answer in one short sentence."
COMPLEX = (
    "Design a fault-tolerant, horizontally scalable rate limiter for a multi-region API gateway. "
    "Compare token bucket and sliding window algorithms, explain how you would keep counters "
    "consistent across regions with Redis, analyse the failure modes, and give pseudocode."
)


@dataclass
class Check:
    number: int
    name: str
    critical: bool
    status: str = "NOT RUN"  # PASS | FAIL | SKIP | WARN
    detail: str = ""
    duration_ms: float = 0.0
    data: dict[str, Any] = field(default_factory=dict)


class Smoke:
    def __init__(self, args: argparse.Namespace) -> None:
        self.base = args.base_url.rstrip("/")
        self.api_key = args.api_key
        self.admin_token = args.admin_token
        self.args = args
        self.http = httpx.AsyncClient(base_url=self.base, timeout=httpx.Timeout(90.0, connect=10.0))
        self.admin = {"X-Admin-Token": self.admin_token} if self.admin_token else {}
        self.client = AsyncOpenAI(base_url=f"{self.base}/v1", api_key=self.api_key or "no-key", max_retries=0)
        self.checks: list[Check] = []
        self.ctx: dict[str, Any] = {}
        self.restore: list[Callable[[], Awaitable[Any]]] = []

    # ------------------------------------------------------------------ harness
    async def run(
        self,
        number: int,
        name: str,
        critical: bool,
        fn: Callable[[Check], Awaitable[None]],
    ) -> Check:
        check = Check(number, name, critical)
        started = time.perf_counter()
        try:
            await fn(check)
            if check.status == "NOT RUN":
                check.status = "PASS"
        except SkipCheck as exc:
            check.status, check.detail = "SKIP", str(exc)
        except AssertionError as exc:
            check.status, check.detail = "FAIL", str(exc) or "assertion failed"
        except Exception as exc:  # every failure becomes a reported result
            check.status = "FAIL"
            check.detail = f"{type(exc).__name__}: {str(exc)[:300]}"
            if self.args.verbose:
                traceback.print_exc()
        check.duration_ms = round((time.perf_counter() - started) * 1000, 1)
        self.checks.append(check)
        flag = "CRITICAL" if critical else "optional"
        print(f"[{check.status:4}] {number:2}. {name} ({flag}, {check.duration_ms:.0f} ms) {check.detail}")
        return check

    async def admin_get(self, path: str, **params: Any) -> dict[str, Any]:
        if not self.admin_token:
            raise SkipCheck("no admin token given (--admin-token)")
        r = await self.http.get(path, headers=self.admin, params=params)
        assert r.status_code == 200, f"GET {path} -> {r.status_code} {r.text[:200]}"
        return r.json()

    async def admin_send(self, method: str, path: str, body: dict[str, Any] | None = None) -> httpx.Response:
        if not self.admin_token:
            raise SkipCheck("no admin token given (--admin-token)")
        return await self.http.request(method, path, headers=self.admin, json=body)

    async def chat(self, prompt: str, **extra: Any) -> tuple[Any, httpx.Headers, float]:
        started = time.perf_counter()
        raw = await self.client.chat.completions.with_raw_response.create(
            model="auto",
            messages=[{"role": "user", "content": prompt}],
            max_tokens=self.args.max_tokens,
            **extra,
        )
        return raw.parse(), raw.headers, (time.perf_counter() - started) * 1000

    # ------------------------------------------------------------------ checks
    async def c01_health(self, c: Check) -> None:
        r = await self.http.get("/health")
        assert r.status_code == 200 and r.json().get("status") == "ok", f"/health -> {r.status_code}"

    async def c02_ready(self, c: Check) -> None:
        r = await self.http.get("/health/ready")
        data = r.json()
        self.ctx["ready"] = data
        assert r.status_code == 200 and data.get("status") == "ready", f"/health/ready -> {r.status_code} {data}"
        workers = data["checks"].get("shadow_eval_workers", {})
        c.data = {"shadow_eval_workers": workers}
        c.detail = f"shadow-eval workers live: {workers.get('live')}"

    async def c03_redis(self, c: Check) -> None:
        status = self.ctx.get("ready", {}).get("checks", {}).get("redis", {})
        assert status.get("status") == "ok", f"redis check: {status}"
        c.detail = f"{status.get('latency_ms')} ms"

    async def c04_postgres(self, c: Check) -> None:
        status = self.ctx.get("ready", {}).get("checks", {}).get("postgres", {})
        assert status.get("status") == "ok", f"postgres check: {status}"
        c.detail = f"{status.get('latency_ms')} ms"

    async def c05_providers(self, c: Check) -> None:
        data = (await self.http.get("/health/providers")).json()
        providers = data.get("providers", [])
        accepting = [p for p in providers if p.get("accepting")]
        self.ctx["providers"] = providers
        self.ctx["fast_model"] = next((p["model"] for p in providers if p["tier"] == "fast"), None)
        c.data = {p["model"]: p["effective_state"] for p in providers}
        assert accepting, "no provider is accepting traffic"
        c.detail = f"{len(accepting)}/{len(providers)} accepting; threshold {data.get('routing_threshold')}"

    async def c06_simple(self, c: Check) -> None:
        resp, headers, ms = await self.chat(SIMPLE)
        self.ctx["simple"] = (resp, headers)
        tier = headers.get("x-gateway-tier")
        c.data = {
            "tier": tier,
            "model": headers.get("x-gateway-model"),
            "latency_ms": round(ms),
        }
        assert tier in {"fast", "balanced"}, f"simple prompt served by {tier!r}"
        c.detail = f"{tier} / {headers.get('x-gateway-model')} / complexity {headers.get('x-gateway-complexity')}"

    async def c07_complex(self, c: Check) -> None:
        _, headers, ms = await self.chat(COMPLEX)
        tier = headers.get("x-gateway-tier")
        c.data = {
            "tier": tier,
            "model": headers.get("x-gateway-model"),
            "latency_ms": round(ms),
        }
        if tier != "frontier":
            # Routing depends on the live threshold; a fallback or a lowered threshold changes it.
            c.status = "WARN"
        complexity, threshold = headers.get("x-gateway-complexity"), headers.get("x-gateway-threshold")
        c.detail = f"{tier} / complexity {complexity} / threshold {threshold}"

    async def c08_non_streaming(self, c: Check) -> None:
        resp, _ = self.ctx.get("simple") or (None, None)
        if resp is None:
            raise SkipCheck("simple request failed")
        text = resp.choices[0].message.content or ""
        assert resp.object == "chat.completion", f"object={resp.object}"
        assert text.strip(), "empty completion text"
        c.detail = f"{len(text)} chars, finish_reason={resp.choices[0].finish_reason}"

    async def c09_streaming(self, c: Check) -> None:
        started = time.perf_counter()
        raw = await self.client.chat.completions.with_raw_response.create(
            model="auto",
            messages=[{"role": "user", "content": "Count from one to five in words."}],
            max_tokens=self.args.max_tokens,
            stream=True,
            stream_options={"include_usage": True},
        )
        stream = raw.parse()
        first: float | None = None
        chunks, text, usage = 0, "", None
        async for chunk in stream:
            chunks += 1
            if chunk.choices and chunk.choices[0].delta.content:
                first = first or (time.perf_counter() - started) * 1000
                text += chunk.choices[0].delta.content
            if chunk.usage:
                usage = chunk.usage
        assert chunks > 0 and text.strip(), "stream produced no content"
        c.data = {
            "chunks": chunks,
            "ttft_ms": round(first or 0),
            "usage": bool(usage),
            "tier": raw.headers.get("x-gateway-tier"),
        }
        c.detail = f"{chunks} chunks, TTFT {first:.0f} ms, usage reported: {bool(usage)}"

    async def c10_metadata(self, c: Check) -> None:
        _, headers = self.ctx.get("simple") or (None, None)
        if headers is None:
            raise SkipCheck("simple request failed")
        required = [
            "x-gateway-request-id",
            "x-gateway-model",
            "x-gateway-tier",
            "x-gateway-complexity",
            "x-gateway-fallback",
        ]
        missing = [h for h in required if not headers.get(h)]
        assert not missing, f"missing headers: {missing}"
        self.ctx["simple_request_id"] = headers["x-gateway-request-id"]
        c.data = {
            h: headers.get(h)
            for h in [
                *required,
                "x-gateway-cost-usd",
                "x-gateway-savings-usd",
                "x-gateway-overhead-ms",
            ]
        }
        c.detail = f"cost ${headers.get('x-gateway-cost-usd')} saved ${headers.get('x-gateway-savings-usd')}"

    async def c11_telemetry(self, c: Check) -> None:
        rid = self.ctx.get("simple_request_id")
        if not rid:
            raise SkipCheck("no request id")
        for _ in range(20):
            data = await self.admin_get("/admin/analytics/requests", hours=1, page_size=100)
            match = next((i for i in data["items"] if i["request_id"] == rid), None)
            if match:
                c.detail = f"row found: tier={match['tier']} cost={match.get('cost')}"
                return
            await asyncio.sleep(0.5)
        raise AssertionError(f"request {rid} not found in /admin/analytics/requests after 10 s")

    async def c12_13_shadow_eval(self, c12: Check) -> None:
        """Temporarily sample 100% so one request is guaranteed to be queued, then restore."""
        cfg = await self.admin_get("/admin/shadow-eval/config")
        original = {"enabled": cfg["enabled"], "sample_rate": cfg["sample_rate"]}
        self.restore.append(lambda: self.admin_send("PATCH", "/admin/shadow-eval/config", original))
        r = await self.admin_send("PATCH", "/admin/shadow-eval/config", {"enabled": True, "sample_rate": 1.0})
        assert r.status_code == 200, f"config PATCH -> {r.status_code}"
        try:
            _, headers, _ = await self.chat("Name three primary colors.")
        finally:
            await self.admin_send("PATCH", "/admin/shadow-eval/config", original)
        rid = headers.get("x-gateway-request-id")
        self.ctx["eval_request_id"] = rid
        if headers.get("x-gateway-tier") not in cfg["eligible_tiers"]:
            raise SkipCheck(
                f"request served by {headers.get('x-gateway-tier')}, not an eligible tier {cfg['eligible_tiers']}"
            )
        c12.detail = f"request {rid[:8]} sampled at rate 1.0 (restored to {original['sample_rate']})"
        c12.data = {"workers": cfg["worker_running"], "request_id": rid}

    async def c13_eval_done(self, c: Check) -> None:
        rid = self.ctx.get("eval_request_id")
        if not rid:
            raise SkipCheck("no sampled request")
        deadline = time.monotonic() + self.args.eval_timeout
        while time.monotonic() < deadline:
            r = await self.http.get(f"/admin/evaluations/{rid}", headers=self.admin)
            if r.status_code == 200:
                ev = r.json()
                c.data = {
                    k: ev.get(k)
                    for k in (
                        "status",
                        "overall_score",
                        "judge_model",
                        "evaluation_latency_ms",
                        "judge_cost",
                    )
                }
                assert ev.get("status") == "completed", f"evaluation status {ev.get('status')} ({ev.get('error_type')})"
                c.detail = (
                    f"score {ev['overall_score']}/5 by {ev['judge_model']} in {ev['evaluation_latency_ms']:.0f} ms"
                )
                return
            await asyncio.sleep(2)
        raise AssertionError(f"no evaluation after {self.args.eval_timeout:.0f} s (is a worker running?)")

    async def c14_threshold(self, c: Check) -> None:
        before = await self.admin_get("/admin/routing")
        self.restore.append(self._restore_routing(before))
        target = round(min(0.85, max(0.25, before["current_threshold"] + 0.05)), 2)
        r = await self.admin_send(
            "PATCH",
            "/admin/routing/threshold",
            {"threshold": target, "reason": "smoke test"},
        )
        assert r.status_code == 200, f"PATCH threshold -> {r.status_code} {r.text[:200]}"
        mid = await self.admin_get("/admin/routing")
        assert mid["mode"] == "manual" and abs(mid["current_threshold"] - target) < 1e-9, f"after PATCH: {mid}"
        await self._restore_routing(before)()
        after = await self.admin_get("/admin/routing")
        assert after["mode"] == before["mode"], "mode not restored"
        history = await self.admin_get("/admin/routing/history", limit=5)
        c.data = {
            "adaptive_evaluations": before.get("evaluation_count"),
            "window": before.get("window_size"),
        }
        c.detail = (
            f"manual update + restore OK; adaptive controller: {before.get('evaluation_count')}/"
            f"{before.get('min_evaluations')} evals in window, last change {before.get('last_adjustment_source')}; "
            f"history rows {len(history['items'])}"
        )

    def _restore_routing(self, before: dict[str, Any]) -> Callable[[], Awaitable[Any]]:
        async def restore() -> None:
            await self.admin_send(
                "PATCH",
                "/admin/routing/threshold",
                {
                    "threshold": before["current_threshold"],
                    "reason": "smoke test restore",
                },
            )
            if before["mode"] == "adaptive":
                await self.admin_send("POST", "/admin/routing/adaptive-mode", {"enabled": True})

        return restore

    async def c15_breakers(self, c: Check) -> None:
        data = await self.admin_get("/admin/circuit-breakers")
        items = data.get("breakers") or data.get("providers") or data
        c.data = {"breakers": items}
        c.detail = "readable"

    async def c16_17_chaos_fallback(self, c16: Check) -> None:
        fast = self.ctx.get("fast_model")
        if not fast:
            raise SkipCheck("no fast-tier model registered")
        chaos = await self.admin_get("/admin/chaos")
        if not chaos.get("chaos_enabled", True):
            raise SkipCheck("chaos disabled on the gateway (GATEWAY_CHAOS_ENABLED=false)")
        self.restore.append(lambda: self.admin_send("DELETE", f"/admin/chaos/{fast}"))
        r = await self.admin_send(
            "POST",
            "/admin/chaos",
            {"model": fast, "failure_type": "503", "duration_seconds": 60},
        )
        assert r.status_code == 200, f"inject -> {r.status_code} {r.text[:200]}"
        active = await self.admin_get("/admin/chaos")
        assert any(a.get("model") == fast for a in active.get("active", [])), "chaos rule not active"
        c16.detail = f"503 injected on {fast}"
        self.ctx["chaos_injected"] = fast

    async def c17_fallback(self, c: Check) -> None:
        fast = self.ctx.get("chaos_injected")
        if not fast:
            raise SkipCheck("chaos not injected")
        try:
            resp, headers, _ = await self.chat(SIMPLE)
            c.data = {
                "status": 200,
                "served_by": headers.get("x-gateway-model"),
                "fallback": headers.get("x-gateway-fallback"),
                "reason": headers.get("x-gateway-fallback-reason"),
            }
            assert headers.get("x-gateway-fallback") == "true", f"no fallback recorded: {c.data}"
            assert headers.get("x-gateway-model") != fast, "served by the failing model"
            assert (resp.choices[0].message.content or "").strip(), "fallback answer empty"
            c.detail = f"{fast} -> {headers.get('x-gateway-model')} ({headers.get('x-gateway-fallback-reason')})"
        finally:
            await self.admin_send("DELETE", f"/admin/chaos/{fast}")
            await self.admin_send("POST", f"/admin/circuit-breakers/{fast}/reset")

    async def c18_analytics(self, c: Check) -> None:
        paths = [
            "/admin/analytics/overview",
            "/admin/analytics/costs",
            "/admin/analytics/latency",
            "/admin/analytics/requests",
            "/admin/providers/metrics",
            "/admin/evaluations",
            "/admin/evaluations/summary",
            "/admin/evaluations/queue",
            "/admin/routing",
            "/admin/routing/history",
            "/admin/shadow-eval/config",
        ]
        for p in paths:
            await self.admin_get(p)
        costs = (await self.admin_get("/admin/analytics/costs", hours=1))["costs"]
        c.data = {
            k: costs.get(k)
            for k in (
                "actual_cost",
                "frontier_baseline_cost",
                "shadow_eval_cost",
                "net_cost",
                "net_savings_pct",
            )
        }
        c.detail = (
            f"{len(paths)} endpoints OK; last hour net savings {costs.get('net_savings_pct')}% (simulated prices)"
        )

    async def c19_sse(self, c: Check) -> None:
        if not self.admin_token:
            raise SkipCheck("no admin token given (--admin-token)")
        seen: list[str] = []

        async def listen() -> None:
            async with self.http.stream("GET", "/admin/events/stream", headers=self.admin, timeout=30.0) as r:
                assert r.status_code == 200, f"stream -> {r.status_code}"
                assert r.headers.get("content-type", "").startswith("text/event-stream")
                async for line in r.aiter_lines():
                    if line.startswith("event:"):
                        seen.append(line.split(":", 1)[1].strip())
                        if "inference_completed" in seen:
                            return

        task = asyncio.create_task(listen())
        await asyncio.sleep(1.0)
        await self.chat("Say OK.")
        try:
            await asyncio.wait_for(task, timeout=25)
        except TimeoutError:
            task.cancel()
        assert "inference_completed" in seen, f"events seen: {seen}"
        c.detail = f"events: {', '.join(dict.fromkeys(seen))}"

    async def c20_errors(self, c: Check) -> None:
        results: dict[str, int] = {}
        body = {"model": "auto", "messages": [{"role": "user", "content": "hi"}]}
        unauth = await self.http.post("/v1/chat/completions", json=body)
        results["no_api_key"] = unauth.status_code
        bad = await self.http.post(
            "/v1/chat/completions",
            json={"model": "auto", "messages": []},
            headers=self._auth(),
        )
        results["empty_messages"] = bad.status_code
        unknown = await self.http.post(
            "/v1/chat/completions",
            json={**body, "model": "no-such-model"},
            headers=self._auth(),
        )
        results["unknown_model"] = unknown.status_code
        big = await self.http.post(
            "/v1/chat/completions",
            content=json.dumps(
                {
                    "model": "auto",
                    "messages": [{"role": "user", "content": "x" * 2_000_000}],
                }
            ),
            headers={**self._auth(), "content-type": "application/json"},
        )
        results["oversized_body"] = big.status_code
        admin = await self.http.get("/admin/routing", headers={"X-Admin-Token": "wrong"})
        results["bad_admin_token"] = admin.status_code
        c.data = results
        problems = []
        if results["no_api_key"] != 401:
            problems.append(f"no API key -> {results['no_api_key']} (client auth disabled?)")
        if results["empty_messages"] != 400:
            problems.append(f"empty messages -> {results['empty_messages']}")
        if results["unknown_model"] not in (400, 404):
            problems.append(f"unknown model -> {results['unknown_model']}")
        if results["oversized_body"] != 413:
            problems.append(f"oversized body -> {results['oversized_body']}")
        if results["bad_admin_token"] != 401:
            problems.append(f"bad admin token -> {results['bad_admin_token']}")
        for resp in (bad, unknown, admin):
            assert "Traceback" not in resp.text, "stack trace in error response"
        assert all(s < 500 for s in results.values()), f"server error in error handling: {results}"
        if problems:
            c.status = "WARN"
            c.detail = "; ".join(problems)
        else:
            c.detail = ", ".join(f"{k}={v}" for k, v in results.items())

    def _auth(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.api_key}"} if self.api_key else {}

    # ------------------------------------------------------------------ driver
    async def main(self) -> int:
        plan: list[tuple[int, str, bool, Callable[[Check], Awaitable[None]]]] = [
            (1, "Public gateway health", True, self.c01_health),
            (2, "Readiness endpoint", True, self.c02_ready),
            (3, "Redis connectivity", True, self.c03_redis),
            (4, "PostgreSQL connectivity", True, self.c04_postgres),
            (5, "Provider availability", True, self.c05_providers),
            (6, "Simple request routing", True, self.c06_simple),
            (7, "Complex request routing", False, self.c07_complex),
            (8, "Non-streaming inference", True, self.c08_non_streaming),
            (9, "Streaming inference", True, self.c09_streaming),
            (10, "Response metadata", True, self.c10_metadata),
            (11, "Request telemetry persistence", True, self.c11_telemetry),
            (12, "Shadow-Eval job creation", False, self.c12_13_shadow_eval),
            (13, "Evaluation completion (real judge)", False, self.c13_eval_done),
            (14, "Threshold update + adaptive state", False, self.c14_threshold),
            (15, "Circuit-breaker status", True, self.c15_breakers),
            (16, "Chaos injection", False, self.c16_17_chaos_fallback),
            (17, "Actual fallback under chaos", False, self.c17_fallback),
            (18, "Dashboard analytics endpoints", True, self.c18_analytics),
            (19, "SSE connection", True, self.c19_sse),
            (20, "Graceful error handling", True, self.c20_errors),
        ]
        print(f"Smoke test against {self.base}  ({datetime.now(UTC).isoformat(timespec='seconds')})\n")
        try:
            for number, name, critical, fn in plan:
                if self.args.skip_chaos and number in (16, 17):
                    self.checks.append(Check(number, name, critical, "SKIP", "--skip-chaos"))
                    continue
                await self.run(number, name, critical, fn)
        finally:
            for undo in reversed(self.restore):
                with contextlib.suppress(Exception):
                    await undo()
            await self.http.aclose()
            await self.client.close()
        return self.report()

    def report(self) -> int:
        critical_failures = [c for c in self.checks if c.critical and c.status == "FAIL"]
        counts: dict[str, int] = {}
        for c in self.checks:
            counts[c.status] = counts.get(c.status, 0) + 1
        stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
        REPORT_DIR.mkdir(parents=True, exist_ok=True)
        result = {
            "target": self.base,
            "finished_at": datetime.now(UTC).isoformat(),
            "summary": counts,
            "critical_failures": len(critical_failures),
            "verdict": "FAIL" if critical_failures else "PASS",
            "checks": [asdict(c) for c in self.checks],
        }
        json_path = REPORT_DIR / f"smoke-{stamp}.json"
        json_path.write_text(json.dumps(result, indent=2, default=str), encoding="utf-8")
        lines = [
            f"# Smoke test — {self.base}",
            "",
            f"Finished {result['finished_at']}. Verdict **{result['verdict']}** ({counts}).",
            "",
            "| # | Check | Class | Result | Detail |",
            "|---|---|---|---|---|",
        ]
        for c in self.checks:
            detail = c.detail.replace("|", "/")
            lines.append(
                f"| {c.number} | {c.name} | {'critical' if c.critical else 'optional'} | {c.status} | {detail} |"
            )
        (REPORT_DIR / f"smoke-{stamp}.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
        print(f"\n{counts}  verdict={result['verdict']}  report={json_path}")
        return 1 if critical_failures else 0


class SkipCheck(Exception):
    pass


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--base-url", default=os.environ.get("GATEWAY_URL", "http://127.0.0.1:8000"))
    ap.add_argument("--api-key", default=os.environ.get("GATEWAY_API_KEY", ""))
    ap.add_argument("--admin-token", default=os.environ.get("GATEWAY_ADMIN_TOKEN", ""))
    ap.add_argument("--skip-chaos", action="store_true", help="do not inject chaos (checks 16-17)")
    ap.add_argument(
        "--eval-timeout",
        type=float,
        default=120.0,
        help="seconds to wait for the judge",
    )
    ap.add_argument("--max-tokens", type=int, default=400)
    ap.add_argument("--verbose", action="store_true")
    return ap.parse_args(argv)


if __name__ == "__main__":
    sys.exit(asyncio.run(Smoke(parse_args()).main()))
