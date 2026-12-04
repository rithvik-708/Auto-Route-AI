# LLM Inference Gateway

An OpenAI-compatible, cost-aware inference gateway in front of NVIDIA NIM. It scores each request's
complexity locally, routes cheap requests to a fast model and hard ones to a frontier model, and
fails over automatically when a provider rate-limits, errors or times out. A Redis-backed circuit
breaker, chaos-injection admin API and PostgreSQL telemetry make the behaviour observable and
demonstrable.

**Day 2** adds a quality feedback loop and a control room: a sample of Fast-tier answers is graded
asynchronously by the frontier model (Shadow-Eval), an adaptive controller moves the routing
threshold based on those AI-judge scores, every gateway event is streamed over SSE, and a Next.js
dashboard (`dashboard/`) shows it all on real data. See [Day 2](#day-2--shadow-eval-adaptive-routing-control-room).

> **Prices are simulated** (USD per 1M tokens) for benchmarking cost-aware routing; they are not
> NVIDIA billing rates. Savings = cost on the frontier model − cost on the model actually used,
> computed only from token usage the provider reports (never estimated).

## Architecture

```text
 client (any OpenAI SDK)
        │  POST /v1/chat/completions   (model=auto | <model id>, stream=true|false)
        ▼
 ┌──────────────────────────── FastAPI gateway ─────────────────────────────┐
 │ RequestID + access-log middleware (pure ASGI, streaming-safe, JSON logs) │
 │                                                                          │
 │  InferenceService                                                        │
 │   1. ComplexityClassifier ── local heuristic, ~0.05–5 ms, score ∈ [0,1]  │
 │   2. Router ──────────────── threshold (Redis) + breaker health          │
 │        fast intent:     fast → balanced → backup                         │
 │        frontier intent: frontier → balanced → backup                     │
 │   3. FallbackExecutor ───── per candidate: breaker permit → bounded      │
 │        retry (jittered backoff, retryable errors only) → record outcome  │
 │   4. Provider = ChaosAwareProvider( NimProvider )  ← chaos rules (Redis)  │
 │   5. pricing → headers / SSE usage comment → telemetry queue             │
 └──────────┬──────────────────────────────┬───────────────────┬────────────┘
            ▼                              ▼                   ▼
   NVIDIA NIM (httpx pool)     Redis: breakers, threshold,   PostgreSQL:
   integrate.api.nvidia.com     chaos rules (Lua, atomic)     inference_requests
```

| Concern | Where | Notes |
|---|---|---|
| OpenAI API | `gateway/app/api/chat.py`, `schemas/openai.py` | streaming + non-streaming, `/v1/models` |
| Complexity | `core/complexity.py` | 6 weighted features, configurable `ComplexityWeights`, swappable `ComplexityClassifier` protocol |
| Routing | `core/router.py` | pure function → `RoutingDecision`; deterministic |
| Failover | `core/fallback.py` | each provider at most once, bounded attempts, no switch after first stream chunk |
| Providers | `providers/` (`providers.yaml`) | config-driven registry, error normalisation |
| Circuit breaker | `resilience/circuit_breaker.py` | Lua scripts; per-model CLOSED/OPEN/HALF_OPEN; 60 s rolling window; p95 with sample count |
| Chaos | `resilience/chaos.py`, `api/admin.py` | injected in the provider layer → real error pipeline |
| Telemetry | `services/telemetry.py`, `db/models.py` | bounded async queue → batched inserts, explicit drop counters |
| Health | `api/health.py`, `api/admin.py` | real Redis/Postgres/breaker state |

### Models

| Tier | Model ID | Sim. $ in / out per 1M |
|---|---|---|
| fast | `nvidia/nemotron-3.5-lightning-30b-a3b` | 0.15 / 0.45 |
| balanced | `minimaxai/minimax-m3.1-flash` ¹ | 0.30 / 0.90 |
| frontier | `nvidia/nemotron-3-ultra-550b-a55b` | 3.00 / 12.00 |
| backup | `mistralai/mistral-large-4-1t-a52b` ¹ | `GATEWAY_BACKUP_*_PRICE` (default 0.60 / 0.60) |

¹ The spec's `deepseek-ai/deepseek-v4.1-flash` and `meta/llama-3.3-70b-instruct` return **HTTP 410
(retired)** on NIM, so substitutes are configured. Override any tier with `GATEWAY_MODEL_FAST`,
`_BALANCED`, `_FRONTIER`, `_BACKUP`. Re-check availability with `make nim-test`.

## Quick start

Prerequisites: Python 3.12+, Docker (Desktop), an NVIDIA NIM API key (build.nvidia.com).

```bash
cp gateway/.env.example .env           # then set NVIDIA_NIM_API_KEY (never commit it)
make install                           # venv + pinned deps        (Windows: .\tasks.ps1 install)
make docker-up                         # Redis :6379, Postgres :5433 (host port 5433 avoids a local 5432)
make nim-test                          # validate each model: auth, endpoint, request, streaming, usage
make dev                               # gateway on http://127.0.0.1:8000
```

On Windows PowerShell use `.\tasks.ps1 <target>` for every `make <target>`.

Try it:

```bash
curl -s -D - http://127.0.0.1:8000/v1/chat/completions -H 'content-type: application/json' \
  -d '{"model":"auto","messages":[{"role":"user","content":"What is HTTP?"}],"max_tokens":400}'
```

```python
from openai import OpenAI
client = OpenAI(base_url="http://127.0.0.1:8000/v1", api_key="unused-unless-GATEWAY_API_KEYS-set")
r = client.chat.completions.with_raw_response.create(model="auto", messages=[{"role": "user", "content": "What is HTTP?"}])
print(r.headers["x-gateway-tier"], r.parse().choices[0].message.content)
```

> The NIM models are reasoning models: they spend tokens on `reasoning_content` first, so give
> `max_tokens` headroom (≥ 300) or the visible `content` may be cut off.

### Response metadata

| Header | Meaning |
|---|---|
| `X-Gateway-Model`, `X-Gateway-Tier` | model that actually served the request |
| `X-Gateway-Complexity`, `X-Gateway-Threshold` | classifier score and the Redis threshold used |
| `X-Gateway-Fallback`, `X-Gateway-Fallback-Reason` | whether/why another provider was used |
| `X-Gateway-Savings-USD`, `X-Gateway-Cost-USD` | non-streaming only, from real usage; omitted if usage is unknown |
| `X-Gateway-Overhead-Ms`, `-Classifier-Ms`, `-Routing-Ms` | measured gateway time |
| `X-Gateway-Request-ID` | correlation ID (accepts a caller `X-Request-ID` UUID) |

**Streaming:** final usage isn't known when headers are sent, so the gateway requests
`stream_options.include_usage` upstream, relays chunks in order, emits an SSE comment
`: gateway-usage {...}` (ignored by OpenAI SDKs) just before `data: [DONE]`, and persists usage and
savings to telemetry. Usage chunks are forwarded only if the client asked for them. Failover is
allowed until the first upstream event; after that a mid-stream failure ends the stream with an
error event and `[DONE]` — it never silently switches providers.

### Routing rules

- `model: "auto"`: score < threshold → **fast** chain, otherwise **frontier** chain. Balanced is a
  fallback tier only; Frontier is never a fallback for simple requests (that would multiply cost).
- Explicit model: served by that model only. Send `X-Gateway-Allow-Fallback: true` (or set
  `GATEWAY_EXPLICIT_FALLBACK=true`) to permit failover.
- Threshold lives in Redis (`gateway:routing:threshold`), seeded from `GATEWAY_DEFAULT_THRESHOLD`
  only if absent, read on every request: `PUT /admin/routing {"threshold": 0.4}` takes effect
  immediately on all instances. Day 2's Shadow-Eval adjusts it via `ThresholdStore.set`.

### Error handling

| Upstream | Retry same provider | Failover | Counts toward breaker |
|---|---|---|---|
| 400 / 422 | no | no (returned as 400) | no |
| 401 / 403 | no | no (one shared credential) → 502 | no |
| 404 / 410 (model gone) | no | yes | yes |
| 429 | no (failover is faster on a free tier) | yes | yes |
| 5xx, timeout, network | yes, bounded, jittered | yes | yes |
| malformed body / empty stream | no | yes | yes |

All providers failing returns an OpenAI-style error (`503 all_providers_failed`, or `429
all_providers_rate_limited`); no stack traces or credentials are ever returned or logged.

## Admin & chaos

Admin endpoints are disabled until `GATEWAY_ADMIN_TOKEN` is set; send it as `X-Admin-Token`.
Chaos additionally needs `GATEWAY_CHAOS_ENABLED=true`.

```bash
T="X-Admin-Token: $GATEWAY_ADMIN_TOKEN"
curl -X POST localhost:8000/admin/chaos -H "$T" -H 'content-type: application/json' \
  -d '{"model":"nvidia/nemotron-3.5-lightning-30b-a3b","failure_type":"429","enabled":true,"duration_seconds":60}'
curl localhost:8000/admin/chaos -H "$T"
curl -X DELETE localhost:8000/admin/chaos/nvidia/nemotron-3.5-lightning-30b-a3b -H "$T"
```

Failure types: `429`, `503`, `timeout`. Rules are per model, stored in Redis with a TTL (auto-expire),
and injected inside the provider call, so the request goes through the same retry → breaker →
failover path as a real outage.

| Endpoint | Purpose |
|---|---|
| `GET /health` | liveness |
| `GET /health/ready` | Redis + Postgres checks, telemetry queue counters (503 if not ready) |
| `GET /health/providers` | per-model breaker state, error rate, p95 (+ `sample_count`, `p95_reliable`), chaos, threshold |
| `GET /admin/providers` | the above + retries/timeouts/capabilities |
| `GET /admin/circuit-breakers`, `POST /admin/circuit-breakers/{model}/reset` | breaker detail / reset |
| `GET /admin/routing`, `PUT /admin/routing`, `POST /admin/routing/preview` | threshold, weights, dry-run routing |
| `POST/GET /admin/chaos`, `DELETE /admin/chaos/{model}` | failure injection |

Demo traffic (paced well below NIM's ~40 RPM free tier):

```bash
python scripts/demo_traffic.py --requests 14 --rpm 20 --chaos --admin-token "$GATEWAY_ADMIN_TOKEN"
```

## Circuit breaker

Per model, all transitions in Lua scripts (no GET-then-SET races across workers/instances):

- `CLOSED → OPEN`: ≥ `GATEWAY_CIRCUIT_FAILURE_THRESHOLD` failures within the rolling
  `GATEWAY_ERROR_WINDOW_SECONDS` window
- `OPEN → HALF_OPEN`: first request after `GATEWAY_CIRCUIT_RECOVERY_SECONDS`
- `HALF_OPEN`: at most `GATEWAY_CIRCUIT_HALF_OPEN_MAX_PROBES` concurrent single-shot probes;
  success(es) → `CLOSED`, any failure → `OPEN`

Keys: `gateway:circuit:{model}:state|failures|requests|latency|half_open_probes`, all with TTLs.
p95 comes from the last `GATEWAY_LATENCY_SAMPLE_SIZE` latencies and is reported as `null` until
`GATEWAY_P95_MIN_SAMPLES` exist (the sample count is always exposed).

## Telemetry

Table `inference_requests` (one row per request, success or failure): request id, timestamp,
requested/selected model and tier, complexity, routing reason, fallback flag/reason, tokens,
latency, TTFT, simulated costs, frontier baseline, savings, status, streaming, error type,
gateway overhead, attempts. Indexed on timestamp, selected_model, selected_tier, success and
(tier, timestamp). Writes go through a bounded in-memory queue and a background batch writer;
queue overflow, DB errors and shutdown leftovers are logged and counted (`/health/ready`), never
silent. Prompts are not stored; `TELEMETRY_STORE_PROMPT_SNIPPET=true` stores a 120-char sanitized
snippet for development.

## Testing & benchmarks

```bash
make test        # 133 tests; REQUIRE_SERVICES=1 makes Redis/Postgres tests fail (not skip) if down
make lint        # ruff check + format check
make benchmark   # timed: classifier, router, Redis breaker ops, in-process gateway overhead
```

Tests never call NVIDIA: they use a dummy key, a fake base URL mocked with respx, scriptable fake
providers, Redis DB 15 and the `gateway_test` database. Coverage: classifier behaviour, routing
policy, breaker transitions and concurrency (real Redis), failover (429/503/timeout/400, no
duplicates, bounded attempts, mid-stream failure, client disconnect), the full HTTP API (headers,
validation, auth, chaos, dynamic threshold, health, secret-free JSON logs) and Postgres persistence.

## Configuration

All settings are environment variables; see [`gateway/.env.example`](gateway/.env.example).
Precedence: process env > `gateway/.env` > repo-root `.env`.

## Known limitations (Day 1)

- Schema is created with `create_all` at startup (no Alembic migrations yet).
- The classifier is a transparent heuristic; it is behind a protocol so a learned model can replace it.
- Telemetry is at-most-once: a crash loses whatever is still in the in-memory queue.
- Breaker windows use each instance's wall clock (passed into Lua); instances should be NTP-synced.
- `n > 1` is forwarded as-is; whether a NIM model honours it is model-dependent.
- Streaming latency recorded in the breaker is whole-stream duration.

## Day 2 — Shadow-Eval, adaptive routing, control room

```text
 request ─▶ InferenceService ─▶ response to client (no added latency)
               │ after completion: sampled? (sha256(request_id) < rate, fast tier, success)
               ▼
   ShadowEvalDispatcher (bounded in-process queue, never awaited by the request path)
               │ XADD (Lua: dedup + bounded)
               ▼
   Redis Stream gateway:shadow_eval:jobs ── group "shadow-eval" ── retry ZSET ── dead-letter stream
               │ XREADGROUP / XAUTOCLAIM (crash recovery)
               ▼
   ShadowEvalWorker ×N ─▶ Judge (frontier model, temperature 0, JSON-only rubric)
               │ persist row, then XACK
               ▼
   PostgreSQL shadow_evaluations ─▶ ThresholdController ─▶ Redis threshold (Lua CAS)
                                                     └──▶ routing_threshold_history
   Everything above ─▶ EventPublisher ─▶ Redis Stream gateway:events ─▶ GET /admin/events/stream (SSE)
                                                                         └▶ dashboard (Next.js)
```

### Shadow evaluation (`gateway/app/shadow_eval/`)

- **Sampling** is deterministic per request ID (`sampler.py`), default 10 % of successful
  Fast-tier responses (`SHADOW_EVAL_SAMPLE_RATE`, `SHADOW_EVAL_TIERS`). Streaming responses are
  buffered only when sampled and enqueued only after the stream completes cleanly; a client
  disconnect or mid-stream error enqueues nothing.
- **Queue** (`queue.py`): Redis Streams consumer group, at-least-once delivery. Enqueue is
  deduplicated by request ID and bounded (`SHADOW_EVAL_QUEUE_MAX_SIZE`; overflow is counted, not
  silently dropped). Failures retry with full-jitter backoff via a ZSET; after
  `SHADOW_EVAL_MAX_ATTEMPTS` the job goes to a dead-letter stream and a `failed` row is stored.
  Jobs are acknowledged only after the database commit.
- **Judge** (`rubric.py`, `judge.py`): the prompt and candidate answer are fenced as untrusted data
  with a random nonce and the judge is told not to follow instructions inside them. Output must be
  a single JSON object (scores 1–5 for correctness, completeness, relevance, clarity, instruction
  following; overall; reason; `needs_stronger_model`) validated by a strict pydantic model; one
  bounded repair re-ask is made for malformed output. If the frontier breaker is OPEN the job is
  deferred. The judge reads breaker state but never records into it, so evaluation load cannot
  trip user traffic.
- **Privacy:** payloads are truncated (`SHADOW_EVAL_MAX_*_CHARS`), live only in the Redis job, and
  are persisted only with `SHADOW_EVAL_STORE_PAYLOADS=true`. Prompt/answer text never appears in
  logs or events. Rows older than `SHADOW_EVAL_RETENTION_DAYS` are purged.
- Runtime controls (enable, sample rate, pause) live in Redis and can be changed from the dashboard.

### Adaptive threshold (`shadow_eval/adaptation.py`)

Rolling average of the last `ROUTING_QUALITY_WINDOW` completed Fast-tier evaluations vs
`ROUTING_QUALITY_TARGET` (4.0):

| Condition | Action |
|---|---|
| fewer than `ROUTING_MIN_EVALUATIONS` new evaluations, or within cooldown | hold |
| average < target | lower by one step (two steps if the gap ≥ `ROUTING_LARGE_GAP`) → more traffic to Frontier |
| average ≥ target + `ROUTING_INCREASE_MARGIN` | raise by one step → more traffic to Fast |
| otherwise | hold (hysteresis band) |

The result is clamped to [`ROUTING_THRESHOLD_MIN`, `ROUTING_THRESHOLD_MAX`]. A Redis lock plus a
Lua compare-and-set make concurrent workers produce at most one adjustment per window. Manual mode
(`PATCH /admin/routing/threshold`) always wins until `POST /admin/routing/adaptive-mode` re-enables
the controller. Every change is written to `routing_threshold_history`. Breaker health still
filters candidates, so the threshold never routes to an unhealthy model. The policy sits behind an
`AdaptationPolicy` protocol so it can be replaced.

### Live events

`GET /admin/events/stream` (admin token) is Server-Sent Events backed by the capped Redis Stream
`gateway:events`: `inference_started`, `routing_decision`, `inference_completed`,
`fallback_triggered`, `circuit_breaker_opened/closed`, `provider_health_changed`, `chaos_injected`,
`shadow_eval_queued/completed`, `threshold_adjusted`. Events carry whitelisted scalar fields only.
Reconnects resume from `Last-Event-ID` (or `?last_event_id=`); heartbeats every 15 s; at most
`EVENTS_MAX_CONNECTIONS` streams. Publishing is non-blocking and never slows a request.

### Admin API additions

| Endpoint | Purpose |
|---|---|
| `GET /admin/analytics/{overview,costs,latency,requests}` | aggregates from Postgres (`?hours=`), paginated request history |
| `GET /admin/providers/metrics` | live breaker window + historical per-model metrics |
| `GET /admin/evaluations`, `/summary`, `/queue`, `/{request_id}` | evaluation history, KPIs, queue/worker stats |
| `GET`/`PATCH /admin/shadow-eval/config` | runtime sampling controls |
| `GET /admin/routing`, `GET /admin/routing/history` | threshold state, explanation, change log |
| `PATCH /admin/routing/threshold`, `POST /admin/routing/adaptive-mode` | manual override / re-enable controller |
| `GET /admin/events/stream` | SSE |

Mutating admin routes are rate limited per minute (`GATEWAY_ADMIN_RATE_LIMIT_PER_MIN`).
Analytics endpoints return `503 analytics_unavailable` when Postgres is not configured.

### Dashboard (`dashboard/`)

Next.js (App Router) + TypeScript + Tailwind + Recharts + TanStack Query. Pages: Overview (cost,
tier distribution, latency, live requests), Requests, Providers, Evaluations, Routing,
Settings & chaos. One shared `EventSource` invalidates affected queries instead of polling.

The browser never sees the admin token: all calls go to the dashboard's own
`/api/gateway/*` route, which forwards only `admin/*` and `health/*` paths to `GATEWAY_URL` and adds
`X-Admin-Token` server-side. State-changing calls must be same-origin; set
`DASHBOARD_BASIC_AUTH=user:password` to protect the whole dashboard.

```bash
cd dashboard
cp .env.example .env.local      # set GATEWAY_URL and GATEWAY_ADMIN_TOKEN
npm install
npm run dev                     # http://localhost:3000
npm run lint && npm run typecheck && npm test && npm run build
```

### Demo traffic

```bash
python scripts/demo_traffic.py --requests 100 --concurrency 2 --rpm 30 --mix 6:3:1
python scripts/demo_traffic.py --duration 300 --chaos --admin-token "$GATEWAY_ADMIN_TOKEN"
```

A token bucket caps the rate (≤ 40 RPM) and a semaphore caps concurrency. The summary reports
success rate, client-measured p50/p95/p99, tier distribution, fallbacks and the gateway's simulated
cost (responses without provider usage are excluded, not estimated).

### Known limitations (Day 2)

- **Judge scores are an AI estimate, not ground truth.** The frontier model grading a smaller model
  has its own biases (verbosity, self-preference) and is not human-verified.
- **The controller is a heuristic** step controller with hysteresis; it is not a learned or
  statistically tested policy, and a small window can react to noise.
- Shadow-Eval costs frontier tokens: at 10 % sampling, roughly one judge call per ten Fast requests.
- Delivery is at-least-once: a crash after the database commit but before `XACK` re-delivers the
  job, which can store a second evaluation row for the same request (`request_id` is indexed, not
  unique). Enqueue itself is deduplicated by request ID.
- Events are best-effort: if the in-process publish queue is full, events are dropped and counted.
- No Alembic migrations yet; new tables are created by `create_all`.
- The dashboard is not included in `docker-compose`; run it with `npm`.
