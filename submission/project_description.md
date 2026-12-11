# Auto-Route AI: adaptive, cost-aware LLM inference gateway

## Problem

LLM applications usually send every request to one model. When that model is a frontier model,
a one-line factual question costs the same per token as a system-design question. Switching
everything to a small model saves money, but the hard questions get worse answers, and nobody
measures by how much.

## Solution

An OpenAI-compatible gateway in front of NVIDIA NIM that decides per request which model should
answer, then checks that decision:

- A local **complexity classifier** scores each request in about a millisecond. Easy requests go to a
  fast, cheap model and hard ones to a frontier model.
- **Shadow-Eval** has the frontier model grade a sample of the cheap model's answers
  asynchronously, after the user already has the answer, on correctness, completeness, relevance,
  clarity and instruction following.
- An **adaptive controller** moves the routing threshold based on those grades: down when quality
  slips, up when it's comfortably above target.
- **Redis circuit breakers and tiered failover** route around rate limits, outages, timeouts and
  retired models.
- A **live control room** (Next.js + SSE) shows cost, net savings, judge scores, provider health and
  every routing decision in real time, with built-in chaos controls.

Drop-in: any OpenAI SDK works by changing `base_url` and using `model="auto"`.

## Impact (measured)

Benchmark on 50 fixed prompts across 10 categories, real NVIDIA NIM endpoints, **simulated** prices
(`docs/BENCHMARK_REPORT.md`):

| | Net cost | Savings vs all-frontier | Median latency |
|---|---|---|---|
| All-Frontier baseline | $0.356 | – | 10.3 s |
| Static complexity routing | $0.122 | **65.8 %** | 6.3 s |
| Adaptive routing (inference + 50 % Shadow-Eval sampling) | $0.223 | **37.5 %** | 6.5 s |

All 150 requests returned HTTP 200, but with a 1024-token cap the reasoning models left some answers empty
(all-frontier 4/50, static 13/50, adaptive 14/50). The savings are an upper bound on *useful* savings,
and a rerun with a larger token budget is planned. The adaptive controller moved the threshold 0.55 → 0.60 when judged
Fast-tier quality averaged 5.0, then back to 0.55 when it fell to 3.71 (target 4.0). Evaluation is
counted in the bill: at the benchmark's 50 % sample rate the judge cost more than the routed
inference. The production default samples 10 % (cost at that rate not yet measured), and we always report **net** cost.

Quality figures are judge-estimated (LLM-as-a-judge), not human-verified. The reliability and
common-subset quality experiments did not finish in the recorded run (see the report).
Failover under injected 503s was verified by the end-to-end smoke test.

## Built with

Python · FastAPI · httpx · NVIDIA NIM · Redis (Lua, Streams) · PostgreSQL · SQLAlchemy · Alembic ·
Next.js · TypeScript · TanStack Query · Recharts · Tailwind · Docker · Render · Vercel

## Links

See [links.md](links.md).
