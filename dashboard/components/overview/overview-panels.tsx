"use client";

import { useMemo } from "react";

import { DonutChart, TimeSeriesChart } from "@/components/charts/charts";
import { EmptyState, Panel, Pill, QueryState, Stat, TIER_COLORS } from "@/components/ui/primitives";
import { useLiveEventsOf } from "@/hooks/use-live-events";
import { useLatency, useOverview } from "@/hooks/use-telemetry";
import type { InferenceCompletedEvent } from "@/lib/events";
import { ms, num, pct, usd } from "@/lib/formatters";

const TIER_ORDER = ["fast", "balanced", "frontier", "backup"];

export function CostPanel({ hours }: { hours: number }) {
  const query = useOverview(hours);
  const live = useLiveEventsOf<InferenceCompletedEvent>("inference_completed");
  const ticker = useMemo(() => {
    const priced = live.filter((e) => e.success && e.usage_available && typeof e.savings === "number");
    return {
      count: live.length,
      savings: priced.reduce((acc, e) => acc + (e.savings ?? 0), 0),
      cost: priced.reduce((acc, e) => acc + (e.cost ?? 0), 0),
      latest: live[0],
    };
  }, [live]);

  return (
    <Panel
      title="Cost savings"
      subtitle={`Simulated prices (not NVIDIA billing) vs. an all-Frontier baseline · last ${hours}h · provider-reported tokens only`}
      actions={
        query.data && query.data.costs.coverage !== "complete" && query.data.requests.total > 0 ? (
          <Pill tone="warn">
            {query.data.requests.without_usage} request(s) without usage · not priced
          </Pill>
        ) : null
      }
    >
      <QueryState
        query={query}
        isEmpty={(d) => d.requests.total === 0}
        empty={<EmptyState title="No requests in this window" hint="Send traffic: python scripts/demo_traffic.py" />}
      >
        {(d) => (
          <div className="grid grid-cols-2 gap-x-6 gap-y-4 lg:grid-cols-3">
            {d.costs.net_savings !== undefined && (
              <Stat
                label="Net savings"
                value={usd(d.costs.net_savings)}
                sub={`${pct(d.costs.net_savings_pct ?? null)} of baseline, after judge cost`}
                emphasis
                testId="net-savings"
              />
            )}
            {d.costs.shadow_eval_cost !== undefined && (
              <Stat
                label="Shadow-Eval cost"
                value={usd(d.costs.shadow_eval_cost)}
                sub={`${num(d.costs.shadow_evaluations ?? 0)} judge evaluations`}
                testId="shadow-eval-cost"
              />
            )}
            {d.costs.net_cost !== undefined && (
              <Stat label="Net cost" value={usd(d.costs.net_cost)} sub="inference + evaluation" testId="net-cost" />
            )}
            <Stat label="Routing savings" value={usd(d.costs.savings)} sub={`${pct(d.costs.savings_pct)} of baseline, before judge cost`} emphasis={d.costs.net_savings === undefined} testId="total-savings" />
            <Stat label="Gateway spend" value={usd(d.costs.actual_cost)} sub="selected models" testId="actual-spend" />
            <Stat label="All-Frontier baseline" value={usd(d.costs.frontier_baseline_cost)} sub="same tokens, frontier prices" />
            <Stat label="Requests" value={num(d.requests.total)} sub={`${num(d.requests.failed)} failed · ${num(d.requests.fallbacks)} fallbacks`} />
            <Stat label="Avg cost / request" value={usd(d.costs.avg_cost_per_request)} sub={`${num(d.requests.with_usage)} priced`} />
            <Stat label="Tokens" value={num(d.tokens.input + d.tokens.output)} sub={`${num(d.tokens.input)} in · ${num(d.tokens.output)} out`} />
          </div>
        )}
      </QueryState>
      <div className="mt-4 flex flex-wrap items-center gap-x-4 gap-y-1 border-t border-line pt-3 text-[11px] text-ink-2" data-testid="live-ticker">
        <span className="text-ink-3">Live since page load:</span>
        <span>
          <span className="text-ink tabular">{ticker.count}</span> requests
        </span>
        <span>
          <span className="text-ink tabular">{usd(ticker.savings)}</span> saved
        </span>
        <span>
          <span className="text-ink tabular">{usd(ticker.cost)}</span> spent
        </span>
        {ticker.latest && (
          <span className="text-ink-3">
            latest: {ticker.latest.tier ?? "—"} · {ms(ticker.latest.latency_ms)} ·{" "}
            {ticker.latest.usage_available ? usd(ticker.latest.savings) + " saved" : "usage unavailable"}
          </span>
        )}
      </div>
    </Panel>
  );
}

export function ModelDistributionPanel({ hours }: { hours: number }) {
  const query = useOverview(hours);
  return (
    <Panel title="Model distribution" subtitle="Served tier per request (after fallback)">
      <QueryState query={query} isEmpty={(d) => d.tiers.length === 0} empty={<EmptyState title="No routed requests yet" />}>
        {(d) => {
          const tiers = TIER_ORDER.map((t) => d.tiers.find((x) => x.tier === t)).filter(Boolean) as typeof d.tiers;
          const other = d.tiers.filter((t) => !TIER_ORDER.includes(t.tier));
          const fallbacks = d.tiers.reduce((acc, t) => acc + t.fallbacks, 0);
          return (
            <div className="flex flex-col gap-4">
              <DonutChart
                ariaLabel="Requests per served tier"
                centerLabel="requests"
                centerValue={num(d.requests.total)}
                data={[...tiers, ...other].map((t) => ({
                  label: t.tier,
                  value: t.requests,
                  color: TIER_COLORS[t.tier] ?? "var(--text-muted)",
                }))}
              />
              <div className="grid grid-cols-2 gap-3 border-t border-line pt-3">
                <Stat label="Fallbacks" value={num(fallbacks)} sub={pct(d.requests.total ? (fallbacks / d.requests.total) * 100 : null)} />
                <Stat
                  label="Fallback by tier"
                  value={<span className="text-[12px]">{d.tiers.filter((t) => t.fallbacks).map((t) => `${t.tier} ${t.fallbacks}`).join(" · ") || "none"}</span>}
                />
              </div>
            </div>
          );
        }}
      </QueryState>
    </Panel>
  );
}

export function LatencyPanel({ hours }: { hours: number }) {
  const query = useLatency(hours);
  return (
    <Panel
      title="Latency"
      subtitle="Gateway = end-to-end at the gateway · Provider = gateway minus measured overhead (non-streaming) · TTFT = streaming"
    >
      <QueryState query={query} isEmpty={(d) => d.summary.requests === 0} empty={<EmptyState title="No successful requests in this window" />}>
        {(d) => (
          <div className="flex flex-col gap-4">
            <div className="grid grid-cols-3 gap-4 lg:grid-cols-6">
              <Stat label="Avg" value={ms(d.summary.gateway_avg_ms)} />
              <Stat label="p50" value={ms(d.summary.gateway_p50_ms)} />
              <Stat label="p95" value={ms(d.summary.gateway_p95_ms)} />
              <Stat label="Provider avg" value={ms(d.summary.provider_avg_ms)} />
              <Stat label="Overhead avg" value={ms(d.summary.gateway_overhead_avg_ms)} />
              <Stat label="TTFT p50" value={ms(d.summary.ttft_p50_ms)} sub={`${d.summary.ttft_samples} streams`} />
            </div>
            <TimeSeriesChart
              ariaLabel="Latency over time"
              data={d.series}
              bucketSeconds={d.bucket_seconds}
              format={ms}
              series={[
                { key: "gateway_avg_ms", label: "Gateway avg", color: "var(--series-1)" },
                { key: "gateway_p95_ms", label: "Gateway p95", color: "var(--series-2)" },
                { key: "provider_avg_ms", label: "Provider avg", color: "var(--series-3)" },
                { key: "ttft_avg_ms", label: "TTFT avg", color: "var(--series-4)", dashed: true },
              ]}
            />
          </div>
        )}
      </QueryState>
    </Panel>
  );
}
