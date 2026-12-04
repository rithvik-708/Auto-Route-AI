# DAY 1 — BUILD A PRODUCTION-GRADE LLM INFERENCE GATEWAY

You are acting as a Senior Backend Engineer, Distributed Systems Architect, and AI Infrastructure Engineer.

Your task is to build DAY 1 of a 72-hour hackathon project: an intelligent, cost-aware LLM inference gateway with adaptive model routing, automatic failover, circuit breakers, and chaos engineering capabilities.

This is NOT a simple API proxy.

The objective is to demonstrate how an intelligent inference gateway can reduce simulated inference costs while maintaining response quality, reliability, and latency.

You must prioritize correct architecture, modularity, observability, and working functionality over unnecessary abstractions.

---

# 0. ENGINEERING PRINCIPLES

Follow these rules throughout development:

1. Write production-quality, typed, modular Python code.
2. Use asynchronous programming wherever network or I/O operations are involved.
3. Do not implement fake functionality or hardcode success responses.
4. Never silently swallow exceptions.
5. Never expose API keys or secrets in logs.
6. Never block the event loop with synchronous network calls.
7. Keep the gateway OpenAI API compatible.
8. Support both streaming and non-streaming responses.
9. Make Redis the shared source of truth for circuit-breaker state and dynamic routing thresholds.
10. Make PostgreSQL the persistent source of truth for request telemetry.
11. Implement dependency injection where it improves testability.
12. All important business logic must be independently testable.

IMPORTANT:
Do not blindly implement all features in one giant file.

Build the system incrementally. After completing each phase, run relevant tests, fix failures, and verify that the implementation actually works.

If an architectural decision is ambiguous, choose the simplest reliable implementation and document the trade-off.

---

# 1. PROJECT ARCHITECTURE

Create the following monorepo structure:

```text
llm-inference-gateway/
│
├── gateway/
│   ├── app/
│   │   ├── main.py
│   │   ├── config.py
│   │   ├── dependencies.py
│   │   │
│   │   ├── api/
│   │   │   ├── chat.py
│   │   │   ├── admin.py
│   │   │   └── health.py
│   │   │
│   │   ├── core/
│   │   │   ├── router.py
│   │   │   ├── complexity.py
│   │   │   ├── pricing.py
│   │   │   ├── fallback.py
│   │   │   └── exceptions.py
│   │   │
│   │   ├── providers/
│   │   │   ├── base.py
│   │   │   ├── nvidia.py
│   │   │   └── registry.py
│   │   │
│   │   ├── resilience/
│   │   │   ├── circuit_breaker.py
│   │   │   ├── redis_store.py
│   │   │   └── retry.py
│   │   │
│   │   ├── middleware/
│   │   │   ├── request_id.py
│   │   │   └── logging.py
│   │   │
│   │   ├── schemas/
│   │   │   ├── openai.py
│   │   │   ├── admin.py
│   │   │   └── telemetry.py
│   │   │
│   │   └── services/
│   │       ├── inference.py
│   │       └── telemetry.py
│   │
│   ├── tests/
│   │   ├── test_complexity.py
│   │   ├── test_router.py
│   │   ├── test_circuit_breaker.py
│   │   ├── test_fallback.py
│   │   └── test_chat_api.py
│   │
│   ├── requirements.txt
│   ├── Dockerfile
│   └── .env.example
│
├── dashboard/
│   └── (Day 2 implementation)
│
├── scripts/
│   ├── test_nim.py
│   └── demo_traffic.py
│
├── docker-compose.yml
├── .gitignore
├── Makefile
└── README.md
```

Do not implement the dashboard on Day 1. Prepare the backend interfaces so Day 2 can integrate with them without architectural changes.

TECHNOLOGY STACK:

- Python 3.12+
- FastAPI
- httpx AsyncClient
- Pydantic v2
- Redis
- PostgreSQL
- SQLAlchemy 2.0 async
- asyncpg
- pytest
- pytest-asyncio
- Docker Compose

Use compatible, pinned dependency versions.

---

# 2. NVIDIA NIM PROVIDER CONFIGURATION

Build a provider abstraction that allows multiple inference models to be registered and used interchangeably.

Base URL:

https://integrate.api.nvidia.com/v1

Authentication:

Authorization: Bearer ${NVIDIA_NIM_API_KEY}

Use the following model configuration:

| Tier | Model ID | Input Price / 1M | Output Price / 1M |
|---|---|---:|---:|
| Fast | nvidia/nemotron-3.5-lightning-30b-a3b | $0.15 | $0.45 |
| Balanced | deepseek-ai/deepseek-v4.1-flash | $0.30 | $0.90 |
| Frontier | nvidia/nemotron-3-ultra-550b-a55b | $3.00 | $12.00 |
| Backup | meta/llama-3.3-70b-instruct | Configurable | Configurable |

These are SIMULATED PRICES for benchmarking, not verified NVIDIA billing rates.

Create a configuration-driven provider registry.

Each provider should have:

- Model ID
- Tier
- Input price
- Output price
- Maximum retries
- Request timeout
- Enabled/disabled state
- Priority
- Provider-specific configuration

Environment variables:

```env
NVIDIA_NIM_API_KEY=
NVIDIA_NIM_BASE_URL=https://integrate.api.nvidia.com/v1

REDIS_URL=redis://localhost:6379/0

DATABASE_URL=postgresql+asyncpg://postgres:postgres@localhost:5432/gateway

GATEWAY_DEFAULT_THRESHOLD=0.55
GATEWAY_ERROR_WINDOW_SECONDS=60
GATEWAY_CIRCUIT_FAILURE_THRESHOLD=5
GATEWAY_CIRCUIT_RECOVERY_SECONDS=30
GATEWAY_CHAOS_ENABLED=false

LOG_LEVEL=INFO
```

Never commit real API keys.

IMPORTANT:
NVIDIA NIM model availability, request schemas, and rate limits may change.

Before implementing provider-specific assumptions, inspect the current official API documentation or validate the endpoints using real requests.

Do not assume every model supports identical parameters or streaming behavior.

Implement provider-level error normalization.

Handle:

- HTTP 400: Invalid request
- HTTP 401/403: Authentication or permission failure
- HTTP 429: Rate limit
- HTTP 500/502/503/504: Provider failure
- Connection timeout
- Network errors
- Malformed provider responses

Do not retry permanent client errors.

For retryable errors, use bounded exponential backoff with jitter.

Do not automatically retry a request after streaming has started because doing so can duplicate partial output.

---

# 3. OPENAI-COMPATIBLE API PROXY

Implement:

POST /v1/chat/completions

The gateway must accept standard OpenAI-compatible chat completion payloads.

Example:

```json
{
  "model": "auto",
  "messages": [
    {
      "role": "user",
      "content": "Explain binary search in simple terms."
    }
  ],
  "temperature": 0.7,
  "max_tokens": 1024,
  "stream": false
}
```

Support:

- messages
- model
- temperature
- top_p
- max_tokens / max_completion_tokens where supported
- stop
- stream
- frequency_penalty
- presence_penalty
- n, if supported by the selected provider

Preserve standard OpenAI response structures.

The gateway should support:

1. model = auto: intelligent routing.
2. model = specific registered model: explicit model selection.
3. stream = false: standard JSON response.
4. stream = true: Server-Sent Events passthrough.

The gateway must NOT leak internal provider credentials or internal stack traces.

Add response metadata headers:

```http
X-Gateway-Model: nvidia/nemotron-3.5-lightning-30b-a3b
X-Gateway-Tier: fast
X-Gateway-Complexity: 0.32
X-Gateway-Savings-USD: 0.0042
X-Gateway-Request-ID: uuid
X-Gateway-Fallback: false
```

For savings:

Calculate the hypothetical cost difference between running the request on the frontier model and the model actually selected.

Use actual token usage from the provider response whenever available.

For streaming responses, HTTP headers cannot contain final token usage or final savings calculated from the completed stream.

Therefore, implement an appropriate solution:

- Add available metadata headers at stream start.
- Track usage from provider streaming usage chunks when supported.
- Emit internal telemetry after stream completion.
- Never invent token usage.

Make sure SSE responses correctly preserve:

- data chunks
- event ordering
- [DONE] termination
- disconnect handling
- response cleanup

Use FastAPI StreamingResponse.

---

# 4. INTELLIGENT COMPLEXITY CLASSIFIER

This is one of the most important components.

Create:

core/complexity.py

The classifier should calculate a complexity score between 0.0 and 1.0.

It must be deterministic, lightweight, and execute locally without additional model API calls.

Target classification overhead: under 20ms.

Use a weighted heuristic scoring system.

Features:

A. Prompt length
- Very short requests generally have lower complexity.
- Long requests generally increase complexity.

B. Code-related signals
- Code blocks
- Programming language identifiers
- Stack traces
- SQL queries
- Debugging keywords
- Architecture design requests

C. Reasoning signals
- Analyze
- Prove
- Derive
- Compare
- Evaluate
- Optimize
- Design
- Explain in detail

D. Structural complexity
- Multiple questions
- Multiple instructions
- Long conversation history
- Multiple distinct tasks
- Nested requirements

E. Mathematical complexity
- Equations
- Mathematical notation
- Algorithmic reasoning
- Proof-related terminology

F. Context depth
- Number of messages
- Approximate conversation token count

Implement a transparent weighted scoring algorithm.

Example output:

```json
{
  "score": 0.78,
  "features": {
    "prompt_length": 0.65,
    "code_signals": 0.90,
    "reasoning_signals": 0.80,
    "structural_complexity": 0.75,
    "mathematical_complexity": 0.20,
    "context_depth": 0.60
  },
  "classification": "complex",
  "processing_time_ms": 1.8
}
```

The weights must be configurable.

Avoid simplistic rules such as routing every long prompt to Frontier.

A lengthy summarization request may be relatively simple, whereas a short mathematical proof request may be highly complex.

Keep the classifier modular so a learned classifier can replace it in the future.

---

# 5. ADAPTIVE MODEL ROUTER

Create:

core/router.py

The router must combine:

1. Complexity score
2. Dynamic threshold from Redis
3. Provider health
4. Provider availability
5. Model tier
6. Explicit model selection

Initial threshold:

0.55

Routing behavior:

| Complexity | Selected Tier |
|---|---|
| Below threshold | Fast |
| Above threshold | Frontier |
| Fast unavailable | Balanced |
| Frontier unavailable | Balanced |
| Balanced unavailable | Backup |

Important:
Balanced should not automatically replace every Fast request just because it is available.

Fallback should preserve the original routing intent as much as possible.

Example:

Simple query:

```text
"What is HTTP?"
```

Expected:
Fast model.

Complex query:

```text
"Design a distributed inference gateway with
adaptive routing, queue management, and circuit breakers."
```

Expected:
Frontier model.

If the selected provider is unavailable, route to the next eligible provider.

If no provider is healthy, return an appropriate OpenAI-compatible error response.

Explicit model selection must be respected by default. Do not silently route a user-requested specific model to another model unless an explicit fallback policy allows it.

Create a RoutingDecision object containing:

- request_id
- selected_model
- selected_tier
- complexity_score
- routing_reason
- fallback_attempted
- fallback_reason
- eligible_models
- decision_latency_ms

Keep routing deterministic for identical inputs and health states.

---

# 6. REDIS-BACKED CIRCUIT BREAKER

Create:

resilience/circuit_breaker.py

Implement the following states:

CLOSED:
Provider is healthy and accepts requests.

OPEN:
Provider is temporarily unavailable and new requests must avoid it.

HALF_OPEN:
Allow a limited number of probe requests to test recovery.

State transitions:

CLOSED -> OPEN:
When the provider crosses its configured failure threshold.

OPEN -> HALF_OPEN:
After the configured recovery timeout.

HALF_OPEN -> CLOSED:
After successful probe requests.

HALF_OPEN -> OPEN:
If probe requests fail.

Use Redis as shared state.

Track:

- Error count
- Successful request count
- HTTP 429 count
- HTTP 5xx count
- Timeout count
- Rolling request count
- Rolling error rate
- p95 latency
- Current circuit state
- Last failure timestamp
- Last state transition

Use a rolling 60-second window.

IMPORTANT DISTRIBUTED SYSTEMS REQUIREMENT:

Use Redis atomic operations or Lua scripts for operations that must be atomic.

Do not implement circuit-breaker transitions using unsafe sequences of independent GET and SET calls.

Avoid one global circuit breaker.

Each provider/model must have independent state.

Use Redis key namespacing:

```text
gateway:circuit:{model_id}:state
gateway:circuit:{model_id}:failures
gateway:circuit:{model_id}:requests
gateway:circuit:{model_id}:latency
gateway:circuit:{model_id}:half_open_probes
```

Implement proper expiration policies.

Calculate p95 from a bounded rolling latency sample or an appropriate Redis-compatible data structure.

Do not claim that p95 is accurate if only a small number of samples exist. Expose the sample count.

The circuit breaker should have configurable thresholds.

---

# 7. AUTOMATIC FAILOVER

Create:

core/fallback.py

When a provider fails:

1. Normalize the error.
2. Record the failure in Redis.
3. Update circuit-breaker state.
4. Identify eligible fallback providers.
5. Select the next available provider.
6. Execute the request using the fallback.
7. Record fallback metadata.
8. Return the response through the original OpenAI-compatible API.

Example:

```text
Incoming request
      |
      v
Complexity Router
      |
      v
Fast Model
      |
      X HTTP 429
      |
      v
Circuit Breaker
      |
      v
Fast Model -> OPEN
      |
      v
Fallback Manager
      |
      v
Balanced Model
      |
      v
Successful Response
```

Avoid infinite fallback loops.

Each request must have a bounded fallback attempt count.

Ensure the same provider is not selected twice.

For streaming:

Fallback is allowed before the first response chunk is sent.

Once streaming begins, do not silently switch providers because the client may already have received partial output.

Handle client disconnects and release all resources.

---

# 8. CHAOS ENGINEERING ENDPOINT

Create:

api/admin.py

Implement:

POST /admin/chaos

This endpoint allows the developer to simulate provider failures.

Request example:

```json
{
  "model": "nvidia/nemotron-3.5-lightning-30b-a3b",
  "failure_type": "429",
  "enabled": true,
  "duration_seconds": 60
}
```

Supported failure types:

- 429: Rate limit
- 503: Service unavailable
- timeout: Simulated provider timeout

The chaos system must:

- Be disabled by default.
- Require an admin secret.
- Work independently for each model.
- Support configurable duration.
- Automatically expire.
- Be stored in Redis.
- Be visible through a health/status endpoint.

Implement:

POST /admin/chaos
GET /admin/chaos
DELETE /admin/chaos/{model_id}

IMPORTANT:

Chaos injection must be implemented at the provider adapter or controlled request-execution layer.

Do not make the endpoint simply change a dashboard status.

An actual inference request targeting an injected model must encounter the configured simulated failure and enter the normal error-handling and failover pipeline.

Do not expose administrative endpoints publicly without authentication.

---

# 9. TELEMETRY AND DATABASE PREPARATION

Although full analytics and Shadow-Eval are Day 2 features, establish the persistent telemetry foundation today.

Use SQLAlchemy 2.0 asynchronous sessions.

Create an inference_requests table containing:

- id
- request_id
- timestamp
- requested_model
- selected_model
- selected_tier
- complexity_score
- routing_reason
- fallback_triggered
- fallback_reason
- input_tokens
- output_tokens
- latency_ms
- time_to_first_token_ms
- simulated_input_cost
- simulated_output_cost
- simulated_total_cost
- frontier_baseline_cost
- simulated_savings
- http_status
- success
- streaming
- error_type

Use UUID identifiers.

Add useful indexes for:

- timestamp
- selected_model
- selected_tier
- success

Implement an asynchronous telemetry service.

Telemetry must never unnecessarily block inference responses.

However, do not silently discard database failures.

Use structured logging for failures and establish a reliable bounded persistence strategy.

For Day 1, a bounded background persistence queue with explicit failure logging is acceptable.

Keep the design compatible with Day 2 dashboard queries.

Never persist full user prompts by default.

Store only a short, sanitized prompt snippet if needed for development, with an explicit configuration switch and a safe default of disabled.

---

# 10. OBSERVABILITY AND HEALTH ENDPOINTS

Implement:

GET /health
GET /health/ready
GET /health/providers

GET /admin/providers
GET /admin/circuit-breakers
GET /admin/routing

Health endpoints should expose:

- Gateway health
- Redis connectivity
- PostgreSQL connectivity
- Provider health
- Circuit-breaker states
- Current routing threshold

Example provider response:

```json
{
  "providers": [
    {
      "model": "nvidia/nemotron-3.5-lightning-30b-a3b",
      "tier": "fast",
      "state": "CLOSED",
      "error_rate": 0.02,
      "p95_latency_ms": 850,
      "sample_count": 25
    }
  ]
}
```

Use structured JSON logging.

Every request must have a unique request ID.

Record:

- Request received
- Complexity classification
- Routing decision
- Provider invocation
- Fallback
- Circuit-breaker transition
- Response completion
- Total latency

Never log API keys, authorization headers, or full prompts.

---

# 11. TESTING REQUIREMENTS

Testing is mandatory.

Do not stop after writing code.

Create unit tests and integration tests.

A. Complexity tests:

- Short factual question.
- Long summarization request.
- Complex coding problem.
- Mathematical proof request.
- Multi-turn conversation.
- Prompt containing multiple instructions.

B. Router tests:

- Low complexity selects Fast.
- High complexity selects Frontier.
- Fast unavailable selects Balanced.
- Frontier unavailable selects Balanced.
- Explicit model selection is respected.
- All providers unavailable returns a controlled error.

C. Circuit-breaker tests:

- Starts CLOSED.
- Reaches OPEN after configured failures.
- Moves to HALF_OPEN after recovery timeout.
- Returns to CLOSED after successful probe.
- Returns to OPEN after failed probe.
- Concurrent state transitions remain consistent.

D. Failover tests:

- 429 causes fallback.
- 503 causes fallback.
- Timeout causes fallback.
- Permanent 400 does not trigger unnecessary retries.
- No duplicate provider attempts.
- No infinite loops.
- Streaming failure after first chunk does not switch providers.

E. API tests:

- Valid OpenAI-compatible request.
- Invalid request validation.
- Non-streaming response.
- Streaming response.
- Correct response headers.
- Authentication failures.
- Provider errors.

Use mocked NVIDIA endpoints for deterministic tests.

Do not make the automated test suite depend on real NVIDIA API availability.

---

# 12. NVIDIA CONNECTIVITY VALIDATION

Create:

scripts/test_nim.py

The script must:

1. Load NVIDIA_NIM_API_KEY from environment.
2. Verify connectivity to the NIM API.
3. Send one minimal non-streaming request per configured model.
4. Send one streaming request to each model where supported.
5. Print model-specific status.
6. Print latency.
7. Print returned usage if available.
8. Print normalized error information if unsuccessful.

Use httpx.AsyncClient.

Never print the API key.

Do not assume a model is available just because it exists in configuration.

Distinguish:

- Configuration present
- API authentication successful
- Model endpoint accessible
- Streaming supported
- Model request successful

Rate-limit real API validation. Do not repeatedly test the same model.

---

# 13. LOCAL DEVELOPMENT ENVIRONMENT

Create docker-compose.yml with:

- Redis
- PostgreSQL

The FastAPI application should run locally outside Docker during development, but its Dockerfile must also be prepared.

Provide a Makefile with:

```makefile
make install
make dev
make test
make lint
make docker-up
make docker-down
make nim-test
```

Use environment variables and provide a complete .env.example.

Add proper startup and shutdown lifecycle management:

- Initialize Redis.
- Initialize HTTP clients.
- Initialize database engine.
- Verify critical dependencies.
- Close connections on shutdown.

Use connection pooling appropriately.

Do not create a new httpx client for every inference request.

---

# 14. PERFORMANCE REQUIREMENTS

Measure the following:

1. Complexity classifier execution time.
2. Router decision time.
3. Redis circuit-breaker operation time.
4. Provider response latency.
5. Total gateway overhead.

Do not invent benchmark results.

Create a benchmark script or instrumentation that measures actual values.

Target:

- Local complexity classification: under 20ms.
- Router decision overhead: under 10ms under normal local conditions.
- Efficient connection reuse.
- No synchronous blocking in inference paths.

Treat these as engineering targets, not guaranteed performance claims.

---

# 15. DAY 1 ACCEPTANCE CRITERIA

Day 1 is complete only when the following are functional:

[ ] FastAPI application starts successfully.

[ ] Redis and PostgreSQL connect successfully.

[ ] NVIDIA provider registry loads configured models.

[ ] At least one real NVIDIA NIM inference request succeeds.

[ ] Non-streaming OpenAI-compatible inference works.

[ ] Streaming inference works where supported.

[ ] Complexity classifier returns scores between 0 and 1.

[ ] Router chooses Fast for simple prompts.

[ ] Router chooses Frontier for complex prompts.

[ ] Redis dynamically controls the routing threshold.

[ ] Circuit breaker transitions correctly.

[ ] Injected 429 failures actually enter the failure pipeline.

[ ] Injected 503 failures actually enter the failure pipeline.

[ ] Automatic fallback to another provider works.

[ ] Health endpoints return real system state.

[ ] Telemetry is persisted to PostgreSQL.

[ ] Unit and integration tests pass.

[ ] README includes architecture and setup instructions.

[ ] No secrets are committed.

---

# 16. EXECUTION STRATEGY

Work in the following sequence.

PHASE 1 — Repository Inspection and Scaffolding

Inspect the existing repository before making changes.

Do not overwrite existing files blindly.

Create the project structure, dependencies, configuration, Docker Compose, and application skeleton.

Verify the local environment.

PHASE 2 — NVIDIA Provider

Implement the NIM provider adapter and registry.

Build the connectivity validation script.

Validate actual model availability if credentials are configured.

If credentials are missing, continue with mocked provider tests and clearly report the limitation.

PHASE 3 — OpenAI-Compatible Proxy

Implement request schemas, non-streaming inference, streaming inference, and metadata headers.

Test with mock providers.

PHASE 4 — Complexity Classifier and Router

Implement the scoring algorithm and routing policy.

Add unit tests and measure classification overhead.

PHASE 5 — Redis Circuit Breaker

Implement atomic state management and rolling-window metrics.

Test concurrent failures and recovery transitions.

PHASE 6 — Automatic Failover

Integrate provider health with routing and fallback.

Test 429, 503, timeouts, and permanent errors.

PHASE 7 — Chaos Engineering

Implement authenticated chaos endpoints and real request-layer failure injection.

Verify that chaos triggers actual failover.

PHASE 8 — Telemetry and Observability

Implement persistent request logging, health endpoints, and structured logs.

PHASE 9 — Integration and Documentation

Run the complete test suite.

Fix failures.

Verify streaming and non-streaming paths.

Write the README.

---

# 17. FINAL REPORT

When Day 1 implementation is complete, provide a concise engineering report containing:

1. Architecture implemented.
2. Files and modules created.
3. Features successfully implemented.
4. Tests executed and their results.
5. Real NVIDIA models successfully validated.
6. Models unavailable or untested.
7. Complexity classifier benchmark.
8. Router overhead benchmark.
9. Circuit-breaker test results.
10. Failover test results.
11. Known limitations.
12. Exact commands to start the project.
13. Remaining Day 1 tasks, if any.
14. Recommended Day 2 integration points.

DO NOT claim that something works unless you have tested it.

DO NOT mark Day 1 complete if core acceptance criteria are failing.

If you encounter blockers, explain them and continue implementing independent components wherever possible.

Your first action should be to inspect the repository and report the current state before modifying anything.

Then proceed phase by phase.

The final objective is a working, testable, modular LLM inference gateway that can serve as the infrastructure foundation for Day 2's Shadow-Eval agent and real-time control dashboard.