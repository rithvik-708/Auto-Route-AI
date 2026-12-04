"""NVIDIA NIM connectivity validation.

For each configured model this script distinguishes:
  config     – the API key is present (never printed) and the model is in the registry
  auth       – the API accepted our credential (no 401/403)
  endpoint   – the model endpoint is reachable (no 404 / network error)
  request    – one minimal non-streaming request succeeded
  streaming  – one streaming request produced chunks and a [DONE] terminator
  stream_usage – the stream reported token usage (stream_options.include_usage)

It makes at most one non-streaming and one streaming request per model (plus one retry
without stream_options if the provider rejects that field), pausing between calls to respect
the free-tier rate limit.

Usage:  python scripts/test_nim.py [--model MODEL_ID] [--delay SECONDS] [--json]
"""

from __future__ import annotations

import argparse
import asyncio
import dataclasses
import json
import sys
import time
from dataclasses import dataclass, field
from typing import Any

import _bootstrap  # noqa: F401  (adds gateway/ to sys.path)
import httpx

from app.config import get_settings
from app.core.exceptions import InvalidRequestError, ProviderAuthError, ProviderError
from app.providers.base import ProviderConfig
from app.providers.nvidia import NimProvider
from app.providers.registry import load_provider_configs

PROMPT = [{"role": "user", "content": "Reply with the single word: pong"}]


@dataclass
class ModelReport:
    model: str
    tier: str
    in_catalog: bool | None = None
    auth_ok: bool | None = None
    endpoint_ok: bool | None = None
    request_ok: bool | None = None
    request_latency_ms: float | None = None
    usage: dict[str, Any] | None = None
    reply_preview: str | None = None
    streaming_ok: bool | None = None
    stream_ttft_ms: float | None = None
    stream_total_ms: float | None = None
    stream_chunks: int = 0
    stream_done: bool = False
    stream_usage: dict[str, Any] | None = None
    stream_usage_supported: bool | None = None
    errors: list[dict[str, Any]] = field(default_factory=list)


def _err(stage: str, exc: ProviderError) -> dict[str, Any]:
    return {
        "stage": stage,
        "type": type(exc).__name__,
        "code": exc.code,
        "upstream_status": exc.upstream_status,
        "message": exc.message,
    }


async def check_catalog(client: httpx.AsyncClient, base_url: str, api_key: str) -> tuple[set[str] | None, str]:
    try:
        r = await client.get(
            f"{base_url.rstrip('/')}/models", headers={"Authorization": f"Bearer {api_key}"}, timeout=20
        )
    except httpx.HTTPError as exc:
        return None, f"network error: {type(exc).__name__}"
    if r.status_code != 200:
        return None, f"HTTP {r.status_code}"
    try:
        return {m["id"] for m in r.json().get("data", [])}, "ok"
    except (ValueError, KeyError, TypeError):
        return None, "malformed /models response"


async def run_stream(provider: NimProvider, report: ModelReport) -> None:
    payload = {"messages": PROMPT, "max_tokens": 16, "temperature": 0}
    start = time.perf_counter()
    stream = await provider.open_stream(payload)
    try:
        async for event in stream.events():
            if event.is_done:
                report.stream_done = True
                break
            report.stream_chunks += 1
            if report.stream_ttft_ms is None:
                report.stream_ttft_ms = round((time.perf_counter() - start) * 1000, 1)
            try:
                chunk = json.loads(event.data)
            except json.JSONDecodeError:
                continue
            if isinstance(chunk, dict) and chunk.get("usage"):
                report.stream_usage = chunk["usage"]
    finally:
        await stream.aclose()
    report.stream_total_ms = round((time.perf_counter() - start) * 1000, 1)


async def validate_model(
    cfg: ProviderConfig, client: httpx.AsyncClient, base_url: str, api_key: str, catalog: set[str] | None, delay: float
) -> ModelReport:
    report = ModelReport(model=cfg.model_id, tier=cfg.tier.value)
    report.in_catalog = None if catalog is None else cfg.model_id in catalog
    provider = NimProvider(cfg, client, base_url, api_key)

    # 1) Non-streaming request
    try:
        resp = await provider.chat({"messages": PROMPT, "max_tokens": 16, "temperature": 0})
        report.auth_ok = report.endpoint_ok = report.request_ok = True
        report.request_latency_ms = round(resp.latency_ms, 1)
        report.usage = resp.body.get("usage")
        msg = resp.body["choices"][0].get("message") or {}
        report.reply_preview = (msg.get("content") or msg.get("reasoning_content") or "")[:60]
    except ProviderError as exc:
        report.request_ok = False
        report.errors.append(_err("request", exc))
        report.auth_ok = not isinstance(exc, ProviderAuthError)
        report.endpoint_ok = exc.code not in ("upstream_model_not_found", "upstream_network_error")

    if report.auth_ok is False or report.endpoint_ok is False or not cfg.supports_streaming:
        return report
    await asyncio.sleep(delay)

    # 2) Streaming request (with usage reporting); one fallback attempt without stream_options.
    try:
        await run_stream(provider, report)
        report.streaming_ok = report.stream_chunks > 0 and report.stream_done
        report.stream_usage_supported = report.stream_usage is not None
    except InvalidRequestError as exc:
        report.errors.append(_err("stream(include_usage)", exc))
        await asyncio.sleep(delay)
        no_usage = dataclasses.replace(cfg, supports_stream_usage=False)
        try:
            await run_stream(NimProvider(no_usage, client, base_url, api_key), report)
            report.streaming_ok = report.stream_chunks > 0 and report.stream_done
            report.stream_usage_supported = False
        except ProviderError as exc2:
            report.streaming_ok = False
            report.errors.append(_err("stream", exc2))
    except ProviderError as exc:
        report.streaming_ok = False
        report.errors.append(_err("stream", exc))
    return report


def _mark(v: bool | None) -> str:
    return {True: "OK  ", False: "FAIL", None: "n/a "}[v]


async def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--model", action="append", help="Only test this model ID (repeatable)")
    parser.add_argument("--delay", type=float, default=3.0, help="Seconds between upstream calls")
    parser.add_argument("--json", action="store_true", help="Emit JSON instead of a table")
    args = parser.parse_args()

    settings = get_settings()
    api_key = settings.nvidia_nim_api_key.get_secret_value()
    key_status = f"present ({len(api_key)} chars, not shown)" if api_key else "MISSING"
    print(f"[config] NVIDIA_NIM_API_KEY: {key_status}")
    print(f"[config] base URL: {settings.nvidia_nim_base_url}")
    if not api_key:
        print("Set NVIDIA_NIM_API_KEY in .env or gateway/.env and re-run.", file=sys.stderr)
        return 2

    configs = load_provider_configs(settings.providers_file, settings)
    if args.model:
        configs = [c for c in configs if c.model_id in set(args.model)]
    print(f"[config] models configured: {len(configs)}")

    async with httpx.AsyncClient() as client:
        catalog, status = await check_catalog(client, settings.nvidia_nim_base_url, api_key)
        print(f"[api] GET /models: {status}" + (f" ({len(catalog)} models listed)" if catalog else ""))
        reports = []
        for i, cfg in enumerate(configs):
            if i:
                await asyncio.sleep(args.delay)
            print(f"[test] {cfg.tier.value:<9} {cfg.model_id} ...", flush=True)
            reports.append(
                await validate_model(cfg, client, settings.nvidia_nim_base_url, api_key, catalog, args.delay)
            )

    if args.json:
        print(json.dumps([dataclasses.asdict(r) for r in reports], indent=2))
    else:
        print()
        header = (
            f"{'model':<42} {'tier':<9} {'catalog':<7} {'auth':<5} {'endpt':<5} {'req':<5} "
            f"{'lat_ms':>8} {'stream':<6} {'ttft':>7} {'s_usage':<7}"
        )
        print(header)
        print("-" * len(header))
        for r in reports:
            print(
                f"{r.model:<42} {r.tier:<9} {_mark(r.in_catalog):<7} {_mark(r.auth_ok):<5} {_mark(r.endpoint_ok):<5} "
                f"{_mark(r.request_ok):<5} {r.request_latency_ms or '-':>8} {_mark(r.streaming_ok):<6} "
                f"{r.stream_ttft_ms or '-':>7} {_mark(r.stream_usage_supported):<7}"
            )
        for r in reports:
            if r.usage or r.stream_usage:
                print(f"  usage   {r.model}: non-stream={r.usage} stream={r.stream_usage}")
            if r.reply_preview:
                print(f"  reply   {r.model}: {r.reply_preview!r}")
            for e in r.errors:
                print(
                    f"  error   {r.model} [{e['stage']}] {e['type']} code={e['code']} "
                    f"upstream={e['upstream_status']}: {e['message']}"
                )
    return 0 if any(r.request_ok for r in reports) else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
