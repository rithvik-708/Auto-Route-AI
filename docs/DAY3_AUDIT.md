# Day 3 audit

Date: 2026-12-05. Branch: `day3-deploy`. Scope: the whole repository (gateway, worker, migrations,
dashboard, scripts, deployment manifests), checked by running every test suite and exercising the
system end to end against real NVIDIA NIM endpoints with local Redis and PostgreSQL.

## 1. Existing system status

| Area | State at audit start | Evidence |
|---|---|---|
| Backend tests | **280 passed** (real Redis and Postgres, `REQUIRE_SERVICES=1`) | `pytest -q` in 77 s |
| Backend lint | `ruff format`: 1 file unformatted. `ruff check`: 16 errors, all in the uncommitted `scripts/smoke_test.py` | `ruff check app tests ../scripts` |
| Dashboard | `eslint` clean, `tsc --noEmit` clean, **47 tests passed**, `next build` succeeded | `npm run lint/typecheck/test/build` |
| Python dependencies | No known vulnerabilities | `pip-audit -r requirements.lock --no-deps --disable-pip` |
| Dashboard dependencies | 0 vulnerabilities | `npm audit --omit=dev` |
| Secrets in git history | None. Only the fake test key `nvapi-test-key-should-never-leak` | `git log --all -p` pattern scan |
| Migrations | Alembic `0001` → `0002` at head on the local database | `alembic current` / `history` |
| Production image | Built and rehearsed earlier on this branch (web + separate worker) | `deployment/README.md` |
| Day 1 features | Routing, failover, breakers, chaos, telemetry: working | Smoke test checks 5–11, 15–17 |
| Day 2 features | Shadow-Eval, adaptive controller, SSE, dashboard: working | Smoke test checks 12–14, 18–19 |
| End-to-end | **20/20 smoke checks PASS** against a local gateway with real NIM | `scripts/reports/smoke-20261205T082451Z.md` |

The architecture was sound. No Day 1 or Day 2 module needed rewriting.

## 2. Issues found

| # | Severity | Issue | Category | Resolution |
|---|---|---|---|---|
| 1 | High (submission) | No reproducible benchmark existed. `scripts/benchmark.py` only times gateway overhead, with no cost, quality or reliability comparison | Missing deliverable | Added `benchmarks/` (dataset, runner, analysis, report generator). Configs A, B and C ran. Reliability and quality were stopped by low memory |
| 2 | High (benchmark correctness) | `GET /admin/evaluations/{id}` did not return judge tokens or cost, even though they are stored. Shadow-Eval cost could only be read as a time-window aggregate, so a benchmark could not attribute it to its own requests | API contract / cost calculation | Endpoint now returns `judge_input_tokens`, `judge_output_tokens`, `judge_cost`. New test `test_evaluation_detail_reports_judge_cost` |
| 3 | Medium | `scripts/smoke_test.py` was uncommitted and failed lint (unused import, unused variable, long lines) | Code quality | Fixed. Ruff is clean |
| 4 | Medium | `deployment/README.md` told users to `pip install -r scripts/requirements.txt`, which did not exist | Deployment blocker (docs) | Added `scripts/requirements.txt` (pinned `httpx`, `openai`) |
| 5 | Medium | `deployment/README.md` cited `docs/SECURITY.md`, which did not exist. No `docs/` at all | Missing docs | Added `docs/` (architecture, API, deployment, security, benchmark report, this audit) |
| 6 | Medium | README was stale: "No Alembic migrations yet", "133 tests", and savings defined without the Shadow-Eval cost | Documentation correctness | README rewritten to the submission structure. Net cost = inference + judge cost |
| 7 | Low | Migration `0001` creates tables unconditionally, so a database created by Day 1/2 `create_all` cannot run `upgrade head` directly | Migration procedure | Documented `alembic stamp 0001` → `upgrade head` for such databases. New deployments are unaffected |
| 8 | Info | With production controller defaults (20 new evaluations at 10 % sampling ≈ 200 Fast requests, 120 s cooldown) the adaptive controller cannot act within a short demo or a 50-prompt benchmark | Demo / benchmark design | Not a bug: the defaults resist noise. The benchmark uses a disclosed smaller window. The demo script raises the sample rate from the dashboard |
| 9 | Info | The sampler skips Fast answers whose visible `content` is empty. The NIM reasoning models can spend a small `max_tokens` entirely on hidden reasoning (counter `skipped_empty_response`) | Quality metrics | Correct behaviour (nothing to judge). Documented: use `max_tokens` ≥ 300. The benchmark used 1024, and even that left 4–14 of 50 answers empty per configuration (see the benchmark report), so rerun with a larger budget |
| 10 | Info | The heuristic classifier disagrees with human difficulty labels on some prompts. For example a short "why does this print [1, 2]" debugging question scores 0.62 (frontier), while long multi-step word problems score about 0.01 (fast) | Routing quality | A known limitation of a keyword heuristic, measured in the benchmark and not tuned to it. This is what the Shadow-Eval feedback loop is for. A learned classifier is future work |
| 11 | Info | `pip-audit` in its default mode fails on Windows: it tries to build `uvloop`, a Linux-only dependency | Tooling | Audit the pinned lock with `--no-deps --disable-pip` |
| 13 | Medium | The Shadow-Eval dispatcher loop caught only Redis and OS errors. Any other exception while building or enqueuing a job ended the background task, and sampling stopped silently for the life of the process. Inference was unaffected, but evaluations and adaptation stopped | Resilience | The loop now counts and logs any exception (type only, no content) and keeps running. New test `test_shadow_eval_failures_never_reach_the_client` covers a Redis failure and an unexpected error, checks that requests still succeed, and checks that the next candidate is still evaluated |
| 12 | Info | During a 6-request reliability pilot (not part of the recorded run; raw data not kept) the balanced model returned a **real** NIM 429 while the Fast model had injected chaos. The chain fell through to the backup model and the request succeeded | Reliability | Expected, and recorded as measured. Shows why the chain has three tiers |

No incorrect cost formula was found: costs come only from provider-reported usage, `null` when
it is unknown, and net cost includes the judge cost (`/admin/analytics/costs`). No hardcoded
dashboard metrics were found: panels show "unavailable" states when the API fails
(`dashboard/tests`).

## 3. Deployment blockers

| Blocker | Status |
|---|---|
| Missing env documentation | None: `gateway/.env.example` and `dashboard/.env.example` are complete. Production startup validates the critical ones |
| Migrations at deploy time | Resolved: Render `preDeployCommand: alembic upgrade head` |
| Worker as a separate process | Resolved: `python -m app.worker` with heartbeats |
| Redis eviction | Resolved: Key Value `noeviction` |
| Admin token in the browser | Resolved: server-side dashboard proxy |
| **Accounts, payment, secrets** | **Open.** Creating the Render Blueprint and the Vercel project needs the repository owner's accounts, payment details for the paid Render instances, and the real NIM key. This can't be done from the codebase. The steps are in `deployment/README.md` |

## 4. Deployment architecture

Render (web + worker + Key Value + PostgreSQL) for the gateway, Vercel for the dashboard. The
reasoning (persistent workers, SSE, no eviction, internal-only data stores) is in
[DEPLOYMENT.md](DEPLOYMENT.md), and the diagram in
[ARCHITECTURE.md §6](ARCHITECTURE.md#6-deployment-architecture).

## 5. Final validation checklist

Legend: ✅ verified on this branch · 🟡 verified locally, pending on the public deployment · ⬜ not done (needs the owner)

**Deployment**

| Item | Status | Evidence |
|---|---|---|
| Backend deployed | ⬜ | Needs a Render account |
| Frontend deployed | ⬜ | Needs a Vercel account |
| Redis reachable | 🟡 | Smoke test check 3 (local) |
| PostgreSQL reachable | 🟡 | Smoke test check 4 (local) |
| Background worker running | 🟡 | `/health/ready` `shadow_eval_workers.live = 1`. The separate worker container was rehearsed |
| Migrations applied | 🟡 | `alembic current` = `0002 (head)` locally |
| Public URLs work | ⬜ | – |
| Production env configured | 🟡 | `render.yaml` env group. Production startup validation was tested |

**Backend** (smoke test, local, real NIM)

| Item | Status |
|---|---|
| OpenAI-compatible API, non-streaming, streaming | ✅ checks 6, 8, 9 |
| Complexity router (simple → fast, complex → frontier) | ✅ checks 6, 7 |
| Circuit breakers, chaos injection, automatic fallback | ✅ checks 15–17 (the benchmark reliability scenarios did not complete) |
| Health endpoints | ✅ checks 1–5 |

**Shadow-Eval**

| Item | Status |
|---|---|
| Sampling, queue, frontier judge | ✅ checks 12–13. Benchmark Config C |
| Scores persist to PostgreSQL | ✅ check 13 (read back via API) |
| Adaptive controller, threshold history persists | ✅ benchmark Config C (`adaptive.json → threshold_history`), `tests/test_adaptation.py` |
| Shadow-Eval failure does not break inference | ✅ `test_shadow_eval_failures_never_reach_the_client`, `test_response_is_returned_without_waiting_for_judge` |

**Frontend**

| Item | Status |
|---|---|
| All six pages build and render, SSE reconnect, no fake metrics | ✅ `next build`, 47 component/hook tests (including reconnect and unavailable states) |
| Pages verified in a browser against a live gateway | 🟡 Done during Day 2. Re-check on the deployment |

**Benchmarking** (run `20261205T083500Z`)

| Item | Status |
|---|---|
| All-Frontier baseline recorded | ✅ 50/50 succeeded |
| Static-routing benchmark recorded | ✅ 50/50, net savings 65.8 % (simulated prices) |
| Adaptive-routing benchmark recorded | ✅ 50/50, net savings 37.5 % including judge cost. Threshold 0.55 → 0.60 → 0.55 |
| Answer completeness | ⚠ With `max_tokens` 1024: empty visible answers A 4, B 13, C 14 (of 50). The savings are an upper bound on useful savings. Rerun with a larger budget |
| Net evaluation costs calculated | ✅ per request, from `/admin/evaluations/{id}` |
| Latency percentiles recorded | ✅ p50 and p95 (n = 50). p99 withheld (n < 100) |
| Quality comparison (common subset, A vs B vs C) | ⬜ not completed: the local machine ran out of memory and the background run was stopped |
| Reliability experiment recorded | ⬜ not completed in the run (same cause). Failover under chaos was verified by smoke test check 17 |

**Documentation, submission**: see [BENCHMARK_REPORT.md](BENCHMARK_REPORT.md), the
README, `demo/` and `submission/`. The demo recording, the live URLs and the Devpost form itself
are ⬜ and need the owner.
