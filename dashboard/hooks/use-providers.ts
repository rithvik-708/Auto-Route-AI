"use client";

import { useQuery } from "@tanstack/react-query";

import { api } from "@/lib/api";
import type { ProviderMetricsResponse } from "@/lib/types";

export const useProviders = (hours = 24) =>
  useQuery({
    queryKey: ["providers", hours],
    queryFn: ({ signal }) => api.get<ProviderMetricsResponse>("admin/providers/metrics", { hours }, signal),
  });
