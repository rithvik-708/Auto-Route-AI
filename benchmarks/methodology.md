# Benchmark methodology

## Question

How much does complexity-based routing (static, and with quality-driven adaptation) reduce
inference cost compared with sending every request to the frontier model? What does it cost in
judge-estimated quality, latency and reliability?

## Configurations

| | Request | Threshold | Shadow-Eval |
|---|---|---|---|
| **A · All-Frontier** | `model=<frontier id>` | n/a | off |
| **B · Static routing** | `model=auto` | pinned (manual mode) at `--threshold` (0.55) | off |
| **C · Adaptive routing** | `model=auto` | starts at the same 0.55, adaptive mode on | on, `--adaptive-sample-rate` (0.5) |

All three send the same prompts in the same order with the same `max_tokens` (1024) and the
models' default temperature. Concurrency (2) and pacing (≤ 20 starts per minute) are the same too.
Breakers are reset before each configuration, and the runner restores the gateway state afterwards.

## Dataset

`dataset.jsonl` holds 50 prompts, 5 in each of 10 categories: factual, summarization,
classification, basic coding, complex coding, math reasoning, algorithm design, debugging,
architecture design and multi-step reasoning. By our human label, 17 are simple, 14 moderate and 19 complex. Prompts were written to avoid favouring one model: short factual
lookups that a small model should get right sit alongside proofs and design questions where a larger
model should help. Each prompt records explicit criteria. 28 also carry a reference answer for
human spot checks.

## Cost

- **Measured usage only.** Cost = provider-reported `prompt_tokens` and `completion_tokens` ×
  the gateway's **simulated** prices per 1M tokens (`providers.yaml`). A request without usage
  contributes no cost and is counted as `usage_missing`.
- **Net Cost = inference cost + Shadow-Eval cost.** Shadow-Eval cost is each judge call's own
  reported usage × the frontier price. It is read per request from `/admin/evaluations/{request_id}`
  after the queue drains, so it is attributed to the run exactly.
- **Net Savings = measured All-Frontier cost − Net Cost**, and Savings % = Net Savings / All-Frontier
  cost × 100. The comparison uses only prompts that succeeded in both runs.
- We also report the **same-usage counterfactual**: the frontier price applied to each routed
  request's own token usage (what the gateway's `X-Gateway-Savings-USD` header reports). It differs
  from the measured A cost because different models write different amounts, especially reasoning
  models that spend completion tokens on hidden reasoning.
- The quality-judging pass (below) is benchmark overhead and is **not** part of any configuration's
  net cost.

## Quality (judge-estimated)

- A **common subset**: 20 prompts selected deterministically, round-robin across categories, from
  prompts that succeeded with non-empty answers in every configuration.
- **One judge, one rubric:** the production Shadow-Eval rubric (`gateway/app/shadow_eval/rubric.py`)
  and judge code, called in-process with the frontier model at temperature 0. It scores each answer
  1–5 on correctness, completeness, relevance, clarity and instruction following, plus an overall
  score and `needs_stronger_model`.
- The judge sees only the request and the candidate answer, exactly as in production. The dataset's
  criteria and reference answers are for humans and are not injected.
- **Limitations:** LLM-as-a-judge is imperfect (verbosity and self-preference bias). In A the
  frontier model grades its own answers. With n = 20 per configuration, differences of ±0.2 in the
  mean are within noise. Results are labelled *judge-estimated quality*.

## Latency

- Client-measured end-to-end time for each non-streaming request. Gateway overhead, classifier and
  router time come from the gateway's own response headers (`X-Gateway-*-Ms`). Provider latency is
  end-to-end minus overhead.
- Mean, median/p50, p95 and p99 use the nearest-rank method (always an observed value). **p95 is
  reported only when n ≥ 20 and p99 only when n ≥ 100.** Smaller samples print n/a.
- **Time to first token:** a separate sequential streamed probe of the first 5 prompts per
  configuration, run after the main pass with sampling off. It records the first SSE data chunk and
  the first content or reasoning token.
- **Shadow-Eval path:** enqueue insertion p95, judge latency and queue wait come from the gateway's
  worker statistics (`/admin/evaluations/queue`). They are measured off the request path.

## Reliability

Two controlled scenarios on the Fast model, with the threshold pinned so simple prompts route to Fast:

1. Inject `429` (then, separately, `503`) with the chaos API. The fault is raised inside the
   provider layer, so the request takes the real retry → breaker → failover path.
2. Send 8 simple prompts **sequentially**, recording HTTP status, serving model, fallback reason and
   the Fast breaker's state after each request.
3. Clear the rule and probe every 5 s until a request is served by the Fast model without fallback.
   Recovery time is measured from the clear.

Recorded per scenario: client success rate, client 429, 5xx and timeout counts, how many requests
fallback served, fallback success rate, the models used, the breaker states seen, and recovery time.
These figures describe this workload, not a guarantee. Real upstream rate limits during the run
are recorded as they happen.

## Reproducibility

- Results go to `results/<UTC timestamp>/` and are never overwritten. `manifest.json` records the
  git commit, arguments (secrets excluded), models, prices and controller settings.
- The report is generated (`make_report.py`) from the raw JSON, never written by hand.
- Hosted endpoints vary over time and with shared load. Rerunning gives different absolute latency,
  and somewhat different outputs and token counts, especially without a fixed temperature.

## Controller profile for Config C

Production defaults (`ROUTING_MIN_EVALUATIONS=20`, `ROUTING_QUALITY_WINDOW=50`, a 120 s cooldown,
10 % sampling) are tuned to avoid reacting to noise on real traffic. Over 50 prompts they would
produce about 4 evaluations and no adjustment, so C would just equal B. The benchmark gateway uses
`ROUTING_MIN_EVALUATIONS=5`, `ROUTING_QUALITY_WINDOW=10`, `ROUTING_ADJUSTMENT_COOLDOWN_SECONDS=30` and
a 0.5 sample rate. These values are disclosed in the report and recorded in the result files. A
smaller window makes the controller react faster and more noisily.
