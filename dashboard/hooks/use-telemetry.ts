"use client";

import { keepPreviousData, useMutation, useQuery, useQueryClient } from "@tanstack/react-query";

import { api } from "@/lib/api";
import type {
  ChaosState,
  CostsResponse,
  Evaluation,
  EvaluationSummary,
  LatencyResponse,
  Overview,
  Page,
  QueueStats,
  RequestRow,
  RoutingState,
  ShadowEvalConfig,
  ThresholdChange,
} from "@/lib/types";

export interface RequestFilters {
  hours: number;
  page: number;
  page_size: number;
  tier?: string;
  model?: string;
  success?: boolean;
  fallback?: boolean;
  sort: "timestamp" | "latency_ms" | "cost" | "complexity";
  order: "asc" | "desc";
}

export interface EvaluationFilters {
  page: number;
  page_size: number;
  model?: string;
  status?: "completed" | "failed";
  min_score?: number;
  sort: "created_at" | "overall_score" | "evaluation_latency_ms";
  order: "asc" | "desc";
}

export const useOverview = (hours: number) =>
  useQuery({
    queryKey: ["overview", hours],
    queryFn: ({ signal }) => api.get<Overview>("admin/analytics/overview", { hours }, signal),
  });

export const useCosts = (hours: number) =>
  useQuery({
    queryKey: ["costs", hours],
    queryFn: ({ signal }) => api.get<CostsResponse>("admin/analytics/costs", { hours }, signal),
  });

export const useLatency = (hours: number) =>
  useQuery({
    queryKey: ["latency", hours],
    queryFn: ({ signal }) => api.get<LatencyResponse>("admin/analytics/latency", { hours }, signal),
  });

export const useRequests = (f: RequestFilters) =>
  useQuery({
    queryKey: ["requests", f],
    queryFn: ({ signal }) => api.get<Page<RequestRow>>("admin/analytics/requests", { ...f }, signal),
    placeholderData: keepPreviousData,
  });

export const useEvaluations = (f: EvaluationFilters) =>
  useQuery({
    queryKey: ["evaluations", f],
    queryFn: ({ signal }) => api.get<Page<Evaluation>>("admin/evaluations", { ...f }, signal),
    placeholderData: keepPreviousData,
  });

export const useEvaluation = (requestId: string | null) =>
  useQuery({
    queryKey: ["evaluation", requestId],
    queryFn: ({ signal }) => api.get<Evaluation>(`admin/evaluations/${requestId}`, undefined, signal),
    enabled: !!requestId,
  });

export const useEvalSummary = (hours: number) =>
  useQuery({
    queryKey: ["eval-summary", hours],
    queryFn: ({ signal }) => api.get<EvaluationSummary>("admin/evaluations/summary", { hours }, signal),
  });

export const useEvalQueue = () =>
  useQuery({
    queryKey: ["eval-queue"],
    queryFn: ({ signal }) => api.get<QueueStats>("admin/evaluations/queue", undefined, signal),
  });

export const useRouting = () =>
  useQuery({
    queryKey: ["routing"],
    queryFn: ({ signal }) => api.get<RoutingState>("admin/routing", undefined, signal),
  });

export const useRoutingHistory = () =>
  useQuery({
    queryKey: ["routing-history"],
    queryFn: ({ signal }) => api.get<{ items: ThresholdChange[] }>("admin/routing/history", { limit: 500 }, signal),
  });

export const useShadowConfig = () =>
  useQuery({
    queryKey: ["shadow-config"],
    queryFn: ({ signal }) => api.get<ShadowEvalConfig>("admin/shadow-eval/config", undefined, signal),
  });

export const useChaos = () =>
  useQuery({
    queryKey: ["chaos"],
    queryFn: ({ signal }) => api.get<ChaosState>("admin/chaos", undefined, signal),
  });

// ----------------------------------------------------------------------------- mutations
function useInvalidatingMutation<V, R>(fn: (v: V) => Promise<R>, keys: string[]) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: fn,
    onSettled: () => Promise.all(keys.map((k) => qc.invalidateQueries({ queryKey: [k] }))),
  });
}

export const useSetThreshold = () =>
  useInvalidatingMutation(
    (v: { threshold: number; reason?: string }) =>
      api.patch("admin/routing/threshold", { threshold: v.threshold, reason: v.reason ?? "Manual override" }),
    ["routing", "routing-history"],
  );

export const useSetAdaptive = () =>
  useInvalidatingMutation(
    (enabled: boolean) => api.post<RoutingState>("admin/routing/adaptive-mode", { enabled }),
    ["routing", "routing-history"],
  );

export const useUpdateShadowConfig = () =>
  useInvalidatingMutation(
    (v: Partial<Pick<ShadowEvalConfig, "enabled" | "sample_rate" | "paused">>) =>
      api.patch<ShadowEvalConfig>("admin/shadow-eval/config", v),
    ["shadow-config", "eval-queue"],
  );

export const useInjectChaos = () =>
  useInvalidatingMutation(
    (v: { model: string; failure_type: "429" | "503" | "timeout"; duration_seconds: number }) =>
      api.post("admin/chaos", { ...v, enabled: true }),
    ["chaos", "providers"],
  );

export const useStopChaos = () =>
  useInvalidatingMutation((model: string) => api.del(`admin/chaos/${model}`), ["chaos", "providers"]);
