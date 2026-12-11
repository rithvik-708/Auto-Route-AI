# Benchmarks

Reproducible measurements of cost, judge-estimated quality, latency and reliability for three
configurations of the gateway on a fixed 50-prompt dataset. The method is described in
[methodology.md](methodology.md). The latest results are in
[docs/BENCHMARK_REPORT.md](../docs/BENCHMARK_REPORT.md).

| File | Purpose |
|---|---|
| `dataset.jsonl` | 50 prompts, 5 in each of 10 categories, with difficulty labels, evaluation criteria and reference answers where they exist |
| `run_benchmarks.py` | Runs the configurations against a running gateway and writes raw results |
| `analysis.py` | Summary statistics (shared by the runner and the report) |
| `make_report.py` | Builds `docs/BENCHMARK_REPORT.md` from a run directory |
| `results/<UTC timestamp>/` | One directory per run, never overwritten. `results/latest.txt` names the newest run |

Each run directory contains:

| File | Contents |
|---|---|
| `manifest.json` | Arguments, git commit, client platform, models and simulated prices, gateway controller settings at start |
| `baseline.json` | Config A, All-Frontier: every request with model, tokens, cost, latency and answer text, plus a TTFT probe |
| `gateway.json` | Config B, static routing |
| `adaptive.json` | Config C, adaptive routing: plus Shadow-Eval evaluations (with judge cost), threshold history and queue stats |
| `reliability.json` | Controlled 429 and 503 chaos scenarios: per-request log, breaker states, recovery |
| `quality.json` | One judging pass over a common prompt subset from A, B and C |
| `comparison.json` | Net cost and savings of B and C against the measured A, on matched prompts |

## Run

You need a running gateway with an admin token, chaos enabled, Redis, Postgres, and the
**benchmark controller profile**. The production defaults need about 20 evaluations before the
controller acts, which a 50-prompt run cannot provide.

```bash
docker compose up -d redis postgres
cd gateway
# Windows PowerShell: set these with $env:NAME="value"
export GATEWAY_ADMIN_TOKEN=... GATEWAY_API_KEYS=... GATEWAY_CHAOS_ENABLED=true \
       ROUTING_MIN_EVALUATIONS=5 ROUTING_QUALITY_WINDOW=10 ROUTING_ADJUSTMENT_COOLDOWN_SECONDS=30
python -m uvicorn app.main:app_factory --factory --port 8000
```

In another shell:

```bash
pip install -r scripts/requirements.txt     # and gateway/requirements.txt for --config quality
python benchmarks/run_benchmarks.py --base-url http://127.0.0.1:8000 \
    --api-key <client key> --admin-token <admin token>                 # everything (~60-90 min)
python benchmarks/run_benchmarks.py --config all-frontier --limit 10   # one config, 10 prompts
python benchmarks/run_benchmarks.py --config static-routing
python benchmarks/run_benchmarks.py --config adaptive-routing --adaptive-sample-rate 0.5
python benchmarks/run_benchmarks.py --config quality --run-dir benchmarks/results/<run>   # add to a run
python benchmarks/make_report.py                                        # → docs/BENCHMARK_REPORT.md
```

Options: `--dataset`, `--limit`, `--repetitions`, `--concurrency` (1–4), `--rpm` (≤ 40) or
`--interval`, `--output-dir`, `--run-dir`, `--max-tokens`, `--temperature`, `--threshold`,
`--adaptive-sample-rate`, `--ttft-samples`, `--quality-subset`, `--reliability-requests`,
`--chaos-duration`, `--recovery-timeout`. See `--help`.

**Rate limits:** every request this script sends goes through a global start-interval limiter and a
concurrency cap. Judge calls made by the gateway's worker during Config C also count against NIM's
quota (about 40 requests/min on the trial), so keep `--rpm` at or below about 25 while sampling is on.

**Safety:** the runner changes the routing mode and threshold, Shadow-Eval sampling and chaos rules.
It restores the original values after each configuration, also on failure. Do not run it against
a gateway that is serving real users.
