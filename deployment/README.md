# Deployment

Target: **Render** for the gateway API, the Shadow-Eval worker, PostgreSQL and Key Value (Redis);
**Vercel** for the Next.js dashboard.

```text
 Browser ──HTTPS──▶ Vercel: Next.js dashboard ──server-to-server (X-Admin-Token)──┐
                       (HTTP Basic auth)                                         │
 OpenAI SDK client ──HTTPS (Bearer key)──▶ Render web: llm-gateway (uvicorn) ◀────┘
                                              │   ▲ SSE /admin/events/stream
                       ┌──────────────────────┼───┴──────────────┐
                       ▼                      ▼                  ▼
            Render Key Value (Redis)   Render PostgreSQL   NVIDIA NIM (integrate.api.nvidia.com)
            breakers · threshold ·     telemetry · evals ·        ▲
            eval queue · events        threshold history          │ judge calls
                       ▲                      ▲                   │
                       └──── Render worker: shadow-eval-worker ───┘
                              (python -m app.worker, same image)
```

## Why this layout

| Need | Choice |
|---|---|
| Always-on process for the evaluation consumers and the SSE stream | Paid Render web service and background worker. Free web services sleep when idle; background workers have no free plan. |
| Separate worker | The API runs with `SHADOW_EVAL_WORKER_ENABLED=false`; `shadow-eval-worker` runs the same image with `python -m app.worker`. Both report Redis heartbeats, visible in `/health/ready` → `shadow_eval_workers`. |
| Migrations | `preDeployCommand: alembic upgrade head` runs once per deploy, before the new release takes traffic. Production startup never runs `create_all`. |
| Redis must not lose data | Key Value with `maxmemoryPolicy: noeviction`: the queue, breakers and the threshold are never evicted. |
| Private data stores | Postgres and Key Value accept internal connections only (`ipAllowList: []`). |
| Admin token never in the browser | The dashboard proxies `/api/gateway/*` on its server and adds `X-Admin-Token`; SSE goes through the same proxy. |

One image, one uvicorn process per container. The telemetry sink, event publisher and
Shadow-Eval dispatcher are in-process queues, while all shared state lives in Redis. To scale,
add instances (`numInstances`), not uvicorn workers. Two worker instances are safe: jobs are
consumed through a Redis consumer group, and threshold updates use a Redis lock plus
compare-and-set, so an adjustment is applied once.

## Files

| File | Purpose |
|---|---|
| `deployment/render.yaml` | Blueprint: web, worker, Key Value, Postgres, shared env group |
| `gateway/Dockerfile` | Production image (multi-stage, non-root uid 10001, `$PORT`, health check, graceful shutdown) |
| `gateway/.dockerignore` | Keeps `.env`, tests and caches out of the image |
| `gateway/requirements.lock` | Every transitive runtime dependency pinned (`pip install -r requirements.txt -c requirements.lock`) |
| `dashboard/.env.example` | Dashboard server settings |

The Dockerfile lives next to the code it builds (`gateway/`), and the Blueprint points at it
(`rootDir: gateway`). There is no second copy under `deployment/`, so the two can't drift apart.

## Steps (manual, done once by the account owner)

### 1. Push the repository
Render and Vercel deploy from GitHub. Push this branch to `origin` first. History was scanned for
secrets before pushing (see `docs/SECURITY.md`).

### 2. Render: gateway, worker, Postgres, Key Value
1. Render dashboard → **New → Blueprint** → select the repository → Blueprint path
   `deployment/render.yaml`.
2. Fill in the secrets Render asks for:
   - `NVIDIA_NIM_API_KEY`: your key from build.nvidia.com.
   - `GATEWAY_ADMIN_TOKEN`: generate with
     `python -c "import secrets; print(secrets.token_urlsafe(32))"`.
   - `GATEWAY_API_KEYS`: one or more client keys, comma-separated, generated the same way.
3. Check the instance types and plans shown before applying; Render's prices change.
4. After the first deploy:
   ```bash
   curl https://<your-service>.onrender.com/health
   curl https://<your-service>.onrender.com/health/ready   # redis/postgres ok, shadow_eval_workers.live >= 1
   ```
5. Check `property: connectionString` for `REDIS_URL` in the Render dashboard. It is the
   documented pattern for Render's own Redis guides, but the field reference page only shows
   `host`/`port` explicitly. If the variable is empty, set `REDIS_URL` by hand to the Key Value
   **internal** URL.

Render's own log shows the pre-deploy `alembic upgrade head` output. To inspect the database
version from a Render shell: `alembic current`.

### 3. Vercel: dashboard
1. Vercel → **Add New → Project** → import the repository → **Root Directory** `dashboard`
   (framework auto-detected: Next.js).
2. Environment variables (Production):
   - `GATEWAY_URL` = `https://<your-service>.onrender.com`
   - `GATEWAY_ADMIN_TOKEN` = the same value as on Render
   - `DASHBOARD_BASIC_AUTH` = `user:password` (required: without it the production dashboard
     answers 503)
3. Deploy, open the URL, log in, and confirm the header shows the live-event stream as connected.

Vercel limits how long a function can stream (300 s on Hobby). The event-stream route exports
`maxDuration = 300`. When Vercel ends the stream, the browser reconnects and resumes from
`Last-Event-ID`, so no events are lost.

### 4. Smoke test the deployment
```bash
pip install -r scripts/requirements.txt
python scripts/smoke_test.py --base-url https://<your-service>.onrender.com \
    --api-key <one of GATEWAY_API_KEYS> --admin-token <GATEWAY_ADMIN_TOKEN>
```

## Local production rehearsal (what was verified)

The same image was run locally in production mode against the docker-compose Redis/Postgres:

```bash
cd gateway && docker build -t llm-gateway:day3 .
# migrations from an empty database
docker run --rm --network llm-inference-gateway_default --env-file prod.env llm-gateway:day3 alembic upgrade head
# API (no in-process worker) and a separate worker
docker run -d --name gw-web --network llm-inference-gateway_default --env-file prod.env \
  -e SHADOW_EVAL_WORKER_ENABLED=false -e PORT=8080 -p 18080:8080 llm-gateway:day3
docker run -d --name gw-worker --network llm-inference-gateway_default --env-file prod.env \
  llm-gateway:day3 python -m app.worker
```

The image was verified as follows:
- The container reported healthy and ran as user `gateway`.
- `/v1` returned 401 without a key and 200 with one.
- A real NIM request was sampled and judged by the **separate** worker container. The evaluation row has judge tokens and cost.
- `/admin/analytics/costs` returned net cost including the judge cost.
- With `APP_ENV=production` and missing secrets, startup fails with a message that names the missing settings and never their values.

## Free-tier limitations (and why we don't rely on them)
- A free Render web service sleeps after inactivity. The first request after that waits for a cold start, and open SSE streams drop.
- Free Render Key Value has no persistence, a 25 MB limit and 50 connections. Queued evaluations would be lost on restart.
- Free Render Postgres instances expire, so we don't use them for anything that must persist.
- NVIDIA's NIM trial endpoints are rate-limited (about 40 requests/min per model). `GATEWAY_RATE_LIMIT_PER_MIN=30` per client key keeps one client from exhausting it.
