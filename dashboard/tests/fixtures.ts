import type {
  Evaluation,
  EvaluationSummary,
  LatencyResponse,
  Overview,
  ProviderMetric,
  RoutingState,
  ShadowEvalConfig,
} from "@/lib/types";

export function provider(over: Partial<ProviderMetric> = {}): ProviderMetric {
  return {
    model: "vendor/fast-model",
    tier: "fast",
    enabled: true,
    status: "HEALTHY",
    circuit_state: "CLOSED",
    window: {
      seconds: 60,
      requests: 12,
      errors: 0,
      error_rate: 0,
      http_429: 0,
      http_5xx: 0,
      timeouts: 0,
      p95_latency_ms: 420,
      p95_reliable: true,
      last_failure_ts: null,
      last_transition: null,
      last_transition_ts: null,
    },
    history: null,
    chaos: null,
    ...over,
  };
}

export const DIMS = { correctness: 4, completeness: 4, relevance: 5, clarity: 4, instruction_following: 4 };

export function evaluation(over: Partial<Evaluation> = {}): Evaluation {
  return {
    id: 1,
    request_id: "req-abcdef123456",
    candidate_model: "vendor/fast-model",
    candidate_tier: "fast",
    judge_model: "nvidia/judge",
    complexity: 0.2,
    overall_score: 4,
    dimensions: DIMS,
    reason: "Accurate and concise.",
    needs_stronger_model: false,
    evaluation_latency_ms: 2100,
    queue_wait_ms: 300,
    status: "completed",
    error_type: null,
    attempts: 1,
    created_at: "2026-12-04T10:00:00Z",
    payloads_stored: false,
    ...over,
  };
}

export function summary(over: Partial<EvaluationSummary> = {}): EvaluationSummary {
  return {
    window_hours: 24,
    label: "AI judge estimate",
    completed: 3,
    failed: 1,
    average_score: 3.67,
    dimension_averages: DIMS,
    needs_stronger_model: 1,
    avg_evaluation_latency_ms: 2000,
    score_distribution: { "1": 0, "2": 0, "3": 1, "4": 2, "5": 0 },
    by_model: [{ model: "vendor/fast-model", evaluations: 4, average_score: 3.67, failed: 1 }],
    bucket_seconds: 3600,
    trend: [],
    min_requests_for_estimate: 20,
    sufficient_data: false,
    queue: { available: true, queued: 2, in_flight: 1, retry_scheduled: 0, counters: { dead_lettered: 0 } },
    ...over,
  };
}

export function routing(over: Partial<RoutingState> = {}): RoutingState {
  return {
    threshold: 0.55,
    mode: "adaptive",
    current_threshold: 0.55,
    initial_threshold: 0.55,
    previous_threshold: null,
    quality_target: 4,
    rolling_average_score: null,
    evaluation_count: 0,
    window_size: 50,
    min_evaluations: 20,
    last_adjustment_reason: null,
    last_adjustment_at: null,
    last_adjustment_source: null,
    cooldown_seconds: 120,
    threshold_bounds: [0.25, 0.85],
    adjustment_step: 0.05,
    increase_margin: 0.3,
    controller_version: "step-hysteresis-v1",
    explanation: {
      decision: "Holding at 0.55",
      reason: "Only 0 of 20 required evaluations collected.",
      effect: "Prompts scoring 0.55 or higher go to the Frontier tier.",
      rule: "Lower by 0.05 when the rolling score is below 4.0.",
    },
    label: "AI judge estimate",
    ...over,
  };
}

export function shadowConfig(over: Partial<ShadowEvalConfig> = {}): ShadowEvalConfig {
  return {
    enabled: true,
    sample_rate: 0.1,
    paused: false,
    eligible_tiers: ["fast"],
    worker_concurrency: 2,
    worker_running: true,
    queue_capacity: 1000,
    max_attempts: 4,
    store_payloads: false,
    retention_days: 30,
    judge_model: "nvidia/judge",
    min_requests_for_estimate: 20,
    source: "defaults",
    ...over,
  };
}

export function overview(total = 10, over: Partial<Overview> = {}): Overview {
  return {
    window_hours: 24,
    requests: { total, successful: total, failed: 0, with_usage: total, without_usage: 0, fallbacks: total ? 1 : 0, streaming: 0 },
    tokens: { input: 1000, output: 2000 },
    costs: {
      actual_cost: 0.0012,
      frontier_baseline_cost: 0.0254,
      savings: 0.0242,
      savings_pct: 95.3,
      avg_cost_per_request: total ? 0.00012 : null,
      coverage: total ? "complete" : "none",
      basis: "provider-reported usage",
      shadow_eval_cost: 0.0037,
      shadow_evaluations: 1,
      shadow_evaluations_without_cost: 0,
      net_cost: 0.0049,
      net_savings: 0.0205,
      net_savings_pct: 80.71,
      pricing: "simulated",
    },
    tiers: total ? [{ tier: "fast", requests: 7, fallbacks: 0, failed: 0 }, { tier: "frontier", requests: 3, fallbacks: 1, failed: 0 }] : [],
    tier_share: {},
    latency: latencySummary(total),
    ...over,
  };
}

export function latencySummary(requests: number) {
  return {
    requests,
    gateway_avg_ms: requests ? 900 : null,
    gateway_p50_ms: requests ? 800 : null,
    gateway_p95_ms: requests ? 2000 : null,
    provider_avg_ms: requests ? 850 : null,
    provider_p95_ms: requests ? 1900 : null,
    gateway_overhead_avg_ms: requests ? 50 : null,
    ttft_p50_ms: null,
    ttft_p95_ms: null,
    ttft_samples: 0,
  };
}

export function latency(requests = 10): LatencyResponse {
  return { window_hours: 24, summary: latencySummary(requests), bucket_seconds: 3600, series: [] };
}
