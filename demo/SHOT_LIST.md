# Shot list (3:00)

The narration is in [SCRIPT.md](SCRIPT.md). Every shot uses the deployed system.

| # | Time | Screen | Action | What it proves |
|---|---|---|---|---|
| 1 | 0:00–0:15 | Title card, or the README header with one line of the problem | Narration only | The problem: every request goes to the expensive model |
| 2 | 0:15–0:45 | `docs/ARCHITECTURE.md` §1 diagram (GitHub-rendered Mermaid) | Point at gateway → router → tiers, then Redis breakers, then Shadow-Eval → controller → threshold | The architecture in one picture |
| 3 | 0:45–1:05 | Terminal (right) + dashboard **Overview** with the live request stream (left) | Run the **simple** curl (`What is HTTP?`). Highlight the `x-gateway-tier: fast`, `x-gateway-cost-usd` and `x-gateway-savings-usd` headers, and the new row in the live stream | Cheap model for a cheap question, with measured cost |
| 4 | 1:05–1:20 | Same | Run the **complex** curl (rate-limiter design prompt). Highlight `tier: frontier` and the complexity score versus the threshold | Hard questions still get the frontier model |
| 5 | 1:20–1:30 | Dashboard **Overview** cost panel | Hover the cost and savings KPI. Read the simulated net savings | Savings accounting, including evaluation cost |
| 6 | 1:30–1:45 | Dashboard **Settings → Chaos** | Inject **429** on the Fast model for 60 s | Controlled failure injection |
| 7 | 1:45–2:05 | Terminal + dashboard **Providers** | Run the simple curl 5–6 times (a loop). The Providers card shows errors climbing, then the Fast breaker turns **OPEN**. The headers show `x-gateway-fallback: true` and the balanced model serving | Real retry → breaker → failover path, and the client still gets answers |
| 8 | 2:05–2:15 | Dashboard **Settings → Chaos** | Clear the rule. Say the breaker will half-open after its 30 s recovery window | Recovery is automatic |
| 9 | 2:15–2:30 | Dashboard **Evaluations** | Sample rate already at 1.0 (said on camera). Send two Fast requests. The new evaluation rows appear with a score 1–5, the dimension scores and the judge reason | Asynchronous frontier judging of cheap answers |
| 10 | 2:30–2:40 | Dashboard **Routing** | Show the threshold history chart and the plain-language explanation of the last adjustment. If no adjustment happened live, show the benchmark run's history table from `BENCHMARK_REPORT.md` and say that it is from the benchmark | The feedback loop changes routing |
| 11 | 2:40–3:00 | `docs/BENCHMARK_REPORT.md` cost table and the answer-completeness table | Read the measured net savings %, then the empty-answer counts (the caveat). If the reliability and quality passes have been rerun, show them too | Measured impact, including its limits |

## Commands for shots 3, 4 and 7

Paste these into the terminal in advance. Keys come from the environment.

```bash
G=https://<gateway>
H="Authorization: Bearer $GATEWAY_API_KEY"

# simple
curl -s -D - -o /dev/null $G/v1/chat/completions -H "$H" -H 'content-type: application/json' \
  -d '{"model":"auto","messages":[{"role":"user","content":"What is HTTP?"}],"max_tokens":400}' | grep -i x-gateway

# complex
curl -s -D - -o /dev/null $G/v1/chat/completions -H "$H" -H 'content-type: application/json' \
  -d '{"model":"auto","max_tokens":800,"messages":[{"role":"user","content":"Design a fault-tolerant, horizontally scalable rate limiter for a multi-region API gateway. Compare token bucket and sliding window, explain cross-region consistency with Redis, analyse failure modes and give pseudocode."}]}' | grep -i x-gateway

# chaos loop (shot 7)
for i in 1 2 3 4 5 6; do
  curl -s -D - -o /dev/null $G/v1/chat/completions -H "$H" -H 'content-type: application/json' \
    -d '{"model":"auto","messages":[{"role":"user","content":"Name a primary color."}],"max_tokens":300}' \
    | grep -iE 'x-gateway-(model|fallback)'; echo; done
```
