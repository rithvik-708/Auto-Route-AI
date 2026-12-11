# Future work

| Idea | Why | Starting point in the code |
|---|---|---|
| **Learned complexity classifier** | The heuristic misjudges some prompts (short tricky debugging questions, long but easy word problems). Judge outcomes are free training labels: which prompts did the fast model fail? | `ComplexityClassifier` protocol in `core/complexity.py`; labels in `shadow_evaluations` |
| **Multi-objective routing** | Optimise cost, quality and latency together, with per-tenant or per-endpoint targets, instead of one global threshold | `core/router.py` is a pure function; add an objective per request |
| **Confidence-aware evaluation** | Spend judge budget where it is informative: requests near the threshold, low classifier confidence, or the judge's own uncertainty. Use multiple judges for disagreement | `shadow_eval/sampler.py` (sampling policy), `judge.py` |
| **Context-sensitive model selection** | Route by task type (code, math, extraction, chat) as well as difficulty, to specialised models | Classifier feature vector is already exposed |
| **Continuous calibration** | Periodically compare judge scores with human ratings on a small sample and correct the bias | `shadow_evaluations` stores per-dimension scores |
| **Queue- and GPU-aware routing** | Use provider queue depth, p95 latency and capacity signals to route around congestion before errors happen | Breakers already track rolling p95 per model |
| **Token-level cost prediction** | Predict output length (including reasoning tokens) before routing, so a "cheap" model that would write 3× the tokens is priced in | Telemetry records tokens per model and category |
| **Per-key budgets and quotas** | Today one NIM credential is shared and limits are per minute. Add daily or monthly spend caps per client key | `client_rate_limit` in `dependencies.py` |
| **Statistically tested controller** | Replace the step + hysteresis heuristic with a sequential test or bandit with explicit error rates | `AdaptationPolicy` protocol in `shadow_eval/adaptation.py` |
