# Links

Status as of 2026-12-05. Items marked *pending* do not exist yet. Add them only once each one is
publicly reachable (check in a private browser window).

| Item | Link | Status |
|---|---|---|
| GitHub repository | https://github.com/rithvik-708/Auto-Route-AI | Exists. Make sure the submitted branch is pushed and the repo is public if required |
| Live dashboard | *pending* | Deploy to Vercel (`deployment/README.md` §3) |
| Gateway URL | *pending* | Deploy to Render (`deployment/README.md` §2) |
| Demo video | *pending* | Record with `demo/SCRIPT.md` and `demo/SHOT_LIST.md` |
| Architecture diagrams | [`docs/ARCHITECTURE.md`](../docs/ARCHITECTURE.md) | In repo (renders on GitHub) |
| Benchmark report | [`docs/BENCHMARK_REPORT.md`](../docs/BENCHMARK_REPORT.md) | In repo (generated from `benchmarks/results/`) |
| Smoke test report (local) | [`scripts/reports/smoke-20261205T082451Z.md`](../scripts/reports/smoke-20261205T082451Z.md) | In repo. Rerun against the deployment |

## Before submitting

- [ ] The repo contains no credentials. The history was scanned on 2026-12-05 (`docs/SECURITY.md`).
      Re-check after the last commit:
      `git log --all -p | grep -E 'nvapi-[A-Za-z0-9_-]{20,}'` should only show the fake test key.
- [ ] The dashboard URL opens the Basic-auth prompt. Give judges credentials privately if they need access.
- [ ] Don't publish the gateway admin token or client keys. If judges should call the API, create a
      dedicated, rate-limited client key and revoke it after judging.
