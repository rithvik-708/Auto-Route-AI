# Auto-Route AI: an adaptive, cost-aware LLM inference gateway

An OpenAI-compatible gateway in front of NVIDIA NIM. It sends each request to the cheapest model
that can handle it, has a frontier model grade a sample of the cheap answers in the background, and
uses those grades to move the routing threshold. Redis circuit breakers and automatic failover keep
answers flowing when a model rate-limits or fails, and a live control-room dashboard shows cost,
quality, latency and reliability as they happen.

> **Prices are simulated** (USD per 1M tokens) for benchmarking cost-aware routing. They are not
> NVIDIA billing rates. **Quality scores are judge-estimated** by an LLM, not human-verified.

**Contents:** [1 Problem](#1-project-introduction) · [2 Features](#2-key-features) ·
[3 Architecture](#3-architecture) · [4 Stack](#4-technology-stack) · [5 Quick start](#5-quick-start) ·
[6 Configuration](#6-environment-variables) · [7 API](#7-api-usage) ·
[8 Adaptive routing](#8-adaptive-routing) · [9 Shadow-Eval](#9-shadow-eval) · [10 Cost model](#10-cost-model) ·
[11 Dashboard](#11-dashboard) · [12 Benchmarks](#12-benchmark-results) · [13 Deployment](#13-deployment) ·
[14 Limitations](#14-limitations) · [15 Future work](#15-future-work)

More docs: [Architecture](docs/ARCHITECTURE.md) · [API reference](docs/API_REFERENCE.md) ·
[Deployment](docs/DEPLOYMENT.md) · [Security](docs/SECURITY.md) ·
[Benchmark report](docs/BENCHMARK_REPORT.md) · [Day 3 audit](docs/DAY3_AUDIT.md)

## 1. Project introduction

Most LLM applications pick one model and send it everything. When that model is a frontier model,
a one-line factual lookup costs the same per token as a system-design question. Swapping in a
small model for everything saves money, but the hard questions get worse answers, and nobody
measures by how much.

This gateway makes that choice per request and keeps checking it:

1. A local classifier scores each request's complexity (0–1) in about a millisecond.
2. Below the threshold the request goes to a **fast** model, otherwise to a **frontier** model.
   Unhealthy models are skipped and failures fall through to other tiers.
3. A sample of fast-model answers is graded asynchronously by the frontier model
   (**Shadow-Eval**), so users never wait for it.
4. An **adaptive controller** lowers the threshold when judged quality drops (more traffic to
   frontier) and raises it when quality is comfortably above target (more traffic to fast).

The goal is **minimum net inference cost** (inference + evaluation) **at acceptable, measured
quality and reliability**.

## 2. Key features

- **Complexity-based routing:** a transparent 6-feature heuristic behind a swappable protocol.
- **Multi-model NVIDIA NIM integration:** fast, balanced, frontier and backup tiers, configured in
  `providers.yaml`.
- **OpenAI-compatible API:** `/v1/chat/completions` (streaming and non-streaming) and `/v1/models`.
  Any OpenAI SDK works by changing `base_url`.
- **Redis-backed circuit breakers:** a per-model CLOSED/OPEN/HALF_OPEN state machine in atomic Lua.
- **Automatic failover:** bounded, jittered retries and tier fallback chains. Never switches models
  mid-stream.
- **Asynchronous Shadow-Eval:** Redis Streams queue, frontier judge with a strict JSON rubric,
  retries and a dead-letter queue.
- **Quality-driven adaptive routing:** step controller with hysteresis, cooldown and a
  lock + compare-and-set update.
- **Real-time dashboard:** Next.js control room fed by Server-Sent Events.
- **Chaos engineering:** inject 429, 503 or timeouts per model through the real failure path.
- **Cost and quality analytics:** net cost including judge cost, savings versus an all-frontier
  baseline, judge-score trends.

## 3. Architecture

```mermaid
flowchart LR
    C["Client<br/>(OpenAI SDK)"] --> G["Gateway<br/>FastAPI"]
    G --> CR["Complexity router<br/>score vs threshold"]
    CR -->|"simple"| F["Fast model"]
    CR -->|"complex"| FR["Frontier model"]
    F --> RESP["Response to client"]
    FR --> RESP
    CR -. "breaker OPEN / failure" .-> BK["Balanced → Backup<br/>fallback chain"]
    BK --> RESP

    RESP -->|"sampled Fast answers<br/>(after the response)"| S["Shadow sampling"]
    S --> Q[("Redis Stream<br/>eval queue")]
    Q --> J["Frontier judge<br/>(worker)"]
    J --> PG[("PostgreSQL<br/>evaluations")]
    PG --> AC["Adaptive controller"]
    AC --> TH[("Redis threshold")]
    TH --> CR

    G -. events .-> EV[("Redis events stream")]
    J -. events .-> EV
    EV --> SSE["SSE endpoint"] --> D["Next.js dashboard"]
```

Six detailed diagrams (system, request lifecycle, Shadow-Eval lifecycle, feedback loop, breaker
state machine, deployment) are in **[docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)**.

| Concern | Where |
|---|---|
| OpenAI API | `gateway/app/api/chat.py`, `schemas/openai.py` |
| Complexity classifier | `core/complexity.py` |
| Router / failover | `core/router.py`, `core/fallback.py`, `resilience/retry.py` |
| Providers | `providers/` (`providers.yaml`, `nvidia.py`, `registry.py`) |
| Circuit breaker / chaos | `resilience/circuit_breaker.py`, `resilience/chaos.py` |
| Telemetry / analytics | `services/telemetry.py`, `services/analytics.py`, `db/models.py` |
| Shadow-Eval + controller | `shadow_eval/` (`sampler`, `dispatcher`, `queue`, `judge`, `rubric`, `worker`, `adaptation`) |
| Events / SSE | `services/event_publisher.py`, `api/events.py` |
| Worker process | `app/worker.py` |
| Migrations | `gateway/migrations/` (Alembic) |
| Dashboard | `dashboard/` |

## 4. Technology stack

| Technology | Why |
|---|---|
| **FastAPI + uvicorn** (Python 3.12+) | Async I/O for many concurrent upstream calls and streams. Pydantic validation. OpenAI-shaped schemas come easily |
| **httpx** | One pooled async client for all NIM calls. Streaming support |
| **NVIDIA NIM** | One OpenAI-compatible endpoint for small and very large open models, so tiers differ only by model ID |
| **Redis** | Shared state every instance needs atomically: breakers (Lua), threshold (CAS), chaos rules (TTL), the eval queue (Streams + consumer groups), the events stream, rate limits |
| **PostgreSQL + SQLAlchemy (async) + Alembic** | Durable telemetry, evaluations and threshold history for analytics. Versioned, additive migrations |
| **Next.js (App Router) + TanStack Query + Recharts + Tailwind** | A server-side proxy keeps the admin token off the browser. Query invalidation is driven by one SSE connection instead of polling |
| **Docker / Render / Vercel** | One image for the API and the worker. Managed Redis and Postgres. Native Next.js hosting |

## 5. Quick start

Prerequisites: Python 3.12+, Docker, Node 20+, and an NVIDIA NIM API key from build.nvidia.com.

```bash
cp gateway/.env.example .env           # set NVIDIA_NIM_API_KEY (never commit it)
make install                           # venv + pinned deps         (Windows: .\tasks.ps1 install)
make docker-up                         # Redis :6379, Postgres :5433
make nim-test                          # check every model: auth, request, streaming, usage
make dev                               # gateway on http://127.0.0.1:8000 (development auto-creates tables;
                                       #  production uses `alembic upgrade head`, see docs/DEPLOYMENT.md)
```

Dashboard:

```bash
cd dashboard
cp .env.example .env.local             # GATEWAY_URL, GATEWAY_ADMIN_TOKEN
npm install && npm run dev             # http://localhost:3000
```

On Windows PowerShell, use `.\tasks.ps1 <target>` for every `make <target>`.

Tests and checks:

```bash
make test        # 282 backend tests (real Redis + Postgres; REQUIRE_SERVICES=1 fails instead of skipping)
make lint        # ruff check + format check (gateway, scripts, benchmarks)
cd dashboard && npm run lint && npm run typecheck && npm test && npm run build
python scripts/smoke_test.py --base-url http://127.0.0.1:8000 --admin-token $GATEWAY_ADMIN_TOKEN   # 20 end-to-end checks
```

Tests never call NVIDIA. They use respx mocks, scriptable fake providers, Redis DB 15 and the
`gateway_test` database.

## 6. Environment variables

Everything is configured through the environment. **[`gateway/.env.example`](gateway/.env.example)**
lists every variable, grouped (application, NVIDIA, Redis, PostgreSQL, request limits, routing,
circuit breaker, retry, chaos, security, telemetry, Shadow-Eval, adaptive controller, events,
dashboard). Precedence: process env > `gateway/.env` > repo-root `.env`.

The essentials:

| Variable | Purpose |
|---|---|
| `APP_ENV` | `production` enables strict startup checks: refuses to start without the secrets below, with localhost data stores, or with CORS `*` |
| `NVIDIA_NIM_API_KEY`, `NVIDIA_NIM_BASE_URL` | Upstream credential and endpoint |
| `REDIS_URL`, `DATABASE_URL` | Data stores (`postgres://…?sslmode=require` accepted) |
| `GATEWAY_API_KEYS` | Comma-separated client keys for `/v1` (`Authorization: Bearer`) |
| `GATEWAY_ADMIN_TOKEN` | Enables `/admin/*` (`X-Admin-Token`), at least 24 characters in production |
| `GATEWAY_CHAOS_ENABLED` | Allows chaos injection (still needs the admin token) |
| `ROUTING_THRESHOLD_INITIAL`, `ROUTING_QUALITY_TARGET`, `ROUTING_THRESHOLD_MIN/MAX` | Routing and adaptive controller |
| `SHADOW_EVAL_ENABLED`, `SHADOW_EVAL_SAMPLE_RATE`, `SHADOW_EVAL_MAX_CONCURRENCY` | Shadow-Eval |
| `REQUEST_TIMEOUT_SECONDS`, `MAX_REQUEST_BODY_BYTES`, `GATEWAY_RATE_LIMIT_PER_MIN` | Production limits |

The dashboard's server-only settings are `GATEWAY_URL`, `GATEWAY_ADMIN_TOKEN` and
`DASHBOARD_BASIC_AUTH` ([`dashboard/.env.example`](dashboard/.env.example)).

## 7. API usage

```bash
curl -s -D - http://127.0.0.1:8000/v1/chat/completions \
  -H "Authorization: Bearer $GATEWAY_API_KEY" -H 'content-type: application/json' \
  -d '{"model":"auto","messages":[{"role":"user","content":"Explain what an API is."}],"max_tokens":400}'
```

```python
from openai import OpenAI

client = OpenAI(api_key="<gateway client key>", base_url="http://127.0.0.1:8000/v1")
raw = client.chat.completions.with_raw_response.create(
    model="auto", messages=[{"role": "user", "content": "Explain what an API is."}], max_tokens=400
)
print(raw.headers["x-gateway-tier"], raw.headers.get("x-gateway-cost-usd"))
print(raw.parse().choices[0].message.content)
```

`model` is `"auto"` (routed) or any ID from `/v1/models` (served by that model only, unless
`X-Gateway-Allow-Fallback: true`). The NIM models are reasoning models, so give `max_tokens`
headroom (≥ 300) or the visible content may be cut off.

| Response header | Meaning |
|---|---|
| `X-Gateway-Model`, `X-Gateway-Tier` | The model that actually served the request |
| `X-Gateway-Complexity`, `X-Gateway-Threshold` | Classifier score and the threshold used |
| `X-Gateway-Fallback`, `X-Gateway-Fallback-Reason` | Whether, and why, another model was used |
| `X-Gateway-Cost-USD`, `X-Gateway-Savings-USD` | Non-streaming only: simulated cost and savings versus frontier for the same usage |
| `X-Gateway-Overhead-Ms`, `-Classifier-Ms`, `-Routing-Ms` | Measured gateway time |
| `X-Gateway-Request-ID` | Correlation ID |

**Streaming:** the gateway asks NIM for usage, relays chunks in order and sends `: gateway-usage {...}`
(an SSE comment that OpenAI SDKs ignore) before `data: [DONE]`. Failover is allowed until the first
upstream event. After that, a failure ends the stream with an error event: it never switches models
mid-answer.

| Upstream error | Retry same model | Failover | Counts toward breaker |
|---|---|---|---|
| 400 / 422 | no | no (returned as 400) | no |
| 401 / 403 | no | no → 502 (shared credential) | no |
| 404 / 410 (model retired) | no | yes | yes |
| 429 | no (failing over is faster on a free tier) | yes | yes |
| 5xx, timeout, network | yes, bounded and jittered | yes | yes |
| malformed body / empty stream | no | yes | yes |

Admin, analytics, Shadow-Eval and SSE endpoints are in **[docs/API_REFERENCE.md](docs/API_REFERENCE.md)**.
Quick chaos example (needs `GATEWAY_CHAOS_ENABLED=true`):

```bash
T="X-Admin-Token: $GATEWAY_ADMIN_TOKEN"
curl -X POST localhost:8000/admin/chaos -H "$T" -H 'content-type: application/json' \
  -d '{"model":"nvidia/nemotron-3.5-lightning-30b-a3b","failure_type":"429","enabled":true,"duration_seconds":60}'
curl -X DELETE localhost:8000/admin/chaos/nvidia/nemotron-3.5-lightning-30b-a3b -H "$T"
```

Traffic and tooling: `python scripts/demo_traffic.py --requests 100 --rpm 30 --chaos --admin-token "$GATEWAY_ADMIN_TOKEN"`
(token-bucket paced, ≤ 40 RPM), `make benchmark` (gateway-overhead micro-benchmarks), `make nim-test`
(per-model availability).

## 8. Adaptive routing

**Scoring** (`core/complexity.py`). Six features, each normalised to [0, 1]: prompt length
(log-scaled), code signals, reasoning signals, structural complexity, mathematical complexity, and
context depth.

```text
score = α · weighted_mean(all features) + (1 − α) · noisy_or(code, reasoning, structure, math)
noisy_or(x) = 1 − Π(1 − xᵢ)            α = 0.4
```

Length and context only enter through the mean. A long but simple "summarise this" stays cheap,
while a short but hard "prove √2 is irrational" is lifted by its strongest intent signal. Intent
keywords are read from the instruction region of the latest user turn (the first 1200 and last 400
characters), so a pasted document does not count as the user's intent.

**Routing** (`core/router.py`). For `model=auto`: `score < threshold` → fast chain
(fast → balanced → backup), otherwise frontier chain (frontier → balanced → backup). Models whose
breaker is OPEN are skipped. Frontier is never a fallback for simple requests, because that would
multiply cost. The threshold is read from Redis on every request, so a change applies to every
instance immediately.

**Threshold controller** (`shadow_eval/adaptation.py`). It watches the rolling mean of the last
`ROUTING_QUALITY_WINDOW` completed Fast-tier judge scores against `ROUTING_QUALITY_TARGET` (4.0):

| Condition | Action |
|---|---|
| fewer than `ROUTING_MIN_EVALUATIONS` new evaluations, or inside the cooldown | hold |
| mean < target | lower by one step (two if the gap ≥ `ROUTING_LARGE_GAP`) → more traffic to Frontier |
| mean ≥ target + `ROUTING_INCREASE_MARGIN` | raise by one step → more traffic to Fast |
| otherwise | hold (hysteresis band) |

Results are clamped to [`ROUTING_THRESHOLD_MIN`, `ROUTING_THRESHOLD_MAX`]. A Redis lock plus a Lua
compare-and-set give at most one adjustment per decision across workers. Every change is written
to `routing_threshold_history`. Manual mode (`PATCH /admin/routing/threshold`) pins the threshold
until `POST /admin/routing/adaptive-mode` resumes the controller.

## 9. Shadow-Eval

- **Sampling** (`sampler.py`): deterministic by request ID (`sha256(request_id) < rate`), default 10 %
  of successful Fast-tier answers with non-empty content. Streamed answers are buffered only when
  sampled and enqueued only after a clean finish.
- **Queue** (`queue.py`): Redis Streams consumer group, at-least-once delivery, enqueue deduplicated
  by request ID and bounded. Retries use full-jitter backoff. After `SHADOW_EVAL_MAX_ATTEMPTS` a job
  goes to a dead-letter stream and a `failed` row. Jobs are acknowledged only after the database
  commit. Crashed consumers' jobs are reclaimed with `XAUTOCLAIM`.
- **Judge** (`rubric.py`, `judge.py`): the frontier model at temperature 0. The prompt and answer are
  fenced as untrusted data with a random nonce. The judge returns JSON only: **correctness,
  completeness, relevance, clarity, instruction following** (1–5 each), an overall score, a reason
  and `needs_stronger_model`. A strict pydantic model validates it, with one repair re-ask. The
  judge defers while the frontier breaker is OPEN and never records into it.
- **Worker** (`worker.py`, `app/worker.py`): runs in-process for development, or as a separate
  process in production with Redis heartbeats.
- **Privacy:** text lives only in the Redis job (truncated). It is stored only with
  `SHADOW_EVAL_STORE_PAYLOADS=true`. Logs and events never contain prompt or answer text.

## 10. Cost model

| Tier | Model ID | Simulated $ / 1M in · out |
|---|---|---|
| fast | `nvidia/nemotron-3.5-lightning-30b-a3b` | 0.15 · 0.45 |
| balanced | `minimaxai/minimax-m3.1-flash` ¹ | 0.30 · 0.90 |
| frontier | `nvidia/nemotron-3-ultra-550b-a55b` | 3.00 · 12.00 |
| backup | `mistralai/mistral-large-4-1t-a52b` ¹ | `GATEWAY_BACKUP_*_PRICE` (default 0.60 · 0.60) |

¹ The brief's `deepseek-ai/deepseek-v4.1-flash` and `meta/llama-3.3-70b-instruct` return HTTP 410
(retired) on NIM, so these substitutes are configured. Override any tier with
`GATEWAY_MODEL_<TIER>`.

```text
request cost          = prompt_tokens × input_price + completion_tokens × output_price   (provider-reported usage only)
frontier baseline     = the same tokens at frontier prices
Net Cost              = Σ inference cost + Σ Shadow-Eval judge cost
Net Savings           = All-Frontier baseline cost − Net Cost
Savings %             = Net Savings / All-Frontier baseline cost × 100
```

If a provider does not report usage, every cost field is `null`: usage is never estimated. The
dashboard and `/admin/analytics/costs` report coverage, so partial data is visible. The benchmark
compares against a **measured** all-frontier run. The per-request headers use the same-usage
baseline. See [§12](#12-benchmark-results) for why the two differ.

## 11. Dashboard

Next.js control room (`dashboard/`). Pages: **Overview** (cost, net savings, tier distribution,
latency, live request stream), **Requests** (filterable history), **Providers** (breaker state,
error rate, p95, chaos), **Evaluations** (judge scores, dimensions, reasons, queue health),
**Routing** (threshold history, controller explanation, manual override) and **Settings & chaos**
(sampling controls, failure injection).

One shared `EventSource` drives TanStack Query invalidation, so there is no polling. When the
backend is unreachable, panels show explicit unavailable states, never placeholder numbers. The
browser never sees the admin token: the dashboard's own `/api/gateway/*` route forwards only
`admin/*` and `health/*` to `GATEWAY_URL` and adds `X-Admin-Token` server-side. The whole dashboard
sits behind HTTP Basic auth in production.

Screenshots: *pending. They will be captured from the public deployment (see
[demo/SHOT_LIST.md](demo/SHOT_LIST.md)).*

## 12. Benchmark results

Run `20261205T083500Z`: 50 prompts × 1, local gateway, real NVIDIA NIM endpoints, `max_tokens` 1024.
The full tables and charts are in **[docs/BENCHMARK_REPORT.md](docs/BENCHMARK_REPORT.md)**, generated from
the raw files in `benchmarks/results/20261205T083500Z/`. Costs use **simulated** prices.

| Configuration | Model mix (fast / frontier) | Inference cost | Shadow-Eval cost | **Net cost** | Net savings vs A | p50 / p95 latency |
|---|---|---|---|---|---|---|
| A · All-Frontier | 0 / 50 | $0.3562 | – | **$0.3562** | – | 10.3 s / 23.3 s |
| B · Static routing | 41 / 9 | $0.1218 | $0 | **$0.1218** | **65.8 %** | 6.3 s / 26.0 s |
| C · Adaptive (50 % sampling) | 42 / 8 | $0.1038 | $0.1188 | **$0.2225** | **37.5 %** | 6.5 s / 27.2 s |

All 150 requests returned HTTP 200, with no fallbacks. **But not every 200 is a usable answer:**
the reasoning models spend completion tokens on hidden reasoning, so some answers hit the 1024-token cap
or came back with **empty visible content**: A 4/50 empty (17 truncated), B 13/50 empty (26 truncated),
C 14/50 empty (25 truncated). Most of the routed empties are hard prompts the fast model answered.

What this shows:

- **Routing cut measured cost by about two thirds, but part of that is unusable answers.** B paid
  34 % of the measured all-frontier cost, while returning 13 empty answers versus A's 4. So 65.8 % is an
  upper bound on *useful* savings at this token budget. A rerun with a larger `--max-tokens` and the
  quality pass are needed to price quality properly. Median latency also fell, from 10.3 s to 6.3 s, because most prompts
  went to the faster model. p95 did not improve: the slowest requests are frontier requests in every
  configuration.
- **Evaluation has a real price.** At the 50 % benchmark sample rate, 16 judge calls on the frontier
  model cost $0.119, more than C's whole inference bill, so C's net savings fell to 37.5 %. Shadow-Eval
  pays off only when its cost is small next to the traffic it watches. The production default
  samples 10 %. Judge cost at that rate was not measured here, but this run shows why net cost
  (not inference cost) is the number to watch.
- **The loop reacted in both directions.** The first window of judged Fast answers averaged 5.0, so
  the controller raised the threshold 0.55 → 0.60. The next window averaged 3.71, below the 4.0
  target, so it lowered it back to 0.55. Judge-estimated quality of sampled Fast answers: mean 4.25/5
  (n = 16), with 4 flagged `needs_stronger_model`.
- **Not completed in this run:** the reliability scenarios and the common-subset quality comparison
  of A vs B vs C. The local machine ran low on memory and the background run was stopped. Failover
  under injected chaos was verified separately by the smoke test (503 on Fast → served by balanced,
  [report](scripts/reports/smoke-20261205T082451Z.md)). To finish the run:
  `python benchmarks/run_benchmarks.py --config reliability --run-dir benchmarks/results/20261205T083500Z`
  (then `--config quality`, then `make_report.py`).

## 13. Deployment

Render (gateway web service, a separate Shadow-Eval worker, PostgreSQL, Key Value) plus Vercel
(dashboard). The blueprint is [`deployment/render.yaml`](deployment/render.yaml), with steps in
[`deployment/README.md`](deployment/README.md) and decisions, migrations and verification in
[docs/DEPLOYMENT.md](docs/DEPLOYMENT.md).

| | URL |
|---|---|
| Gateway | *pending: not deployed yet (needs the owner's Render account)* |
| Dashboard | *pending: not deployed yet (needs the owner's Vercel account)* |

The production image, migrations, a separate worker container and the full 20-check smoke test
were verified locally against real NVIDIA NIM endpoints
([report](scripts/reports/smoke-20261205T082451Z.md)).

## 14. Limitations

- **Judge evaluation:** scores come from one LLM judge (the frontier model). It has its own biases
  (verbosity, self-preference) and is not calibrated against human ratings. Treat it as an estimate.
- **Heuristic classifier:** keyword and structure features misjudge some prompts. For example, a
  short debugging question can score as complex while a long word problem scores as simple. The
  feedback loop corrects the threshold, not individual misroutes.
- **Controller:** a heuristic step controller with hysteresis, not a learned or statistically
  tested policy. Small windows react to noise, and production defaults need about 20 evaluations
  per decision.
- **NIM rate limits:** trial endpoints allow about 40 requests/min per model. Under load,
  fallbacks increase, and Shadow-Eval judge calls share the same quota.
- **Simulated pricing:** every savings figure depends on the simulated relative prices.
- **Streaming failover:** only before the first upstream event. A mid-stream failure ends the stream.
- **Free-tier deployment:** sleeping web services drop SSE and stall the worker, and free Redis has
  no persistence. The blueprint therefore uses paid instances.
- **Dataset:** the benchmark uses 50 hand-written prompts, one repetition, on shared hosted
  endpoints. Directionally useful, not statistically conclusive.
- **Delivery semantics:** telemetry is at-most-once (in-memory queue). Evaluations are
  at-least-once, so a crash between commit and ack can store a duplicate row.

## 15. Future work

- **Learned complexity classifier** trained on judge outcomes (which prompts did the fast model fail?).
- **Multi-objective routing:** optimise cost, quality and latency jointly with per-tenant targets,
  instead of using one threshold.
- **Confidence-aware evaluation:** sample more where the judge is uncertain or the classifier sits
  near the threshold, and use multiple judges.
- **Context-sensitive model selection:** route by task type (code, math, extraction) as well as difficulty.
- **Continuous calibration** of judge scores against periodic human review.
- **GPU-aware scheduling and queue-aware routing:** use provider queue depth and latency to route
  around congestion.
- **Token-level cost prediction:** estimate output length before routing, so expensive generations
  are priced in.
