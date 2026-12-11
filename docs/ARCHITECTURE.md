# Architecture

This document describes what the code does. Each diagram names the module that implements it.

- [1. System architecture](#1-system-architecture)
- [2. Inference request lifecycle](#2-inference-request-lifecycle)
- [3. Shadow-Eval lifecycle](#3-shadow-eval-lifecycle)
- [4. Adaptive routing feedback loop](#4-adaptive-routing-feedback-loop)
- [5. Circuit-breaker state machine](#5-circuit-breaker-state-machine)
- [6. Deployment architecture](#6-deployment-architecture)
- [Component reference](#component-reference)

## 1. System architecture

```mermaid
flowchart LR
    client["Client<br/>(any OpenAI SDK)"] -->|"POST /v1/chat/completions<br/>Bearer gateway key"| gw

    subgraph gw["FastAPI gateway (gateway/app)"]
        direction TB
        mw["Middleware<br/>request ID · body limit · access log"] --> svc["InferenceService"]
        svc --> clf["Complexity classifier<br/>core/complexity.py"]
        svc --> rt["Router<br/>core/router.py"]
        svc --> fb["FallbackExecutor<br/>core/fallback.py"]
        fb --> prov["ChaosAwareProvider → NimProvider<br/>providers/"]
        svc --> tel["Telemetry sink<br/>(bounded queue, batch insert)"]
        svc --> disp["Shadow-Eval dispatcher<br/>(bounded, off the request path)"]
        svc --> pub["Event publisher"]
    end

    prov -->|httpx pool| nim["NVIDIA NIM<br/>fast · balanced · frontier · backup"]

    rt <-->|threshold, mode| redis[("Redis")]
    fb <-->|"breaker state (Lua)"| redis
    prov <-->|chaos rules| redis
    disp -->|XADD job| redis
    pub -->|XADD event| redis
    tel --> pg[("PostgreSQL")]

    subgraph worker["Shadow-Eval worker (app/worker.py)"]
        w["ShadowEvalWorker"] --> judge["Judge<br/>(frontier model)"]
        w --> ctl["ThresholdController"]
    end
    redis -->|XREADGROUP| w
    judge --> nim
    w -->|evaluation row| pg
    ctl -->|CAS threshold + history| redis
    ctl --> pg

    redis -->|"gateway:events stream"| sse["GET /admin/events/stream (SSE)"]
    sse --> bff["Next.js dashboard<br/>server proxy adds X-Admin-Token"]
    pg -->|"/admin/analytics/*"| bff
    bff --> browser["Browser<br/>(HTTP Basic auth)"]
```

User traffic only ever waits on Redis (threshold, breaker, chaos) and NVIDIA NIM. Telemetry,
events and Shadow-Eval jobs go into bounded in-process queues and are written in the
background, so a slow database or a full queue never delays a response. Overflow is counted and
exposed in `/health/ready`, never silently dropped.

## 2. Inference request lifecycle

```mermaid
sequenceDiagram
    autonumber
    participant C as Client
    participant G as Gateway (InferenceService)
    participant R as Redis
    participant P as NIM model(s)
    participant Q as Background queues

    C->>G: POST /v1/chat/completions (model=auto)
    G->>G: authenticate key, validate body (≤ MAX_REQUEST_BODY_BYTES)
    G->>G: classify → complexity score ∈ [0,1] (local, ~ms)
    G->>R: GET threshold · effective breaker states
    G->>G: route: score < threshold → fast chain, else frontier chain
    Note over G: fast chain: fast → balanced → backup<br/>frontier chain: frontier → balanced → backup<br/>OPEN breakers are skipped
    loop each candidate, at most GATEWAY_MAX_FALLBACK_ATTEMPTS
        G->>R: breaker permit (Lua)
        G->>P: chat/completions (bounded retry on 5xx/timeout)
        alt success
            P-->>G: response + usage
            G->>R: record success (latency)
        else 429 / 5xx / timeout / 404-410 / malformed
            G->>R: record failure (may open breaker)
            Note over G: try the next candidate
        end
    end
    G-->>C: OpenAI response + X-Gateway-* headers (model, tier, cost, fallback, overhead)
    G-)Q: telemetry row · events · Shadow-Eval candidate (non-blocking)
```

- **Explicit model** (`model: <id>`): served by that model only. Failover is allowed only when the
  client sends `X-Gateway-Allow-Fallback: true` or `GATEWAY_EXPLICIT_FALLBACK=true` is set.
- **400/422** is the client's error: no retry, no failover. **401/403** from NIM means the shared
  credential is bad, so the gateway returns 502 without failing over.
- **Streaming**: failover is possible until the first upstream event. After that, a mid-stream
  error ends the stream with an error event and `[DONE]`, because switching models mid-answer would
  corrupt the output. Usage arrives as an SSE comment `: gateway-usage {...}` before `[DONE]`.
- Costs come from provider-reported usage × simulated prices (`core/pricing.py`). Without usage,
  every cost field is `null`: the gateway never estimates usage.

## 3. Shadow-Eval lifecycle

```mermaid
flowchart TB
    done["Request finished<br/>(success, response text)"] --> s{"Sampler<br/>shadow_eval/sampler.py"}
    s -->|"tier not eligible · failed · empty text ·<br/>sha256(request_id) ≥ sample rate"| skip["skip (counted)"]
    s -->|sampled| inbox["Dispatcher inbox<br/>bounded asyncio queue"]
    inbox -->|"XADD via Lua:<br/>dedupe by request_id, bounded"| stream[("Redis Stream<br/>gateway:shadow_eval:jobs")]
    stream -->|"XREADGROUP (group shadow-eval)<br/>XAUTOCLAIM after visibility timeout"| worker["ShadowEvalWorker × SHADOW_EVAL_MAX_CONCURRENCY"]
    worker --> avail{"frontier breaker OPEN?"}
    avail -->|yes| retry
    avail -->|no| judge["Judge: rubric.py prompt,<br/>temperature 0, JSON only"]
    judge --> valid{"valid JudgeVerdict?"}
    valid -->|"no (1 repair re-ask)"| retry[("retry ZSET<br/>full-jitter backoff")]
    retry -->|"due"| stream
    retry -->|"attempts ≥ SHADOW_EVAL_MAX_ATTEMPTS"| dead[("dead-letter stream<br/>+ failed row")]
    valid -->|yes| persist["INSERT shadow_evaluations<br/>(scores, latency, judge tokens + cost)"]
    persist --> ack["XACK + XDEL<br/>(only after commit)"]
    ack --> ctl["ThresholdController.maybe_adjust()"]
    persist -.->|event| ev["shadow_eval_completed"]
```

- The judge sees the prompt and the candidate answer inside nonce-fenced blocks and is told to treat
  them as untrusted data (prompt-injection resistant). Its output must validate against a strict
  pydantic model (`JudgeVerdict`).
- The judge **reads** the frontier breaker but never **records** into it, so evaluation load cannot
  open the breaker for user traffic.
- Delivery is at least once. A crash between the commit and `XACK` re-delivers the job.
- Raw text lives only in the Redis job. It is persisted only when `SHADOW_EVAL_STORE_PAYLOADS=true`.

## 4. Adaptive routing feedback loop

```mermaid
flowchart LR
    th[("Redis<br/>gateway:routing:threshold")] -->|read every request| route["Router"]
    route -->|"score < threshold"| fast["Fast tier"]
    route -->|"score ≥ threshold"| frontier["Frontier tier"]
    fast -->|sampled answers| eval["Shadow-Eval<br/>judge scores 1-5"]
    eval --> win["Rolling window:<br/>last ROUTING_QUALITY_WINDOW<br/>completed Fast-tier scores"]
    win --> dec{"≥ ROUTING_MIN_EVALUATIONS new evals<br/>and cooldown elapsed?"}
    dec -->|no| hold["hold"]
    dec -->|"avg < target"| down["lower threshold one step<br/>(two if gap ≥ ROUTING_LARGE_GAP)<br/>→ more traffic to Frontier"]
    dec -->|"avg ≥ target + margin"| up["raise threshold one step<br/>→ more traffic to Fast"]
    dec -->|"in hysteresis band"| hold
    down --> cas["Redis lock + Lua compare-and-set<br/>clamped to [MIN, MAX]"]
    up --> cas
    cas --> th
    cas --> hist[("PostgreSQL<br/>routing_threshold_history")]
```

Implemented in `shadow_eval/adaptation.py` (`StepHysteresisPolicy` behind an `AdaptationPolicy`
protocol). Manual mode (`PATCH /admin/routing/threshold`) pins the threshold, and the controller does
not touch it until `POST /admin/routing/adaptive-mode {"enabled": true}`. Re-enabling stores an
evaluation marker, so only evaluations made after that point count. Several workers can evaluate
concurrently: the lock plus CAS ensure an adjustment is applied once per decision.

## 5. Circuit-breaker state machine

```mermaid
stateDiagram-v2
    [*] --> CLOSED
    CLOSED --> OPEN: failures ≥ threshold within window
    OPEN --> HALF_OPEN: first request after recovery period
    HALF_OPEN --> CLOSED: probe succeeds
    HALF_OPEN --> OPEN: probe fails
    note right of OPEN
        requests skip this model
        and go to the next candidate
    end note
    note right of HALF_OPEN
        at most HALF_OPEN_MAX_PROBES
        concurrent probes
    end note
```

Thresholds: `GATEWAY_CIRCUIT_FAILURE_THRESHOLD` failures within `GATEWAY_ERROR_WINDOW_SECONDS`, recovery after
`GATEWAY_CIRCUIT_RECOVERY_SECONDS`, closing after `GATEWAY_CIRCUIT_HALF_OPEN_SUCCESS_THRESHOLD` successful probes.
Each transition is a Lua script in `resilience/circuit_breaker.py`, so it is atomic across instances.
The failures that count are 429, 5xx, timeouts, network errors, 404/410 and malformed responses.
Client errors (400/422) and auth errors do not count. Keys:
`gateway:circuit:{model}:state|failures|requests|latency|half_open_probes`. The state hash has a
7-day TTL. The rolling-window keys expire after about twice the window.

## 6. Deployment architecture

```mermaid
flowchart TB
    user["Browser"] -->|"HTTPS + Basic auth"| vercel["Vercel<br/>Next.js dashboard"]
    sdk["OpenAI SDK client"] -->|"HTTPS, Bearer key"| web
    vercel -->|"server-to-server<br/>X-Admin-Token (never sent to the browser)"| web

    subgraph render["Render (deployment/render.yaml)"]
        web["Web service: llm-gateway<br/>uvicorn, 1 process / instance<br/>preDeploy: alembic upgrade head"]
        wk["Background worker: shadow-eval-worker<br/>python -m app.worker (same image)"]
        kv[("Key Value (Redis)<br/>noeviction, internal only")]
        db[("PostgreSQL<br/>internal only")]
    end

    web --> kv
    web --> db
    wk --> kv
    wk --> db
    web -->|inference| nim["NVIDIA NIM<br/>integrate.api.nvidia.com"]
    wk -->|judge| nim
```

The web service runs with `SHADOW_EVAL_WORKER_ENABLED=false`, and a separate worker consumes jobs.
Both publish heartbeats (`gateway:shadow_eval:workers:*`, 30 s TTL), visible in
`/health/ready → shadow_eval_workers`. See [DEPLOYMENT.md](DEPLOYMENT.md).

## Component reference

| Concern | Module | Notes |
|---|---|---|
| OpenAI API | `api/chat.py`, `schemas/openai.py` | `/v1/chat/completions` (stream / non-stream), `/v1/models` |
| Complexity | `core/complexity.py` | 6 features: length, code, reasoning, structure, math, context depth. Score = α·weighted mean + (1−α)·noisy-OR of intent features |
| Routing | `core/router.py` | Pure function → `RoutingDecision` |
| Failover | `core/fallback.py`, `resilience/retry.py` | Each provider at most once. Bounded, jittered retries for retryable errors only |
| Breakers | `resilience/circuit_breaker.py` | Lua state machine, rolling window, p95 with sample count |
| Chaos | `resilience/chaos.py` | Per-model 429/503/timeout rules in Redis with TTL, injected in the provider layer |
| Pricing | `core/pricing.py`, `providers/providers.yaml` | Simulated USD per 1M tokens |
| Telemetry | `services/telemetry.py`, `db/models.py` | `inference_requests`, batched writes |
| Shadow-Eval | `shadow_eval/` | Sampler, dispatcher, queue, judge, rubric, worker, repository, heartbeat |
| Adaptive routing | `shadow_eval/adaptation.py`, `resilience/redis_store.py` | `ThresholdStore` (CAS), controller lock |
| Events | `services/event_publisher.py`, `api/events.py` | Capped Redis Stream → SSE with `Last-Event-ID` resume |
| Analytics | `services/analytics.py`, `api/analytics.py`, `api/evals.py` | Postgres aggregates for the dashboard |
| Migrations | `migrations/` (Alembic) | `0001_baseline_schema`, `0002_judge_cost_columns` |
| Worker process | `app/worker.py` | Runs only the Shadow-Eval consumers and the heartbeat |
| Dashboard | `dashboard/` | Next.js App Router, TanStack Query, Recharts, a single shared `EventSource` |

### Data stores

| Store | Key / table | Lifetime |
|---|---|---|
| Redis | `gateway:routing:threshold`, `:threshold_meta`, `:mode` | no TTL (critical state) |
| Redis | `gateway:circuit:{model}:*` | state hash 7 days; window keys ≈ 2× window; probe counter 60 s |
| Redis | `gateway:chaos:{model}` | TTL = rule duration (auto-expire) |
| Redis | `gateway:shadow_eval:jobs` / retry ZSET / dead-letter stream | no TTL; length-bounded |
| Redis | `gateway:events` | capped stream (`EVENTS_STREAM_MAXLEN`) |
| Redis | `gateway:shadow_eval:workers:*` | 30 s heartbeat TTL |
| Redis | `gateway:v1:ratelimit:*`, `gateway:admin:ratelimit:*` | 120 s |
| Postgres | `inference_requests` | one row per request; prompts not stored |
| Postgres | `shadow_evaluations` | purged after `SHADOW_EVAL_RETENTION_DAYS` |
| Postgres | `routing_threshold_history` | every manual or adaptive change |

Because Redis holds the queue and the threshold, production Redis must use `noeviction`
(`render.yaml` sets this).
