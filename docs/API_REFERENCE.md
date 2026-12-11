# API reference

The base URL is your gateway, e.g. `http://127.0.0.1:8000` locally or `https://<service>.onrender.com`.

| Surface | Auth | Notes |
|---|---|---|
| `/v1/*` | `Authorization: Bearer <one of GATEWAY_API_KEYS>` | Open when `GATEWAY_API_KEYS` is empty (development only: production refuses to start without keys). Per-key rate limit `GATEWAY_RATE_LIMIT_PER_MIN`. |
| `/health`, `/health/ready`, `/health/providers` | none | Contain no secrets. Liveness and readiness for load balancers. |
| `/admin/*` | `X-Admin-Token: <GATEWAY_ADMIN_TOKEN>` | Return `503 admin_disabled` until the token is set; a wrong token returns 401. Mutating routes are rate limited (`GATEWAY_ADMIN_RATE_LIMIT_PER_MIN`). |

Errors use the OpenAI shape, `{"error": {"message", "type", "code"}}`, with proper status codes.
They never include stack traces or credentials.

## OpenAI-compatible inference

### `POST /v1/chat/completions`

Standard OpenAI Chat Completions body. `model` is either `"auto"` (route by complexity) or a
registered model ID (see `/v1/models`).

```bash
curl -s -D - "$GATEWAY/v1/chat/completions" \
  -H "Authorization: Bearer $GATEWAY_API_KEY" -H 'content-type: application/json' \
  -d '{"model":"auto","messages":[{"role":"user","content":"Explain what an API is."}],"max_tokens":400}'
```

```python
from openai import OpenAI

client = OpenAI(api_key="<gateway client key>", base_url="https://<your-gateway>/v1")
raw = client.chat.completions.with_raw_response.create(
    model="auto",
    messages=[{"role": "user", "content": "Explain what an API is."}],
    max_tokens=400,
)
print(raw.headers["x-gateway-tier"], raw.headers.get("x-gateway-cost-usd"))
print(raw.parse().choices[0].message.content)
```

Streaming (`"stream": true`) returns standard SSE chunks. The gateway asks NIM for usage and sends
it as the comment line `: gateway-usage {...}` right before `data: [DONE]` (OpenAI SDKs ignore
comments). Usage chunks are forwarded only if the client set `stream_options.include_usage`.

**Request headers**

| Header | Effect |
|---|---|
| `X-Request-ID` | A caller-supplied UUID used as the correlation ID |
| `X-Gateway-Allow-Fallback: true` | Lets an explicitly requested model fail over to other models |

**Response headers**

| Header | Meaning |
|---|---|
| `X-Gateway-Request-ID` | Correlation ID (also in logs, telemetry, events) |
| `X-Gateway-Model`, `X-Gateway-Tier` | The model that actually served the request |
| `X-Gateway-Complexity`, `X-Gateway-Threshold` | Classifier score and the threshold used |
| `X-Gateway-Fallback`, `X-Gateway-Fallback-Reason` | Whether, and why, another model served the request |
| `X-Gateway-Cost-USD`, `X-Gateway-Savings-USD` | Non-streaming only. **Simulated** cost and savings vs the frontier price for the same usage. Omitted when usage is unknown |
| `X-Gateway-Overhead-Ms`, `X-Gateway-Classifier-Ms`, `X-Gateway-Routing-Ms` | Gateway time, measured (total minus upstream) |

**Status codes**: `200` · `400` invalid request · `401` missing or bad key · `404` unknown model ·
`413` body over `MAX_REQUEST_BODY_BYTES` · `429` rate limited (client limit, or every candidate
rate limited) · `502` upstream auth/config error · `503 all_providers_failed`.

### `GET /v1/models`

Lists the registered models in OpenAI format, plus `auto`.

## Health

| Endpoint | Returns |
|---|---|
| `GET /health` | `{"status":"ok"}`: the process is alive |
| `GET /health/ready` | Redis and Postgres checks with latency, telemetry and event queue counters, Shadow-Eval worker heartbeats (`live`, `concurrency`, `in_process`). `503` when not ready |
| `GET /health/providers` | Per model: tier, breaker state, error rate, p50/p95 (with `sample_count` and `p95_reliable`), active chaos, simulated price. Also the current routing threshold |

## Admin: routing

| Endpoint | Body / params | Purpose |
|---|---|---|
| `GET /admin/routing` | – | Threshold, mode (`adaptive` or `manual`), controller settings, rolling quality, plain-language explanation |
| `PATCH /admin/routing/threshold` | `{"threshold": 0.45, "reason": "..."}` | Pin the threshold (switches to manual mode) |
| `POST /admin/routing/adaptive-mode` | `{"enabled": true}` | Resume or pause the adaptive controller |
| `PUT /admin/routing` | `{"threshold": 0.4}` | Day 1 alias of a manual override |
| `GET /admin/routing/history` | `limit` (≤1000) | Threshold change log from Postgres, chronological |
| `POST /admin/routing/preview` | `{"model":"auto","messages":[...]}` | Classify and route without calling any model |

## Admin: providers, breakers, chaos

| Endpoint | Purpose |
|---|---|
| `GET /admin/providers` | Providers with breaker state, retries, timeouts, capabilities |
| `GET /admin/providers/metrics?hours=` | Live breaker window plus historical per-model metrics |
| `GET /admin/circuit-breakers` | Breaker config and per-model counters, state, last transition |
| `POST /admin/circuit-breakers/{model}/reset` | Force a breaker to CLOSED |
| `POST /admin/chaos` | `{"model": "<id>", "failure_type": "429"\|"503"\|"timeout", "enabled": true, "duration_seconds": 60}`. Requires `GATEWAY_CHAOS_ENABLED=true` |
| `GET /admin/chaos` | `chaos_enabled` and the active rules (with expiry) |
| `DELETE /admin/chaos/{model}` | Clear a rule |

## Admin: analytics (PostgreSQL)

All take `hours` (1–720, default 24). They return `503 analytics_unavailable` without Postgres.

| Endpoint | Returns |
|---|---|
| `GET /admin/analytics/overview` | Request counts, success rate, tier distribution, cost KPIs, latency |
| `GET /admin/analytics/costs` | `actual_cost`, `frontier_baseline_cost`, `savings`, `shadow_eval_cost`, `net_cost`, `net_savings`, `net_savings_pct`, coverage, `pricing: "simulated"` |
| `GET /admin/analytics/latency` | Latency time series and percentiles |
| `GET /admin/analytics/requests` | Paginated history. `page`, `page_size` (≤100), `tier`, `model`, `success`, `fallback`, `sort` (`timestamp`\|`latency_ms`\|`cost`\|`complexity`), `order` |

## Admin: Shadow-Eval

| Endpoint | Purpose |
|---|---|
| `GET /admin/evaluations` | Paginated evaluations. `page`, `page_size`, `model`, `status`, `min_score`, `max_score`, `sort`, `order` |
| `GET /admin/evaluations/summary?hours=` | Evaluation KPIs (mean score, dimension averages, needs-stronger-model rate) |
| `GET /admin/evaluations/queue` | Queue depth, in-flight jobs, retries, dead letters, worker heartbeats, dispatcher counters, `insertion_ms_p95` |
| `GET /admin/evaluations/{request_id}` | One evaluation: scores, reason, judge latency, judge tokens and **simulated judge cost** |
| `GET /admin/shadow-eval/config` | Runtime sampling settings and worker status |
| `PATCH /admin/shadow-eval/config` | `{"enabled": bool, "sample_rate": 0..1, "paused": bool}` (any subset) |

Every evaluation response carries `"label": "AI judge evaluation (not human-verified)"`.

## Admin: live events

`GET /admin/events/stream`: Server-Sent Events backed by the Redis Stream `gateway:events`.

- Event types: `inference_started`, `routing_decision`, `inference_completed`,
  `fallback_triggered`, `circuit_breaker_opened`, `circuit_breaker_closed`,
  `provider_health_changed`, `chaos_injected`, `shadow_eval_queued`, `shadow_eval_completed`,
  `threshold_adjusted`.
- Payloads carry whitelisted scalar fields only, never prompt or answer text.
- Resume with the `Last-Event-ID` header (or `?last_event_id=`). A heartbeat comment is sent every
  `EVENTS_HEARTBEAT_SECONDS`, and at most `EVENTS_MAX_CONNECTIONS` streams can be open at once.
- **Browser access:** native `EventSource` cannot send headers, so the dashboard opens
  `/api/gateway/admin/events/stream` on its own origin. Its server adds `X-Admin-Token` and streams
  the response through. The admin token never appears in a URL or in the browser.
