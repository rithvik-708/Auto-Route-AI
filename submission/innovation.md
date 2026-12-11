# Innovation

Each piece on its own is familiar: model routers, circuit breakers, LLM-as-a-judge, dashboards.
What this project adds is a **closed loop** that connects them and **accounts for its own cost**.

## 1. Routing that checks itself

A static complexity router is a guess made once. Here, a sample of the cheap model's answers is
graded by the frontier model after the user already has the answer. When judged quality falls below
target, the threshold drops and more traffic goes to the frontier model. When quality is comfortably
above target, it rises and more traffic goes to the cheap model. The routing decision is tied to a
measured outcome instead of a fixed heuristic.

## 2. Evaluation is part of the bill

Quality monitoring costs money. Every judge call runs on the most expensive model. The gateway
records each judge call's tokens and simulated cost and reports **Net Cost = inference + evaluation**,
with savings measured against an all-frontier baseline. The sample rate becomes an explicit
trade-off: more evaluation gives faster, more confident adaptation, at a cost that shows up in the
savings figure.

## 3. Reliability and cost policy in one place

The same gateway that picks the cheapest adequate model also handles the providers' failure modes.
Rate limits, outages, timeouts and retired models open per-model circuit breakers (atomic in Redis
across instances) and fall through tier-specific chains. Cost policy shapes the failover too: simple
requests never fail over to the frontier model, because a cheap request should not become an
expensive one through an outage.

## 4. Evaluation that can't hurt traffic

- The judge never sits on the request path. Responses return first, and evaluation is queued.
- The judge reads the frontier breaker but never records into it, so evaluation load can't trip
  breakers for users.
- Candidate text is fenced as untrusted data with a random nonce, and the judge's output must pass
  strict schema validation, which limits prompt injection through the answer being judged.
- Delivery is at least once, with retries and a dead-letter queue. A slow or broken judge degrades
  the loop, not inference.

## 5. Observable by construction

Every decision is visible as it happens: the classifier score, threshold, chosen model, fallback
reason, breaker transition, sampled evaluation and threshold change are all published as events and
streamed to the control room. Chaos engineering is built in and exercises the real failure path, so
resilience can be demonstrated live.

## 6. Honest measurement

The benchmark compares an all-frontier baseline, static routing and adaptive routing on one fixed
dataset with timestamped raw results and a generated report. Prices are labelled simulated, quality
is labelled judge-estimated, percentiles are withheld when samples are too small, and failed requests
are excluded from cost comparisons so they cannot make a configuration look cheaper.
