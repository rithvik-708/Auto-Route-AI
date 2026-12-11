# Deployment guide

The step-by-step click path for Render and Vercel is in [`deployment/README.md`](../deployment/README.md).
This page covers the decisions behind it, the configuration, migrations and how to verify a
deployment.

> **Status (2026-12-05):** the deployment manifests are complete and the production image was
> rehearsed locally (see below). The public deployment has **not** been created yet: it needs the
> repository owner's Render and Vercel accounts and payment details. Live URLs will be added to
> the README and `submission/links.md` once it exists.

## Target layout

| Component | Platform | Why |
|---|---|---|
| Gateway API | Render web service (Docker, paid instance) | Persistent process, long-lived SSE, pre-deploy hook for migrations. Free web services sleep when idle |
| Shadow-Eval worker | Render background worker (same image, `python -m app.worker`) | Persistent consumer. Render has no free worker plan |
| Redis | Render Key Value, `noeviction`, internal only | Holds the queue, breakers and threshold, which must not be evicted |
| PostgreSQL | Render PostgreSQL, internal only | Telemetry, evaluations, threshold history. Free instances expire |
| Dashboard | Vercel (Next.js) | Native Next.js hosting. The server proxy holds the admin token |

The diagram is in [ARCHITECTURE.md §6](ARCHITECTURE.md#6-deployment-architecture). Alternatives
like Upstash or Neon work too: set `REDIS_URL` / `DATABASE_URL`. `postgres://…?sslmode=require`
URLs are converted for asyncpg automatically. Serverless Redis with eviction or idle connection
reaping is a poor fit for the blocking stream consumer.

## Configuration

Every setting is an environment variable. [`gateway/.env.example`](../gateway/.env.example) lists all
of them, grouped. These names differ from the brief's:

| Brief | This project |
|---|---|
| `ADMIN_API_KEY` | `GATEWAY_ADMIN_TOKEN` |
| `CORS_ORIGINS` | `GATEWAY_CORS_ORIGINS` |
| `DASHBOARD_ORIGIN` | not needed: the dashboard calls the gateway server to server |
| `API_BASE_PATH` | fixed at `/v1` (the OpenAI convention) |
| `NEXT_PUBLIC_API_BASE_URL` | `GATEWAY_URL` (server-only on purpose, so the browser never talks to the gateway directly) |

With `APP_ENV=production` the gateway **refuses to start** when `NVIDIA_NIM_API_KEY` is empty,
`GATEWAY_ADMIN_TOKEN` is shorter than 24 characters, `GATEWAY_API_KEYS` is empty, Redis or Postgres
point at localhost, or CORS is `*`. The error names the settings, never their values.

Dashboard (Vercel, server-only): `GATEWAY_URL`, `GATEWAY_ADMIN_TOKEN`, `DASHBOARD_BASIC_AUTH`.
See [`dashboard/.env.example`](../dashboard/.env.example). There are no `NEXT_PUBLIC_*` secrets.

## Process model

- One uvicorn process per container: the telemetry, event and dispatch queues are in-process, and
  all shared state is in Redis. To scale, raise `numInstances`, not uvicorn workers.
- `--timeout-graceful-shutdown 25`: on SIGTERM, in-flight requests and streams get 25 s. The
  lifespan then flushes telemetry and events and closes the httpx, Redis and DB pools.
- Worker shutdown: consumers stop reading, and unacknowledged jobs stay pending in the consumer
  group. Another worker reclaims them with `XAUTOCLAIM` after `SHADOW_EVAL_VISIBILITY_TIMEOUT_SECONDS`,
  so a restart never abandons a job.
- Running two workers is safe: the consumer group splits jobs, and threshold changes go through a
  Redis lock plus CAS.

## Database migrations

Alembic, in `gateway/migrations/`. Production never runs `create_all`.

```bash
cd gateway
alembic upgrade head      # apply (Render runs this as preDeployCommand on every deploy)
alembic current           # show the applied revision
alembic history           # 0001 baseline schema → 0002 judge cost columns
```

| Revision | Change |
|---|---|
| `0001_baseline_schema` | Creates `inference_requests`, `shadow_evaluations`, `routing_threshold_history` and their indexes |
| `0002_judge_cost_columns` | Adds the nullable `judge_input_tokens`, `judge_output_tokens` and `judge_cost` columns (additive, no data rewrite) |

**Existing Day 1/2 database** (tables created by `create_all`, no `alembic_version` table): run
`alembic stamp 0001` once to mark the baseline as applied, then `alembic upgrade head` to add the
0002 columns. A new production database just runs `upgrade head`.

Rules: migrations are additive (no drops or renames of live columns) and run once per deploy before
the new release takes traffic. `tests/test_migrations.py` checks that `upgrade head` from empty
produces exactly the ORM schema.

**Connection budget**: the API holds `DB_POOL_SIZE 5 + DB_MAX_OVERFLOW 5` per instance, the worker
`3 + 2`, and migrations 1, for at most 16 connections. Keep the sum × instances below the database
plan's limit.

## Verify a deployment

```bash
curl https://<gateway>/health                 # {"status":"ok"}
curl https://<gateway>/health/ready           # redis/postgres ok, shadow_eval_workers.live ≥ 1
pip install -r scripts/requirements.txt
python scripts/smoke_test.py --base-url https://<gateway> --api-key <client key> --admin-token <admin token>
```

The smoke test runs 20 checks (health, readiness, Redis, Postgres, providers, simple and complex
routing, non-streaming and streaming, metadata, telemetry persistence, Shadow-Eval job and judge
completion, threshold update, breakers, chaos and real fallback, analytics endpoints, SSE, error
handling). It writes JSON and Markdown reports to `scripts/reports/` and exits non-zero only for a
critical failure. It restores every setting it changes.

## What was verified locally (2026-12-05)

- **Production image** (`docker build`): migrations from an empty database, the API and a
  **separate** worker container, `/v1` returning 401 without a key and 200 with one, a real NIM
  request judged by the worker container, and production startup refusing missing secrets. Details
  are in `deployment/README.md`.
- **Smoke test** against a local gateway (Redis and Postgres via docker compose, real NIM): **20/20
  PASS**. Report: [`scripts/reports/smoke-20261205T082451Z.md`](../scripts/reports/smoke-20261205T082451Z.md).
- **Backend**: 282 tests pass (`REQUIRE_SERVICES=1`, real Redis and Postgres). Ruff check and format
  are clean.
- **Dashboard**: `lint`, `typecheck`, 47 tests and `next build` all pass.

## Rollback

Render keeps previous deploys, so use **Rollback** in the service's Events tab. Migrations are
additive, so the previous image runs against the newer schema. Do not downgrade the database for a
code rollback.

## Free-tier constraints

- A free Render web service sleeps after inactivity. The cold start drops SSE streams, and a
  sleeping worker stalls Shadow-Eval.
- Free Render Key Value has no persistence, so queued evaluations are lost on restart.
- Free Render Postgres instances expire.
- The NVIDIA NIM trial is rate limited (about 40 requests/min). `GATEWAY_RATE_LIMIT_PER_MIN=30` per
  client key keeps one client from exhausting it.
- Vercel caps streaming function duration (300 s on Hobby). The SSE route reconnects and resumes from
  `Last-Event-ID`.
