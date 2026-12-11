# Security

This covers the gateway's security controls and the Day 3 security review. No intrusive scans were
run against third-party infrastructure.

## Threat model in one paragraph

The gateway holds one NVIDIA NIM credential that every request spends. The main risks are:
anonymous use of that quota, someone operating the admin surface (chaos, threshold, sampling), leaks
of user prompts through logs, events or the database, prompt injection into the judge, and
credential leaks through the repository or the browser.

## Controls

| Area | Control | Where |
|---|---|---|
| Client auth | `Authorization: Bearer <key>` on `/v1/*`, checked against `GATEWAY_API_KEYS` with constant-time compare. Production refuses to start without keys | `dependencies.py`, `config.py` |
| Admin auth | `X-Admin-Token`, constant-time compare. Admin is disabled (503) when unset. Production requires a token of 24+ characters | `dependencies.py` |
| Chaos | Requires admin auth **and** `GATEWAY_CHAOS_ENABLED=true`. Rules have a TTL capped by `GATEWAY_CHAOS_MAX_DURATION_SECONDS` | `api/admin.py`, `resilience/chaos.py` |
| Rate limiting | Per client key (else IP) per minute on `/v1` (`GATEWAY_RATE_LIMIT_PER_MIN`), and on mutating admin routes (`GATEWAY_ADMIN_RATE_LIMIT_PER_MIN`). Redis counters | `dependencies.py` |
| Body size | `MAX_REQUEST_BODY_BYTES` (default 1 MiB), enforced in ASGI middleware before parsing, including chunked bodies → 413 | `middleware/body_limit.py` |
| Input validation | Pydantic models for every body. Unknown admin fields are rejected (`extra="forbid"`). Bounded query parameters | `schemas/` |
| Error handling | Global handlers return OpenAI-style errors. Unexpected exceptions become a generic 500 with the request ID, never a stack trace | `main.py` |
| CORS | Off by default (the dashboard calls from its server). Production rejects `*` | `config.py` |
| Secrets in config | `SecretStr`. Startup errors name the missing settings, never their values. `/health*` exposes no configuration values | `config.py`, `api/health.py` |
| Logging | JSON logs with request ID, model, tier, latency and error codes. No prompts, answers, API keys or `Authorization` headers. Upstream error bodies are sanitised and truncated | `logging_config.py`, `providers/nvidia.py` |
| Telemetry | Prompts are not stored. `TELEMETRY_STORE_PROMPT_SNIPPET` (development only) stores a 120-character sanitised snippet | `services/telemetry.py` |
| Shadow-Eval payloads | Prompt and answer text live only in the Redis job (truncated). They are persisted only with `SHADOW_EVAL_STORE_PAYLOADS=true`, and rows are purged after `SHADOW_EVAL_RETENTION_DAYS` | `shadow_eval/` |
| Judge prompt injection | Untrusted text is wrapped in nonce-delimited blocks, and the system prompt forbids following embedded instructions. Output must validate against a strict schema. Malformed output gets one repair re-ask and is then rejected | `shadow_eval/rubric.py`, `judge.py` |
| SQL injection | SQLAlchemy ORM and bound parameters only. The only raw SQL is `SELECT 1` and the Alembic version read | `db/` |
| Events / SSE | Event payloads are whitelisted scalar fields per event type (no text). The stream requires the admin token | `services/event_publisher.py`, `api/events.py` |
| SSE in the browser | The dashboard's same-origin server proxy adds the admin token server-side. The browser never sees it, and it never appears in a URL. Only `admin/*` and `health/*` paths are forwarded. Non-GET requests must be same-origin (CSRF) | `dashboard/app/api/gateway/[...path]/route.ts` |
| Dashboard access | HTTP Basic auth on every route (`DASHBOARD_BASIC_AUTH`). A production build without it answers 503 (fails closed) | `dashboard/proxy.ts` |
| Container | Non-root user (uid 10001), no secrets in the image (`.dockerignore` excludes `.env`), pinned dependencies (`requirements.lock`) | `gateway/Dockerfile` |
| Data stores | Render Postgres and Key Value accept internal connections only (`ipAllowList: []`). Redis uses `noeviction` | `deployment/render.yaml` |

## Day 3 review results (2026-12-05)

| Check | Result |
|---|---|
| Secrets in git history | `git log --all -p` searched for NVIDIA (`nvapi-…`), OpenAI-style, AWS keys and private-key headers. The only hits are the fake test value `nvapi-test-key-should-never-leak` used by the tests to assert redaction. No `.env` file was ever committed (`.gitignore` covers `.env` and `.env.*`) |
| Python dependencies | `pip-audit -r gateway/requirements.lock --no-deps --disable-pip`: no known vulnerabilities |
| Dashboard dependencies | `npm audit --omit=dev`: 0 vulnerabilities |
| Admin endpoints | All `/admin/*` routers depend on `require_admin`. The smoke test verifies a wrong token → 401 |
| `/v1` without a key | 401 (smoke test check 20) |
| Oversized body | 413 (smoke test check 20) |
| Error responses | The smoke test asserts that no `Traceback` text appears in error bodies |
| Secret redaction | `tests/test_hardening.py` asserts that the NIM key, admin token and client keys never appear in logs or error responses |

## Known gaps and residual risks

- **Single shared NIM credential.** Gateway keys stop anonymous use, but any client key can spend the
  whole quota up to its rate limit. There are no per-key budgets.
- **Static keys.** Client keys and the admin token are static environment values with no rotation
  endpoint. Rotate them by changing the environment variable and redeploying.
- **Basic auth on the dashboard** suits a single-operator demo. It is not a user system (no roles, no
  lockout). Put a real identity provider in front for multi-user use.
- **Judge robustness.** The nonce fence and strict schema reduce prompt-injection risk but cannot
  remove it. Judge scores should not drive anything security-relevant.
- **Rate limiting is per instance clock + Redis minute bucket.** It is approximate at minute
  boundaries, and a client can burst up to 2× the limit across a boundary.

## Reporting

This is a hackathon project. Report issues privately to the repository owner instead of opening a
public issue with exploit details.
