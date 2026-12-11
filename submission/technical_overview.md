# Technical overview

## Request path

1. **FastAPI gateway** (`gateway/app`) exposes OpenAI's `/v1/chat/completions` and `/v1/models`, so
   any OpenAI SDK switches over by changing `base_url`. Pure-ASGI middleware adds a request ID,
   enforces the body-size limit and writes JSON access logs without buffering streams.
2. **Complexity classifier** (`core/complexity.py`) scores the request in [0, 1] from six local
   features: length, code, reasoning, structure, math, context depth. It blends a weighted mean with
   a noisy-OR of the intent signals, runs in milliseconds, and sits behind a protocol so a learned
   model can replace it.
3. **Router** (`core/router.py`): a pure function. Score below the Redis-held threshold → fast chain
   (fast → balanced → backup), otherwise frontier chain (frontier → balanced → backup). Models whose
   circuit is OPEN are skipped.
4. **FallbackExecutor** (`core/fallback.py`) tries each candidate at most once, with bounded,
   jittered retries for retryable errors only. Errors are normalised so a 429, a 503, a timeout and a
   retired model (410) all fail over, while client errors (400) do not.
5. **NVIDIA NIM integration** (`providers/nvidia.py`): one pooled `httpx.AsyncClient` to
   `integrate.api.nvidia.com`. Streaming relays SSE chunks in order and requests usage, so streamed
   requests are priced too. Four tiers are configured in `providers.yaml`.
6. **Pricing** (`core/pricing.py`): provider-reported tokens × **simulated** per-1M-token prices.
   Without usage, the cost is null, never estimated.

## Shared state: Redis

| Use | Mechanism |
|---|---|
| Circuit breakers | Per-model CLOSED/OPEN/HALF_OPEN in Lua scripts (atomic across instances), 60 s rolling window, p95 with sample count |
| Routing threshold and mode | Plain keys read on every request. Updated with a Lua compare-and-set |
| Chaos rules | Per-model JSON with a TTL, injected inside the provider call (the real failure path) |
| Shadow-Eval queue | Redis Streams consumer group, retry ZSET, dead-letter stream |
| Live events | Capped stream `gateway:events` → SSE |
| Rate limits / heartbeats | Minute buckets / 30 s TTL keys |

## Durable data: PostgreSQL

`inference_requests` (one row per request: routing decision, tokens, cost, latency, fallback, no
prompt text), `shadow_evaluations` (judge scores, latency, judge tokens and cost), and
`routing_threshold_history`. Async SQLAlchemy, with versioned Alembic migrations run as a
pre-deploy step. Writes go through a bounded in-memory queue and a batch writer, so the database
never sits on the request path.

## Shadow-Eval

After a response is returned, a deterministic sampler (`sha256(request_id) < rate`) picks
successful Fast-tier answers. They go into a bounded in-process inbox and then into the Redis
Stream (deduplicated by request ID). Workers, either in-process or a separate `python -m app.worker`
service, read with `XREADGROUP` and reclaim crashed consumers' jobs with `XAUTOCLAIM`. They call
the frontier **judge** at temperature 0 with a nonce-fenced, injection-resistant rubric, validate
its strict JSON output (five 1–5 dimensions, an overall score, a reason, `needs_stronger_model`),
persist the row and only then acknowledge. Failures retry with full-jitter backoff and end in a
dead-letter queue. The judge reads the frontier breaker but never trips it.

## Adaptive controller

`shadow_eval/adaptation.py`: after each evaluation it computes the rolling mean of the last N
Fast-tier scores. If at least M new evaluations exist and the cooldown has passed, it lowers the
threshold when the mean is below target (more Frontier traffic) and raises it when the mean is above
target plus a margin (more Fast traffic). The result is clamped to bounds. A Redis lock plus CAS
make concurrent workers apply a change once. Each change is logged to PostgreSQL and published as an
event. Manual mode pins the threshold.

## Next.js dashboard

App Router + TypeScript + Tailwind + Recharts + TanStack Query. One shared `EventSource` drives query
invalidation, and SSE reconnects resume from `Last-Event-ID`. A server-side route proxies only
`admin/*` and `health/*` to the gateway and adds the admin token, so the browser never holds it.
Native EventSource can't send headers, and this solves that too. HTTP Basic auth protects the whole
dashboard in production.

## Quality engineering

- 282 backend tests against real Redis and Postgres, with mocked NIM. 47 dashboard tests.
- A 20-check end-to-end smoke test with the official OpenAI SDK against a running gateway.
- A reproducible benchmark (`benchmarks/`) with timestamped raw results and a generated report.
- Production startup validation, a non-root Docker image, a pinned lock file, secret redaction
  tests, and a security review (`docs/SECURITY.md`).
