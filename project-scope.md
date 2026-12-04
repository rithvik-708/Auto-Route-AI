### 1. Zero-Cost NVIDIA NIM Setup (Model Tiering)

NVIDIA NIM’s hosted endpoints at `[https://integrate.api.nvidia.com/v1](https://integrate.api.nvidia.com/v1)` are fully OpenAI-compatible, require no credit card, and operate on a free prototyping tier governed by rate limits (roughly ~40 RPM per model) rather than expiring credits.

To demonstrate **cost-aware routing** and **failover** without paying for OpenAI/Anthropic keys, map three distinct NIM models to simulated pricing tiers in your gateway's config:

| Gateway Tier | NVIDIA NIM Model ID | Simulated Cost (per 1M tokens) | Role in Your Gateway |
| --- | --- | --- | --- |
| **Fast / Cheap** | `nvidia/nemotron-3.5-lightning-30b-a3b` | $0.15 in / $0.45 out | Simple queries, classification, summarization |
| **Balanced Fallback** | `deepseek-ai/deepseek-v4.1-flash` | $0.30 in / $0.90 out | Automatic failover when Fast or Frontier degrades |
| **Frontier / Judge** | `nvidia/nemotron-3-ultra-550b-a55b` | $3.00 in / $12.00 out | Complex reasoning, coding, and async Shadow-Eval grading |

*(Tip: Keep `meta/llama-3.3-70b-instruct` as a fourth backup slug in case one endpoint hits its free-tier rate cap during your demo.)*

---

### 2. Recommended Tech Stack (72-Hour Sprint)

| Layer | Tech Choice | Why It Wins in 72 Hours |
| --- | --- | --- |
| **Gateway Proxy** | **Python + FastAPI + `httpx**` | Native async streaming (`StreamingResponse`) for OpenAI `/v1/chat/completions` SSE passthrough; minimal boilerplate. |
| **Fast-Path Router** | **Heuristic + Local Classifier** | Combine token length, code-block/keyword heuristics, and a lightweight scoring function to classify complexity in **<5ms** (zero extra API latency). |
| **Circuit Breaker & State** | **Redis** (Upstash free tier or local Docker) | Atomic sliding-window counters for error rates (`429`/`503`) and p95 latency per provider; instant `CLOSED -> OPEN -> HALF_OPEN` transitions. |
| **Telemetry & Evals DB** | **PostgreSQL** (Neon / Supabase free tier) | Stores request logs, routed tier, latency, simulated cost savings, and Shadow-Eval judge scores. |
| **Async Shadow-Eval** | **FastAPI `BackgroundTasks` or Redis Queue** | Fires after returning the user's response; samples 10% of Fast-tier responses, grades them (1–5) via the Frontier model, and updates the routing threshold in Redis. |
| **Control Room UI** | **Next.js (App Router) + TypeScript + Tailwind + Recharts** | High-contrast dark-mode dashboard with live WebSocket/SSE telemetry, circuit-breaker status badges, and a chaos-injection toggle. |
| **Deployment** | **Render / Railway (Backend) + Vercel (Frontend)** | Both have free tiers and auto-deploy from GitHub so judges can test a live URL. |

---

### 3. 72-Hour Execution Plan

#### Day 1 (Hours 0–24): Core Proxy, Router & Circuit Breaker

* **Hours 0–4 — Repo & NIM Wiring:** Scaffold a monorepo (`/gateway`, `/dashboard`, `/scripts`). Verify streaming and non-streaming calls to all three NIM endpoints using `httpx.AsyncClient` against `[https://integrate.api.nvidia.com/v1/chat/completions](https://integrate.api.nvidia.com/v1/chat/completions)`.
* **Hours 4–10 — OpenAI-Compatible Proxy:** Implement `POST /v1/chat/completions` accepting standard OpenAI payloads. Add a custom response header (e.g., `X-Gateway-Model`, `X-Gateway-Tier`, `X-Gateway-Savings-USD`) so any OpenAI SDK client works out of the box.
* **Hours 10–18 — Fast-Path Complexity Router:** Build the <20ms classifier (prompt length, structural complexity, reasoning keywords, multi-turn depth) that outputs a `0.0–1.0` complexity score and routes against a dynamic threshold stored in Redis.
* **Hours 18–24 — Redis Circuit Breaker + Chaos Endpoint:** Track rolling 60-second error rates and p95 latency per model in Redis. Build an admin endpoint `POST /admin/chaos` that lets you artificially inject `429` rate limits or `503` failures on any model so you can reliably demo self-healing on demand.

#### Day 2 (Hours 24–48): Shadow-Eval Agent & Live Dashboard

* **Hours 24–32 — Async Shadow-Eval Loop:** On 10% of Fast-tier requests, trigger a background task that sends `(prompt, fast_response)` to `nvidia/nemotron-3-ultra-550b-a55b` with a strict JSON rubric (`score: 1-5`, `reason`). If the rolling average drops below `4.0`, automatically lower the complexity threshold in Redis to route more traffic to stronger models.
* **Hours 32–42 — Next.js Telemetry Dashboard:** Build 4 high-signal panels:
1. **Live Cost Savings Ticker** (Actual Spend vs. All-Frontier Baseline).
2. **Provider Health & Circuit Breakers** (live `HEALTHY / DEGRADED / OPEN` state + p95 latency sparklines).
3. **Live Request Stream** (table showing prompt snippet, complexity score, routed model, fallback triggered, and latency).
4. **Chaos & Threshold Controls** (one-click "Simulate 429 Outage" button + live Shadow-Eval threshold indicator).


* **Hours 42–48 — Load-Test & Demo Script:** Write a Python `asyncio` load generator (`/scripts/demo_traffic.py`) that fires a realistic mix of simple and complex prompts at your gateway while respecting NIM's ~40 RPM cap.

#### Day 3 (Hours 48–72): Deployment, Hardening & Submission

* **Hours 48–56 — Production Deploy:** Deploy FastAPI + Redis + Postgres and the Next.js dashboard. Test end-to-end from a fresh Python script using the official `openai` SDK pointed at your deployed URL.
* **Hours 56–64 — Code Cleanup & Architecture Docs:** Write a crisp `README.md` with an architecture diagram, curl/SDK quickstart, and benchmark numbers from your load test. Add unit tests for the router and circuit-breaker state transitions (judges inspect the repo for the 35% Architecture rubric).
* **Hours 64–70 — Record 3-Minute Demo Video:** Show: (1) 15s problem setup, (2) 30s architecture walkthrough, (3) 90s live demo—run traffic, hit the "Simulate 429 Outage" button, watch the circuit breaker trip and reroute with **0 dropped requests**, and show Shadow-Eval adjusting the threshold, (4) 30s code highlight.
* **Hours 70–72 — Devpost Submission:** Buffer for upload, link verification, and final sanity check before **Dec 7, 10:30 AM IST**.