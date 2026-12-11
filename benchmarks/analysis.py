"""Summary statistics shared by ``run_benchmarks.py`` and ``make_report.py``.

Every number here is derived from raw per-request records. Nothing is estimated: a request
without provider-reported usage contributes no cost, and is counted in ``usage_missing``.
"""

from __future__ import annotations

import math
import statistics
from collections import Counter
from typing import Any

# Percentiles need enough samples to mean anything. Below these counts the value is reported
# as null with the sample count, never extrapolated.
MIN_SAMPLES_P95 = 20
MIN_SAMPLES_P99 = 100


def percentile(values: list[float], pct: float) -> float | None:
    """Nearest-rank percentile (no interpolation): always an observed value."""
    if not values:
        return None
    ordered = sorted(values)
    rank = max(1, math.ceil(pct / 100 * len(ordered)))
    return round(ordered[rank - 1], 2)


def latency_stats(values: list[float]) -> dict[str, Any]:
    n = len(values)
    if n == 0:
        return {"n": 0, "mean": None, "median": None, "p50": None, "p95": None, "p99": None}
    return {
        "n": n,
        "mean": round(statistics.fmean(values), 2),
        "median": round(statistics.median(values), 2),
        "p50": percentile(values, 50),
        "p95": percentile(values, 95) if n >= MIN_SAMPLES_P95 else None,
        "p99": percentile(values, 99) if n >= MIN_SAMPLES_P99 else None,
        "min": round(min(values), 2),
        "max": round(max(values), 2),
    }


def _sum(values: list[float | None]) -> float:
    return round(sum(v for v in values if v is not None), 8)


def summarize_requests(
    records: list[dict[str, Any]], evaluations: list[dict[str, Any]] | None = None
) -> dict[str, Any]:
    """Cost, latency and routing summary for one configuration's measured requests."""
    ok = [r for r in records if r.get("success")]
    priced = [r for r in ok if r.get("cost_usd") is not None and r.get("frontier_baseline_usd") is not None]
    inference_cost = _sum([r["cost_usd"] for r in priced])
    baseline_cost = _sum([r["frontier_baseline_usd"] for r in priced])
    evals = evaluations or []
    completed_evals = [e for e in evals if e.get("status") == "completed"]
    eval_cost = _sum([e.get("judge_cost") for e in evals])
    eval_cost_missing = sum(1 for e in completed_evals if e.get("judge_cost") is None)
    net_cost = round(inference_cost + eval_cost, 8)
    net_savings = round(baseline_cost - net_cost, 8)
    tiers = Counter(r.get("tier") or "error" for r in records)
    models = Counter(r.get("model") or "error" for r in records)
    statuses = Counter(str(r.get("http_status")) for r in records)
    e2e = [r["latency_ms"] for r in ok if r.get("latency_ms") is not None]
    overhead = [r["overhead_ms"] for r in ok if r.get("overhead_ms") is not None]
    provider = [r["provider_latency_ms"] for r in ok if r.get("provider_latency_ms") is not None]
    classifier = [r["classifier_ms"] for r in ok if r.get("classifier_ms") is not None]
    routing = [r["routing_ms"] for r in ok if r.get("routing_ms") is not None]
    by_tier: dict[str, Any] = {}
    for tier in sorted({r.get("tier") for r in ok if r.get("tier")}):
        vals = [r["latency_ms"] for r in ok if r.get("tier") == tier]
        by_tier[tier] = latency_stats(vals)
    return {
        "requests": len(records),
        "succeeded": len(ok),
        "failed": len(records) - len(ok),
        "success_rate": round(len(ok) / len(records), 4) if records else None,
        "http_statuses": dict(statuses),
        "fallbacks": sum(1 for r in ok if r.get("fallback")),
        "tier_distribution": dict(tiers),
        "model_distribution": dict(models),
        "tokens": {
            "input": sum(r.get("input_tokens") or 0 for r in priced),
            "output": sum(r.get("output_tokens") or 0 for r in priced),
        },
        "cost": {
            "label": "SIMULATED prices (USD per 1M tokens), not NVIDIA billing rates",
            "priced_requests": len(priced),
            "usage_missing": len(ok) - len(priced),
            "inference_cost_usd": inference_cost,
            "shadow_eval_cost_usd": eval_cost,
            "shadow_eval_cost_missing": eval_cost_missing,
            "net_cost_usd": net_cost,
            "all_frontier_counterfactual_usd": baseline_cost,
            "net_savings_usd": net_savings,
            "net_savings_pct": round(net_savings / baseline_cost * 100, 2) if baseline_cost else None,
        },
        "latency_ms": {
            "end_to_end": latency_stats(e2e),
            "provider": latency_stats(provider),
            "gateway_overhead": latency_stats(overhead),
            "classifier": latency_stats(classifier),
            "routing": latency_stats(routing),
            "end_to_end_by_tier": by_tier,
        },
        "evaluations": summarize_evaluations(evals) if evaluations is not None else None,
    }


def summarize_evaluations(evals: list[dict[str, Any]]) -> dict[str, Any]:
    done = [e for e in evals if e.get("status") == "completed" and e.get("overall_score") is not None]
    scores = [e["overall_score"] for e in done]
    return {
        "label": "AI judge estimate (not human-verified)",
        "count": len(evals),
        "completed": len(done),
        "failed": len(evals) - len(done),
        "mean_score": round(statistics.fmean(scores), 3) if scores else None,
        "judge_latency_ms": latency_stats([e["evaluation_latency_ms"] for e in done if e.get("evaluation_latency_ms")]),
        "needs_stronger_model": sum(1 for e in done if e.get("needs_stronger_model")),
    }


def compare_costs(baseline: dict[str, Any] | None, others: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """Net savings of each configuration against the *measured* all-frontier run.

    Only prompts priced in both runs are compared, so a failed request on either side
    cannot make a configuration look cheaper.
    """
    if not baseline:
        return {}
    base_by_key = {
        (r["prompt_id"], r.get("repetition", 0)): r
        for r in baseline["requests"]
        if r.get("success") and r.get("cost_usd") is not None
    }
    out: dict[str, Any] = {}
    for name, data in others.items():
        rows = [
            r
            for r in data["requests"]
            if r.get("success")
            and r.get("cost_usd") is not None
            and (r["prompt_id"], r.get("repetition", 0)) in base_by_key
        ]
        keys = {(r["prompt_id"], r.get("repetition", 0)) for r in rows}
        base_cost = _sum([base_by_key[k]["cost_usd"] for k in keys])
        inf_cost = _sum([r["cost_usd"] for r in rows])
        rids = {r["request_id"] for r in rows}
        eval_cost = _sum([e.get("judge_cost") for e in data.get("evaluations") or [] if e.get("request_id") in rids])
        net = round(inf_cost + eval_cost, 8)
        out[name] = {
            "matched_prompts": len(keys),
            "measured_all_frontier_cost_usd": base_cost,
            "inference_cost_usd": inf_cost,
            "shadow_eval_cost_usd": eval_cost,
            "net_cost_usd": net,
            "net_savings_usd": round(base_cost - net, 8),
            "net_savings_pct": round((base_cost - net) / base_cost * 100, 2) if base_cost else None,
        }
    return out


def summarize_quality(items: list[dict[str, Any]]) -> dict[str, Any]:
    by_config: dict[str, list[dict[str, Any]]] = {}
    for it in items:
        by_config.setdefault(it["config"], []).append(it)
    dims = ("correctness", "completeness", "relevance", "clarity", "instruction_following")
    out: dict[str, Any] = {"label": "Judge-estimated quality (LLM-as-a-judge, not human-verified)"}
    for cfg, rows in by_config.items():
        done = [r for r in rows if r.get("verdict")]
        entry: dict[str, Any] = {"judged": len(done), "failed": len(rows) - len(done)}
        if done:
            entry["mean_score"] = round(statistics.fmean(r["verdict"]["score"] for r in done), 3)
            entry["dimensions"] = {
                d: round(statistics.fmean(r["verdict"]["dimensions"][d] for r in done), 3) for d in dims
            }
            entry["score_distribution"] = dict(sorted(Counter(r["verdict"]["score"] for r in done).items()))
            entry["needs_stronger_model"] = sum(1 for r in done if r["verdict"].get("needs_stronger_model"))
            entry["judge_latency_ms"] = latency_stats(
                [r["judge_latency_ms"] for r in done if r.get("judge_latency_ms")]
            )
            entry["judge_cost_usd"] = _sum([r.get("judge_cost") for r in done])
        out[cfg] = entry
    return out
