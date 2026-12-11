# Demo script (3:00)

Use this with [SHOT_LIST.md](SHOT_LIST.md) and [demo_checklist.md](demo_checklist.md). Benchmark numbers
come from run `20261205T083500Z` ([docs/BENCHMARK_REPORT.md](../docs/BENCHMARK_REPORT.md)). If you
re-run the benchmark, update them.

---

**0:00–0:15 · Problem**

> Most LLM apps send every request to one big model. A one-line question costs as much per token as
> a system-design problem. We built a gateway that decides per request, and then checks whether it
> decided right.

**0:15–0:45 · Architecture** *(ARCHITECTURE.md §1 diagram)*

> Any OpenAI SDK points at our gateway. A local classifier scores complexity in about a millisecond.
> Easy requests go to a fast NVIDIA NIM model, hard ones to a frontier model. Redis circuit breakers
> watch every model, and failures fall through to balanced and backup tiers. After the user gets the
> answer, Shadow-Eval has the frontier model grade a sample of the cheap answers, and those grades
> move the routing threshold.

**0:45–1:30 · Intelligent routing** *(terminal + Overview)*

> A simple question, "What is HTTP?" *(run)*. It was served by the fast tier. Here is its complexity
> score against the threshold, and here is its simulated cost and what it saved versus the frontier
> model.
>
> Now a hard one: design a multi-region rate limiter *(run)*. Higher complexity score, so frontier
> serves it. Both requests appear in the live stream, and the Overview shows net cost including
> evaluation. These prices are simulated, not NVIDIA's billing.

**1:30–2:15 · Chaos engineering** *(Settings → Chaos, then Providers)*

> Now we inject a 429 rate limit on the fast model, using the same path a real outage takes
> *(inject, run the loop)*. Every answer still comes back. The headers say fallback: true, served by
> the balanced model. On Providers, the fast model's errors climb and its breaker opens, so the
> following requests skip it straight away. I clear the fault, and after its 30-second recovery
> window the breaker probes and closes on its own.

*(If a request fails live, say so: "that one exhausted the chain, and here is the clean OpenAI-style
error it returned.")*

**2:15–2:40 · Shadow-Eval** *(Evaluations, then Routing)*

> For the demo I set sampling to 100 % so every fast answer is graded. Here are the frontier judge's
> scores, 1 to 5 on five dimensions, with its reason. On Routing, the controller's history: in our
> benchmark run, the first window of fast answers averaged 5.0 and the threshold rose from 0.55 to 0.60,
> sending more traffic to the cheap model. The next window averaged 3.7, below our 4.0 target, so it
> moved back to 0.55.

**2:40–3:00 · Impact** *(BENCHMARK_REPORT.md cost table)*

> Measured on 50 fixed prompts: static routing cost up to 66 % less than sending everything to the frontier
> model, and median latency fell from 10 to 6 seconds. One honest caveat: with a 1,024-token cap, the small
> reasoning model left 13 hard answers empty, versus 4 for the frontier model. Part of that saving is bad
> answers, and Shadow-Eval exists to catch exactly that. Evaluation isn't free. At 50 % sampling, the
> judge ate most of the savings, which brought adaptive routing to 38 %. So production samples
> 10 %, and we always report net cost. The gateway balances cost, judge-estimated quality, latency and
> reliability, and shows its work.

---

Wording rules: say "simulated prices" and "judge-estimated quality". Never say "zero failures" or
"guaranteed". Describe what happened in this run.
