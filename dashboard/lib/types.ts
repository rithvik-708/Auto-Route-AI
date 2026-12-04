// Response shapes of the gateway admin API (see gateway/app/api/*.py).

export type Tier = "fast" | "balanced" | "frontier" | "backup";
export type HealthStatus = "HEALTHY" | "DEGRADED" | "OPEN" | "DISABLED";
export type CircuitState = "CLOSED" | "OPEN" | "HALF_OPEN";

export interface CostSummary {
  window_hours: number;
  requests: {
    total: number;
    successful: number;
    failed: number;
    with_usage: number;
    without_usage: number;
    fallbacks: number;
    streaming: number;
  };
  tokens: { input: number; output: number };
  costs: {
    actual_cost: number;
    frontier_baseline_cost: number;
    savings: number;
    savings_pct: number | null;
    avg_cost_per_request: number | null;
    coverage: "complete" | "partial" | "none";
    basis: string;
    // Net accounting (gateway ≥ Day 3): Net Cost = inference + Shadow-Eval judge cost.
    shadow_eval_cost?: number;
    shadow_evaluations?: number;
    shadow_evaluations_without_cost?: number;
    net_cost?: number;
    net_savings?: number;
    net_savings_pct?: number | null;
    pricing?: "simulated";
  };
}

export interface TierCount {
  tier: string;
  requests: number;
  fallbacks: number;
  failed: number;
}

export interface LatencySummary {
  requests: number;
  gateway_avg_ms: number | null;
  gateway_p50_ms: number | null;
  gateway_p95_ms: number | null;
  provider_avg_ms: number | null;
  provider_p95_ms: number | null;
  gateway_overhead_avg_ms: number | null;
  ttft_p50_ms: number | null;
  ttft_p95_ms: number | null;
  ttft_samples: number;
}

export interface Overview extends CostSummary {
  tiers: TierCount[];
  tier_share: Record<string, number>;
  latency: LatencySummary;
}

export interface LatencyPoint {
  bucket: string;
  requests: number;
  gateway_avg_ms: number | null;
  gateway_p95_ms: number | null;
  provider_avg_ms: number | null;
  ttft_avg_ms: number | null;
}

export interface LatencyResponse {
  window_hours: number;
  summary: LatencySummary;
  bucket_seconds: number;
  series: LatencyPoint[];
}

export interface CostPoint {
  bucket: string;
  requests: number;
  actual_cost: number;
  frontier_baseline_cost: number;
  savings: number;
  fast: number;
  balanced: number;
  frontier: number;
  backup: number;
}

export interface CostsResponse extends CostSummary {
  bucket_seconds: number;
  series: CostPoint[];
}

export interface RequestRow {
  request_id: string;
  timestamp: string | null;
  prompt_snippet: string | null;
  complexity: number | null;
  model: string | null;
  tier: string | null;
  latency_ms: number | null;
  ttft_ms?: number | null;
  input_tokens?: number | null;
  output_tokens?: number | null;
  cost: number | null;
  savings?: number | null;
  usage_available: boolean;
  fallback: boolean;
  status: number | null;
  success: boolean;
  streaming: boolean;
  error_type: string | null;
}

export interface Page<T> {
  page: number;
  page_size: number;
  total: number;
  items: T[];
}

export interface ProviderMetric {
  model: string;
  tier: Tier;
  enabled: boolean;
  status: HealthStatus;
  circuit_state: CircuitState;
  window: {
    seconds: number;
    requests: number;
    errors: number;
    error_rate: number | null;
    http_429: number;
    http_5xx: number;
    timeouts: number;
    p95_latency_ms: number | null;
    p95_reliable: boolean;
    last_failure_ts: number | null;
    last_transition: string | null;
    last_transition_ts: number | null;
  };
  history: {
    requests: number;
    failed: number;
    http_429: number;
    http_5xx: number;
    error_rate: number | null;
    p95_latency_ms: number | null;
    last_success_at: string | null;
    last_failure_at: string | null;
    sparkline: { bucket: string; avg_latency_ms: number | null; requests: number }[];
  } | null;
  chaos: ChaosRule | null;
}

export interface ProviderMetricsResponse {
  window_hours: number;
  history_available: boolean;
  providers: ProviderMetric[];
}

export interface ChaosRule {
  model: string;
  failure_type: "429" | "503" | "timeout";
  enabled: boolean;
  created_at: number;
  expires_at: number;
  remaining_seconds: number;
}

export interface ChaosState {
  chaos_enabled: boolean;
  active: ChaosRule[];
}

export interface Dimensions {
  correctness: number | null;
  completeness: number | null;
  relevance: number | null;
  clarity: number | null;
  instruction_following: number | null;
}

export interface Evaluation {
  id: number;
  request_id: string;
  candidate_model: string;
  candidate_tier: string;
  judge_model: string;
  complexity: number | null;
  overall_score: number | null;
  dimensions: Dimensions;
  reason: string | null;
  needs_stronger_model: boolean | null;
  evaluation_latency_ms: number | null;
  queue_wait_ms: number | null;
  status: "completed" | "failed";
  error_type: string | null;
  attempts: number;
  created_at: string | null;
  prompt_text?: string | null;
  candidate_text?: string | null;
  payloads_stored?: boolean;
}

export interface QueueStats {
  available: boolean;
  queued?: number;
  in_flight?: number;
  retry_scheduled?: number;
  dead_lettered_backlog?: number;
  capacity?: number;
  counters?: Record<string, number>;
  insertion_ms_p95?: number | null;
  worker?: {
    running: boolean;
    concurrency?: number;
    busy?: number;
    paused?: boolean;
    success_rate?: number | null;
    judge_latency_ms?: { count: number; avg: number | null; p50: number | null; p95: number | null };
    queue_wait_ms?: { count: number; avg: number | null; p50: number | null; p95: number | null };
  };
}

export interface EvaluationSummary {
  window_hours: number;
  label: string;
  completed: number;
  failed: number;
  average_score: number | null;
  dimension_averages: Dimensions;
  needs_stronger_model: number;
  avg_evaluation_latency_ms: number | null;
  score_distribution: Record<string, number>;
  by_model: { model: string; evaluations: number; average_score: number | null; failed: number }[];
  bucket_seconds: number;
  trend: ({ bucket: string; evaluations: number; average_score: number | null } & Dimensions)[];
  min_requests_for_estimate: number;
  sufficient_data: boolean;
  queue: QueueStats;
}

export interface RoutingState {
  threshold: number;
  mode: "adaptive" | "manual";
  current_threshold: number;
  initial_threshold: number;
  previous_threshold: number | null;
  quality_target: number;
  rolling_average_score: number | null;
  evaluation_count: number;
  window_size: number;
  min_evaluations: number;
  last_adjustment_reason: string | null;
  last_adjustment_at: string | null;
  last_adjustment_source: string | null;
  cooldown_seconds: number;
  threshold_bounds: [number, number];
  adjustment_step: number;
  increase_margin: number;
  controller_version: string | null;
  explanation: { decision: string; reason: string; effect: string; rule: string };
  label: string;
}

export interface ThresholdChange {
  id: number;
  previous_threshold: number | null;
  new_threshold: number;
  rolling_quality_score: number | null;
  evaluation_count: number;
  adjustment_reason: string;
  source: string;
  controller_version: string;
  created_at: string;
}

export interface ShadowEvalConfig {
  enabled: boolean;
  sample_rate: number;
  paused: boolean;
  eligible_tiers: string[];
  worker_concurrency: number;
  worker_running: boolean;
  queue_capacity: number;
  max_attempts: number;
  store_payloads: boolean;
  retention_days: number;
  judge_model: string | null;
  min_requests_for_estimate: number;
  source: "redis" | "defaults";
}
