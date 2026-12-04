// Live event types (mirrors gateway/app/services/event_publisher.py) and a bounded buffer.

import { API_BASE } from "./api";

export const EVENT_STREAM_URL = `${API_BASE}/admin/events/stream`;
export const MAX_LIVE_EVENTS = 500;

export const EVENT_TYPES = [
  "inference_started",
  "inference_completed",
  "routing_decision",
  "fallback_triggered",
  "circuit_breaker_opened",
  "circuit_breaker_closed",
  "shadow_eval_queued",
  "shadow_eval_completed",
  "threshold_adjusted",
  "chaos_injected",
  "provider_health_changed",
] as const;

export type EventType = (typeof EVENT_TYPES)[number];

export interface LiveEvent {
  id: string; // Redis stream ID (also the SSE id)
  event: EventType;
  timestamp: string;
  receivedAt: number;
  [key: string]: unknown;
}

export interface InferenceCompletedEvent extends LiveEvent {
  event: "inference_completed";
  request_id: string;
  model: string | null;
  tier: string | null;
  complexity: number | null;
  latency_ms: number | null;
  ttft_ms: number | null;
  input_tokens: number | null;
  output_tokens: number | null;
  cost: number | null;
  baseline_cost: number | null;
  savings: number | null;
  usage_available: boolean;
  fallback: boolean;
  status: number | null;
  success: boolean;
  streaming: boolean;
  error_type: string | null;
  prompt_snippet?: string | null;
}

export function parseEvent(id: string, data: string, now = Date.now()): LiveEvent | null {
  try {
    const payload = JSON.parse(data) as Record<string, unknown>;
    if (typeof payload.event !== "string" || !(EVENT_TYPES as readonly string[]).includes(payload.event)) return null;
    return { ...payload, id, receivedAt: now } as LiveEvent;
  } catch {
    return null;
  }
}

/** Prepend newest events, keep at most ``limit`` (browser memory stays bounded). */
export function pushBounded<T>(list: T[], items: T[], limit = MAX_LIVE_EVENTS): T[] {
  const next = [...[...items].reverse(), ...list];
  return next.length > limit ? next.slice(0, limit) : next;
}

/** Which cached queries an event makes stale (instead of polling every second). */
export function queriesAffectedBy(event: EventType): string[] {
  switch (event) {
    case "inference_completed":
      return ["overview", "latency", "costs", "requests", "providers"];
    case "fallback_triggered":
    case "circuit_breaker_opened":
    case "circuit_breaker_closed":
    case "provider_health_changed":
    case "chaos_injected":
      return ["providers", "chaos"];
    case "shadow_eval_queued":
      return ["eval-queue"];
    case "shadow_eval_completed":
      return ["evaluations", "eval-summary", "eval-queue", "routing"];
    case "threshold_adjusted":
      return ["routing", "routing-history"];
    default:
      return [];
  }
}
