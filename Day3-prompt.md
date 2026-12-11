# DAY 3 — PRODUCTION DEPLOYMENT, PERFORMANCE BENCHMARKING, HARDENING & HACKATHON SUBMISSION

You are acting as a Principal Software Architect, DevOps Engineer, AI Infrastructure Engineer, Performance Engineer, and Technical Product Lead.

You are continuing an existing project: an intelligent, cost-aware, adaptive LLM inference gateway.

This is DAY 3 of a 72-hour hackathon sprint.

The project has already undergone two development stages.

DAY 1:
- FastAPI inference gateway.
- OpenAI-compatible API.
- NVIDIA NIM provider integration.
- Complexity-based intelligent routing.
- Redis-backed circuit breakers.
- Automatic provider failover.
- Chaos engineering.
- PostgreSQL telemetry.
- Structured logging.

DAY 2:
- Asynchronous Shadow-Eval Agent.
- Redis-backed evaluation queue.
- Frontier model as an answer-quality judge.
- Structured quality scoring.
- Adaptive routing threshold controller.
- PostgreSQL evaluation persistence.
- Real-time Redis event publishing.
- Server-Sent Events.
- Next.js Control Room dashboard.
- Cost analytics.
- Provider health monitoring.
- Live request stream.
- Routing intelligence dashboard.
- Evaluation analytics.
- Chaos controls.
- Load generator.

Your responsibility is to transform this system into a demonstrable, publicly accessible, well-tested, documented hackathon submission.

THIS IS NOT A REBUILD.

Do not replace working architecture with simpler implementations just to save time.

Do not rewrite Day 1 or Day 2 modules unnecessarily.

Do not introduce new frameworks unless they solve a real problem.

Your highest priorities are:

1. Functional production deployment.
2. End-to-end correctness.
3. Security and reliability.
4. Reproducible experimental results.
5. Clear architecture documentation.
6. A polished hackathon demonstration.
7. Complete submission readiness.

---

# 0. CORE OBJECTIVE

The final product must demonstrate:

A traditional LLM application sends requests to a selected model.

Our system intelligently determines which model should handle each request, evaluates the quality of cheaper-model responses asynchronously, and adapts future routing decisions based on measured quality.

The product must demonstrate the relationship between:

- Inference cost.
- Answer quality.
- Model latency.
- Provider reliability.
- Routing decisions.
- Evaluation overhead.

The final engineering objective is:

MINIMIZE NET INFERENCE COST WHILE MAINTAINING AN ACCEPTABLE LEVEL OF RESPONSE QUALITY AND RELIABILITY.

Use the following accounting model:

Net Cost = User Inference Cost + Shadow-Eval Cost

Net Savings = All-Frontier Baseline Cost - Net Cost

Savings Percentage = Net Savings / All-Frontier Baseline Cost × 100

Clearly label simulated model prices.

Do not describe simulated prices as actual NVIDIA billing rates.

Do not claim optimal routing or guaranteed quality.

---

# 1. PHASE 1 — COMPLETE PROJECT AUDIT

Before modifying anything, inspect the entire repository.

Inspect:

- Root README.
- Backend architecture.
- Frontend architecture.
- Provider adapters.
- Routing engine.
- Complexity classifier.
- Circuit breakers.
- Failover manager.
- Redis integrations.
- PostgreSQL models.
- Database migrations.
- Shadow-Eval worker.
- Evaluation queue.
- Adaptive routing controller.
- Event publisher.
- SSE endpoints.
- Dashboard pages.
- Authentication.
- Docker configuration.
- Environment configuration.
- Tests.
- Scripts.

Run all existing backend and frontend tests.

Identify:

1. Broken functionality.
2. Missing environment variables.
3. Inconsistent API contracts.
4. Unused or duplicate modules.
5. Database migration problems.
6. Frontend/backend integration problems.
7. Potential deployment blockers.
8. Security issues.
9. Incorrect cost calculations.
10. Incorrect quality metrics.

Create:

docs/DAY3_AUDIT.md

Include:

- Existing system status.
- Critical issues.
- Deployment blockers.
- Required fixes.
- Deployment architecture.
- Final validation checklist.

Do not start deployment until critical issues are identified.

However, do not spend excessive time rewriting working components.

---

# 2. PHASE 2 — PRODUCTION DEPLOYMENT ARCHITECTURE

Prepare the application for public deployment.

Recommended deployment structure:

```text
                    PUBLIC INTERNET
                          |
              +-----------+-----------+
              |                       |
              v                       v
        Next.js Frontend         FastAPI Gateway
           Vercel                 Render/Railway
                                      |
                         +------------+------------+
                         |                         |
                         v                         v
                       Redis                  PostgreSQL
                    Upstash/Redis             Neon/Supabase
                         |
                         v
                   Shadow-Eval Queue
                         |
                         v
                 Background Worker
                         |
                         v
                  NVIDIA NIM APIs
```

Deployment providers are suggestions, not assumptions.

Inspect their current deployment requirements, pricing, connection limits, persistent-process support, and free-tier restrictions before selecting them.

Do not assume a free tier guarantees always-on services.

Prefer infrastructure that supports persistent background workers and SSE connections.

Create:

```text
deployment/
    README.md
    render.yaml
    railway.json
    Dockerfile
    .dockerignore
```

Only create provider-specific deployment manifests for the provider actually selected.

---

# 3. BACKEND PRODUCTION HARDENING

Prepare FastAPI for deployment.

## 3.1 Docker configuration

Create or improve a production Dockerfile.

Requirements:

- Python 3.12+.
- Multi-stage build if useful.
- Non-root runtime user.
- Pinned dependencies.
- Minimal runtime image.
- Proper working directory.
- Health check.
- Environment-based configuration.
- Graceful shutdown.
- No secrets embedded in the image.

Use a production ASGI server configuration.

Support:

- Configurable worker count.
- Request timeouts.
- Graceful worker shutdown.
- Proper connection lifecycle management.

Do not run multiple application workers without validating that Redis-backed state and background-worker architecture support the configuration.

## 3.2 Environment configuration

Create:

.env.example

Include every required environment variable.

Organize variables into:

Application:

```env
APP_ENV=production
LOG_LEVEL=INFO
API_BASE_PATH=/v1
```

NVIDIA:

```env
NVIDIA_NIM_API_KEY=
NVIDIA_NIM_BASE_URL=https://integrate.api.nvidia.com/v1
```

Redis:

```env
REDIS_URL=
```

PostgreSQL:

```env
DATABASE_URL=
```

Authentication:

```env
ADMIN_API_KEY=
DASHBOARD_ORIGIN=
CORS_ORIGINS=
```

Shadow-Eval:

```env
SHADOW_EVAL_ENABLED=true
SHADOW_EVAL_SAMPLE_RATE=0.10
SHADOW_EVAL_MAX_CONCURRENCY=2
```

Routing:

```env
ROUTING_THRESHOLD_INITIAL=0.55
ROUTING_QUALITY_TARGET=4.0
ROUTING_THRESHOLD_MIN=0.25
ROUTING_THRESHOLD_MAX=0.85
```

Production:

```env
REQUEST_TIMEOUT_SECONDS=60
MAX_REQUEST_BODY_BYTES=1048576
```

Adapt the exact names to existing configuration.

Never commit real environment values.

Validate required settings at startup.

Fail clearly if critical production configuration is missing.

Do not expose secrets through health endpoints.

## 3.3 Connection management

Review:

- httpx connection pooling.
- Redis connection pooling.
- SQLAlchemy engine pooling.
- Database session lifecycle.
- Background worker lifecycle.
- SSE subscriber cleanup.

Implement graceful shutdown.

Ensure that application shutdown does not silently abandon active evaluation jobs.

## 3.4 Production API security

Implement or verify:

- Admin API authentication.
- Request body size limits.
- Input validation.
- CORS restrictions.
- API rate limiting.
- Secret redaction.
- Safe exception handling.
- Administrative endpoint protection.
- Chaos endpoint authentication.
- Dashboard authentication where required.
- Proper HTTP status codes.

Do not expose internal stack traces.

Do not log API keys, authorization headers, or full user prompts.

Review SSE authentication separately.

Browser EventSource does not support arbitrary Authorization headers in its native constructor.

Choose a secure solution such as:
- Secure same-site session cookies.
- A short-lived scoped event-stream token.
- An authenticated same-origin backend-for-frontend proxy.

Never put a long-lived admin secret in a URL.

---

# 4. DATABASE MIGRATIONS AND PERSISTENCE

Review all PostgreSQL tables.

Expected tables include:

- inference_requests
- shadow_evaluations
- routing_threshold_history

Add other tables only when justified.

Use Alembic for database migrations if not already implemented.

Requirements:

1. Create a clean initial migration.
2. Add missing columns.
3. Add indexes.
4. Validate foreign keys.
5. Preserve existing data.
6. Support migration execution during deployment.
7. Avoid destructive schema changes.

Create commands:

```bash
alembic upgrade head
alembic current
alembic history
```

Do not automatically run destructive migrations on every application startup.

Document the migration procedure.

Review database connection limits.

Use appropriate pool sizing for the selected hosting provider.

Verify that database persistence works after redeployment.

Do not rely on local container files for production persistence.

---

# 5. REDIS AND BACKGROUND WORKER DEPLOYMENT

The system requires Redis for:

- Circuit breakers.
- Routing threshold.
- Evaluation queue.
- Provider health metrics.
- Chaos injection state.
- Live telemetry events.

Review all Redis key expiration policies.

Ensure that critical data is not lost due to inappropriate TTLs.

Deploy the Shadow-Eval worker as a separate persistent process if the hosting environment supports it.

Worker responsibilities:

- Consume evaluation jobs.
- Call Frontier judge.
- Validate evaluation results.
- Persist evaluation results.
- Update rolling quality metrics.
- Trigger adaptive routing.
- Acknowledge completed jobs.

Implement:

- Consumer recovery.
- Bounded retries.
- Dead-letter queue.
- Graceful shutdown.
- Worker health monitoring.
- Queue-depth monitoring.

Make sure multiple workers cannot apply the same adaptive threshold update twice.

Use Redis atomic operations or distributed locking where appropriate.

Do not run multiple independent copies of the evaluation controller without coordination.

Create a worker health endpoint or heartbeat mechanism.

---

# 6. PHASE 3 — FRONTEND PRODUCTION DEPLOYMENT

Prepare the Next.js application for public deployment.

Requirements:

- Production build succeeds.
- TypeScript checks pass.
- ESLint checks pass.
- No runtime console errors.
- All API requests use the correct deployed backend.
- No localhost URLs remain in production configuration.
- Environment variables are correctly configured.
- SSE connections use the deployed endpoint.
- Reconnection behavior works.
- Dashboard remains usable during backend outages.

Create:

dashboard/.env.example

Example:

```env
NEXT_PUBLIC_API_BASE_URL=https://your-gateway.example.com
```

Only expose public, non-secret values using NEXT_PUBLIC variables.

Never expose:

- NVIDIA API key.
- Redis credentials.
- PostgreSQL credentials.
- Admin API secrets.

Verify every dashboard page:

1. Overview.
2. Providers.
3. Requests.
4. Evaluations.
5. Routing.
6. Settings and chaos controls.

Implement meaningful loading states.

Implement empty states.

Implement backend-unavailable states.

Do not display fake metrics when an API fails.

If data is unavailable, clearly display that it is unavailable.

Use responsive layouts.

Verify desktop and mobile layouts.

---

# 7. PHASE 4 — END-TO-END VALIDATION

Create:

scripts/smoke_test.py

The script must test the deployed gateway.

Use the official OpenAI Python SDK.

Example:

```python
from openai import OpenAI

client = OpenAI(
    api_key="YOUR_GATEWAY_API_KEY",
    base_url="https://your-gateway.example.com/v1"
)

response = client.chat.completions.create(
    model="auto",
    messages=[
        {
            "role": "user",
            "content": "Explain what an API is."
        }
    ]
)

print(response.choices[0].message.content)
```

The example must use the gateway's supported authentication convention.

The script must verify:

1. Public gateway health.
2. Readiness endpoint.
3. Redis connectivity.
4. PostgreSQL connectivity.
5. Provider availability.
6. Simple request routing.
7. Complex request routing.
8. Non-streaming inference.
9. Streaming inference.
10. Response metadata.
11. Request telemetry persistence.
12. Shadow-Eval job creation.
13. Evaluation completion.
14. Adaptive threshold update.
15. Circuit-breaker status.
16. Chaos injection.
17. Actual fallback.
18. Dashboard analytics endpoints.
19. SSE connection.
20. Graceful error handling.

Produce a structured report.

Do not fail the entire test because an optional model is unavailable.

Distinguish critical failures from optional provider limitations.

Use a controlled test workload.

Do not exhaust NVIDIA NIM rate limits.

---

# 8. PHASE 5 — REPRODUCIBLE BENCHMARKING

This is one of the most important parts of the final submission.

A strong infrastructure project needs evidence, not just screenshots.

Create:

```text
benchmarks/
    README.md
    methodology.md
    run_benchmarks.py
    results/
        baseline.json
        gateway.json
        adaptive.json
        reliability.json
```

Never overwrite previous experiment results without explicit instruction.

Use timestamped experiment runs.

## 8.1 Benchmark objectives

Measure four primary dimensions:

A. Cost efficiency.
B. Answer quality.
C. Latency.
D. Reliability.

Compare three configurations.

CONFIGURATION A — ALL-FRONTIER BASELINE

Every request is sent directly to the Frontier model.

CONFIGURATION B — STATIC ROUTING

Requests are routed using the Day 1 complexity classifier.

No quality-driven threshold adaptation.

CONFIGURATION C — ADAPTIVE ROUTING

Requests are routed using complexity classification plus Shadow-Eval-driven threshold adaptation.

All configurations must use the same benchmark prompt dataset wherever possible.

Use comparable provider settings and generation parameters.

Record unavailable measurements rather than inventing values.

## 8.2 Benchmark dataset

Create:

benchmarks/dataset.jsonl

Include at least 50 representative prompts, with categories such as:

- Factual questions.
- Summarization.
- Classification.
- Basic coding.
- Complex coding.
- Mathematical reasoning.
- Algorithm design.
- Debugging.
- Architecture design.
- Multi-step reasoning.

Include a category and expected evaluation criteria for each prompt.

Avoid using only prompts that favor one model.

Create a fixed dataset for repeatability.

Where practical, include reference answers or explicit scoring criteria for a subset of prompts.

## 8.3 Cost benchmarks

Record:

- Input tokens.
- Output tokens.
- Model used.
- Model tier.
- Simulated input cost.
- Simulated output cost.
- Total inference cost.
- Shadow-Eval cost.
- All-Frontier baseline cost.
- Net savings.
- Savings percentage.

Calculate using actual reported token usage whenever available.

If provider usage is unavailable, mark it as missing or use a clearly labeled estimate.

Do not mix measured and estimated values without distinguishing them.

## 8.4 Quality benchmarks

Record:

- Judge score.
- Correctness.
- Completeness.
- Relevance.
- Clarity.
- Instruction following.
- Judge model.
- Judge evaluation latency.

Use the same rubric across configurations.

Where possible, evaluate outputs with a consistent independent evaluation procedure.

Avoid evaluating only sampled Fast responses when comparing overall system quality.

For a statistically meaningful comparison, select a common evaluation subset and evaluate the outputs from all configurations using the same rubric.

Remember that LLM-as-a-judge is imperfect.

Label quality results as judge-estimated quality.

## 8.5 Latency benchmarks

Record:

- End-to-end latency.
- Time to first token.
- Provider latency.
- Gateway overhead.
- Router execution time.
- Shadow-Eval queue insertion latency.
- Judge processing latency.

Calculate:

- Mean.
- Median.
- p50.
- p95.
- p99 where sample size permits.

Do not confuse average latency with p95.

Do not calculate misleading p99 values from tiny sample sizes.

## 8.6 Reliability benchmarks

Measure:

- Request success rate.
- HTTP 429 count.
- HTTP 5xx count.
- Timeout count.
- Fallback success rate.
- Circuit-breaker transitions.
- Recovery time.
- Requests failed during chaos injection.
- Requests completed successfully after fallback.

Run a controlled 429 failure scenario.

Run a controlled 503 failure scenario.

Verify that the gateway uses the actual fallback path.

Report the exact workload and conditions.

Never claim guaranteed zero dropped requests.

If zero failures occurred in a specific test, report it as a result of that workload, not as a system-wide guarantee.

## 8.7 Benchmark execution

Create a single command:

```bash
python benchmarks/run_benchmarks.py
```

Support:

```bash
python benchmarks/run_benchmarks.py --config all-frontier

python benchmarks/run_benchmarks.py --config static-routing

python benchmarks/run_benchmarks.py --config adaptive-routing
```

Add options for:

- Dataset selection.
- Number of requests.
- Concurrency.
- Request interval.
- Repetition count.
- Output directory.

Respect provider rate limits.

Use rate limiting and bounded concurrency.

Never launch unrestricted concurrent requests against NVIDIA NIM.

## 8.8 Benchmark report

Generate:

docs/BENCHMARK_REPORT.md

Include:

1. Experimental setup.
2. Hardware and hosting environment.
3. Dataset details.
4. Model configurations.
5. Simulated pricing assumptions.
6. Cost comparison.
7. Quality comparison.
8. Latency comparison.
9. Reliability comparison.
10. Limitations.
11. Reproducibility commands.
12. Raw result file references.

Create clear charts comparing:

- Total cost by configuration.
- Net savings.
- Judge-estimated quality.
- p50 and p95 latency.
- Model distribution.
- Fallback success rate.

Use only measured data.

Do not manufacture impressive-looking benchmark results.

If the benchmark is incomplete, clearly mark it as incomplete.

---

# 9. PHASE 6 — FINAL SYSTEM HARDENING

Perform a production-readiness review.

## 9.1 Security audit

Inspect:

- Exposed API keys.
- Git history for accidental secrets.
- Unprotected admin endpoints.
- CORS configuration.
- SQL injection risks.
- Unsafe JSON parsing.
- Authentication weaknesses.
- Public Redis access.
- Public database access.
- Sensitive logging.
- SSE information leakage.
- Request body limits.
- Rate limiting.

Add security documentation.

Do not run destructive or intrusive security scans against third-party infrastructure.

## 9.2 Resilience audit

Verify:

- Redis disconnection handling.
- PostgreSQL disconnection handling.
- NVIDIA timeout handling.
- NIM rate-limit handling.
- Judge failure handling.
- Queue backlog handling.
- Worker restart behavior.
- SSE reconnection.
- Frontend backend-outage behavior.

Make sure inference can continue when Shadow-Eval is temporarily unavailable, subject to the gateway's documented dependencies.

Shadow-Eval failure must not become a user-facing inference failure.

## 9.3 Observability audit

Verify:

- Request IDs.
- Structured logs.
- Provider metrics.
- Routing decisions.
- Fallback events.
- Circuit-breaker transitions.
- Shadow-Eval lifecycle.
- Threshold adjustments.
- Cost calculations.
- Worker health.

Ensure logs are useful for diagnosing production issues without exposing user content.

## 9.4 Dependency and code quality audit

Run:

Backend:
- pytest
- Ruff
- MyPy where configured
- Dependency vulnerability checks

Frontend:
- npm run build
- npm run lint
- TypeScript validation
- Relevant frontend tests

Resolve all critical errors.

Review unnecessary dependencies.

Pin versions.

Remove debug code.

Remove unused imports.

Do not perform broad, risky refactors in the final hours.

---

# 10. PHASE 7 — ARCHITECTURE AND PROJECT DOCUMENTATION

The repository must explain the project to a technical judge who has never seen it.

Update README.md.

The README should follow this structure:

## 1. Project Introduction

Explain the problem:

LLM applications frequently overuse expensive models for tasks that cheaper models could handle.

This creates unnecessary inference costs.

Introduce the adaptive inference gateway.

## 2. Key Features

- Intelligent complexity-based routing.
- Multi-model NVIDIA NIM integration.
- OpenAI-compatible API.
- Redis-backed circuit breakers.
- Automatic failover.
- Asynchronous Shadow-Eval.
- Quality-driven adaptive routing.
- Real-time infrastructure dashboard.
- Chaos engineering.
- Cost and quality analytics.

## 3. Architecture

Include a Mermaid architecture diagram.

Show:

Client
-> Gateway
-> Complexity Router
-> Model Provider
-> Response

Then:

Response
-> Shadow Sampling
-> Redis Queue
-> Frontier Judge
-> PostgreSQL
-> Adaptive Controller
-> Redis Threshold

Also show:

Redis Events
-> SSE
-> Next.js Dashboard

## 4. Technology Stack

Explain why each technology was selected.

## 5. Quick Start

Provide complete local setup commands.

## 6. Environment Variables

Document required configuration.

Never expose actual credentials.

## 7. API Usage

Show curl and official OpenAI SDK examples.

## 8. Adaptive Routing Explanation

Explain the scoring algorithm and threshold behavior.

## 9. Shadow-Eval Explanation

Explain the sampling mechanism and judge rubric.

## 10. Cost Model

Explain simulated pricing and net savings calculation.

## 11. Dashboard

Include screenshots.

## 12. Benchmark Results

Include actual experimental results.

## 13. Deployment

Provide live URLs if deployment succeeded.

## 14. Limitations

Document:

- Judge evaluation limitations.
- NIM rate limits.
- Simulated pricing assumptions.
- Streaming failover limitations.
- Free-tier deployment constraints.
- Dataset limitations.

## 15. Future Work

Discuss possible improvements:

- Learned complexity classifier.
- Multi-objective routing optimization.
- Confidence-aware evaluation.
- Context-sensitive model selection.
- Continuous calibration.
- GPU-aware scheduling.
- Token-level cost prediction.
- Queue-aware routing.

Create additional documentation:

```text
docs/
    ARCHITECTURE.md
    API_REFERENCE.md
    DEPLOYMENT.md
    SECURITY.md
    BENCHMARK_REPORT.md
    DAY3_AUDIT.md
```

Keep documentation consistent with actual implementation.

---

# 11. PHASE 8 — ARCHITECTURE DIAGRAMS

Create professional Mermaid diagrams.

At minimum:

1. High-level system architecture.
2. Inference request lifecycle.
3. Shadow-Eval lifecycle.
4. Adaptive routing feedback loop.
5. Circuit-breaker state transitions.
6. Deployment architecture.

Use Mermaid flowcharts and sequence diagrams.

Make the diagrams readable in GitHub README.

Avoid unnecessary complexity.

Each diagram must represent actual code behavior.

---

# 12. PHASE 9 — FINAL THREE-MINUTE DEMO

Create:

demo/
    SCRIPT.md
    SHOT_LIST.md
    demo_checklist.md

The demo should communicate the product within three minutes.

Do not spend too much time on generic introductions.

Recommended structure:

0:00–0:15 — PROBLEM

Explain that conventional LLM applications often use expensive models for every request.

0:15–0:45 — ARCHITECTURE

Show the gateway, model tiers, Redis circuit breakers, and Shadow-Eval.

0:45–1:30 — INTELLIGENT ROUTING

Send simple and complex requests.

Show the selected models and cost comparison.

1:30–2:15 — CHAOS ENGINEERING

Inject a 429 failure.

Show:

- Provider health change.
- Circuit breaker transition.
- Automatic fallback.
- Successful response.

Do not promise zero failures unless the recorded demonstration actually shows it.

2:15–2:40 — SHADOW-EVAL

Show:

- Sampled Fast response.
- Frontier judge evaluation.
- Quality score.
- Threshold adjustment.
- Model distribution changing.

Use actual results or a clearly identified controlled evaluation scenario.

2:40–3:00 — IMPACT

Show measured cost savings, judge-estimated quality, and reliability results.

Conclude with the key idea:

The gateway dynamically balances inference cost, answer quality, latency, and reliability.

## Demo requirements

Use the deployed system.

Prepare demo traffic in advance.

Keep a fallback recording in case external services fail.

Do not fake a live interaction.

Hide all credentials.

Use readable browser zoom.

Ensure the dashboard is populated before recording.

Keep the demo focused on actual engineering functionality.

---

# 13. PHASE 10 — DEVPOST SUBMISSION

Prepare all submission materials.

Create:

submission/
    project_description.md
    technical_overview.md
    innovation.md
    challenges.md
    future_work.md
    demo_script.md
    links.md

The project submission should communicate:

PROBLEM:

LLM applications frequently use expensive models for simple tasks, resulting in unnecessary inference costs.

SOLUTION:

An adaptive LLM inference gateway that selects models based on request complexity and uses asynchronous quality evaluation to refine routing decisions.

INNOVATION:

The combination of:

- Cost-aware model routing.
- Judge-based quality feedback.
- Adaptive routing thresholds.
- Provider resilience.
- Live infrastructure observability.

TECHNICAL IMPLEMENTATION:

Explain:

- FastAPI gateway.
- NVIDIA NIM integration.
- Redis.
- PostgreSQL.
- Next.js dashboard.
- Shadow-Eval.
- Adaptive controller.

IMPACT:

Use actual measured benchmark results.

Do not invent financial savings or quality improvements.

Provide:

- GitHub repository URL.
- Live dashboard URL.
- Gateway URL.
- Demo video URL.
- Architecture diagram.
- Benchmark report.

Verify that all submitted links are publicly accessible where intended.

Ensure the GitHub repository contains no credentials.

---

# 14. PHASE 11 — FINAL ACCEPTANCE TEST

The project is ready for submission only when the following criteria are satisfied.

DEPLOYMENT:

[ ] Backend is deployed.

[ ] Frontend is deployed.

[ ] Redis is reachable.

[ ] PostgreSQL is reachable.

[ ] Background worker is running.

[ ] Database migrations are applied.

[ ] Public URLs work.

[ ] Production environment variables are configured.

BACKEND:

[ ] OpenAI-compatible API works.

[ ] Non-streaming inference works.

[ ] Streaming inference works.

[ ] Complexity router works.

[ ] Circuit breakers work.

[ ] Automatic fallback works.

[ ] Chaos injection works.

[ ] Health endpoints work.

SHADOW-EVAL:

[ ] Evaluation sampling works.

[ ] Evaluation queue works.

[ ] Frontier judge works when available.

[ ] Scores persist to PostgreSQL.

[ ] Adaptive controller works.

[ ] Threshold history persists.

[ ] Shadow-Eval failure does not break inference.

FRONTEND:

[ ] Overview page works.

[ ] Provider page works.

[ ] Request stream works.

[ ] Evaluation page works.

[ ] Routing page works.

[ ] Chaos controls work.

[ ] SSE reconnection works.

[ ] No hardcoded fake metrics.

BENCHMARKING:

[ ] All-Frontier baseline recorded.

[ ] Static-routing benchmark recorded.

[ ] Adaptive-routing benchmark recorded.

[ ] Net evaluation costs calculated.

[ ] Quality comparison performed.

[ ] Latency percentiles recorded.

[ ] Reliability experiment recorded.

DOCUMENTATION:

[ ] README complete.

[ ] Architecture diagrams complete.

[ ] Deployment guide complete.

[ ] API reference complete.

[ ] Benchmark report complete.

[ ] Known limitations documented.

SUBMISSION:

[ ] Demo recorded.

[ ] GitHub repository verified.

[ ] Live URLs verified.

[ ] Devpost description prepared.

[ ] All required submission fields completed.

---

# 15. FINAL EXECUTION ORDER

Work in the following sequence:

PHASE 1 — Full project audit.

PHASE 2 — Production deployment architecture.

PHASE 3 — Backend hardening and Docker.

PHASE 4 — Database migrations and Redis/worker deployment.

PHASE 5 — Frontend deployment.

PHASE 6 — End-to-end smoke testing.

PHASE 7 — Reproducible benchmarks.

PHASE 8 — Security and reliability audit.

PHASE 9 — Architecture and technical documentation.

PHASE 10 — Demo preparation.

PHASE 11 — Devpost submission preparation.

PHASE 12 — Final acceptance testing.

Prioritize a working deployed product over optional enhancements.

If a deployment provider blocks the application, investigate the issue and use an alternative compatible deployment path.

Do not spend the entire sprint fighting a free-tier limitation.

Do not remove critical functionality just to make deployment easier.

If a feature cannot be deployed, document the limitation honestly and preserve a working local demonstration.

Do not claim deployment success before verifying the actual public endpoint.

---

# 16. FINAL ENGINEERING REPORT

At the end, produce a final engineering report containing:

1. Final system architecture.
2. Backend deployment URL.
3. Frontend deployment URL.
4. Redis deployment status.
5. PostgreSQL deployment status.
6. Background worker status.
7. Database migration status.
8. NVIDIA NIM model connectivity.
9. End-to-end API test results.
10. Shadow-Eval functionality.
11. Adaptive routing validation.
12. Circuit-breaker and chaos results.
13. Benchmark methodology.
14. All-Frontier baseline metrics.
15. Static-routing metrics.
16. Adaptive-routing metrics.
17. Net cost savings after judge costs.
18. Judge-estimated quality comparison.
19. p50/p95 latency.
20. Reliability and failover results.
21. Security audit results.
22. Backend and frontend test results.
23. Documentation links.
24. Demo recording location.
25. Submission readiness.
26. Known limitations.
27. Any remaining manual actions.

Classify every acceptance criterion as:

- PASS
- FAIL
- NOT TESTED
- BLOCKED

Never mark an item PASS without evidence.

Do not invent benchmark results.

Do not invent live deployment URLs.

Do not invent successful provider requests.

Do not claim zero dropped requests as a general guarantee.

If something requires human approval or a manual action, explicitly identify it.

The final objective is to deliver a working, publicly accessible, reproducible, technically defensible adaptive LLM inference optimization system.

Begin by auditing the existing Day 1 and Day 2 repository.