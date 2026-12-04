"use client";

import { FlaskConical } from "lucide-react";

import { Sparkline } from "@/components/charts/charts";
import { EmptyState, Panel, Pill, QueryState, StatusBadge, TierTag, cx } from "@/components/ui/primitives";
import { useProviders } from "@/hooks/use-providers";
import { ms, num, ratio, relative } from "@/lib/formatters";
import type { ProviderMetric } from "@/lib/types";

function Row({ label, value }: { label: string; value: React.ReactNode }) {
  return (
    <div className="flex items-baseline justify-between gap-2 py-0.5">
      <span className="text-ink-3">{label}</span>
      <span className="text-right text-ink tabular">{value}</span>
    </div>
  );
}

export function ProviderCard({ p }: { p: ProviderMetric }) {
  const h = p.history;
  const border = p.status === "OPEN" ? "border-critical/40" : p.status === "DEGRADED" ? "border-warning/30" : "border-line";
  return (
    <section className={cx("rounded-md border bg-panel p-4", border)} data-testid={`provider-${p.model}`}>
      <header className="mb-3 flex items-start justify-between gap-2">
        <div className="min-w-0">
          <div className="truncate font-mono text-[12px] text-ink" title={p.model}>
            {p.model}
          </div>
          <div className="mt-1 flex items-center gap-2 text-[11px]">
            <TierTag tier={p.tier} />
            <span className="text-ink-3">·</span>
            <span className="text-ink-2">circuit {p.circuit_state}</span>
            {!p.enabled && <Pill>disabled</Pill>}
          </div>
        </div>
        <StatusBadge status={p.status} />
      </header>

      {p.chaos && (
        <div className="mb-3 flex items-center gap-1.5 rounded border border-warning/30 bg-warning/5 px-2 py-1 text-[11px] text-warning">
          <FlaskConical size={12} aria-hidden /> Chaos: {p.chaos.failure_type} · {p.chaos.remaining_seconds}s left
        </div>
      )}

      <div className="mb-2 text-[10px] uppercase tracking-wide text-ink-3">Live window · {p.window.seconds}s (breaker)</div>
      <div className="text-[12px]">
        <Row label="Requests" value={num(p.window.requests)} />
        <Row label="Error rate" value={ratio(p.window.error_rate)} />
        <Row label="HTTP 429 / 5xx / timeout" value={`${p.window.http_429} / ${p.window.http_5xx} / ${p.window.timeouts}`} />
        <Row label="p95 latency" value={p.window.p95_reliable ? ms(p.window.p95_latency_ms) : <span className="text-ink-3">too few samples</span>} />
        <Row label="Last failure" value={relative(p.window.last_failure_ts)} />
      </div>

      <div className="mb-2 mt-3 border-t border-line pt-3 text-[10px] uppercase tracking-wide text-ink-3">History · served requests</div>
      {h ? (
        <div className="text-[12px]">
          <Row label="Requests" value={num(h.requests)} />
          <Row label="Failed" value={`${num(h.failed)} (${ratio(h.error_rate)})`} />
          <Row label="p95 latency" value={ms(h.p95_latency_ms)} />
          <Row label="Last success" value={relative(h.last_success_at)} />
          <Row label="Last failure" value={relative(h.last_failure_at)} />
          <div className="mt-2">
            <Sparkline ariaLabel={`Average latency trend for ${p.model}`} values={h.sparkline.map((s) => s.avg_latency_ms)} />
          </div>
        </div>
      ) : (
        <div className="text-[11px] text-ink-3">No served requests recorded in this window.</div>
      )}
    </section>
  );
}

export function ProviderGrid({ hours }: { hours: number }) {
  const query = useProviders(hours);
  return (
    <QueryState query={query} isEmpty={(d) => d.providers.length === 0} empty={<EmptyState title="No providers registered" />}>
      {(d) => (
        <div className="flex flex-col gap-3">
          {!d.history_available && (
            <Panel>
              <span className="text-[12px] text-ink-2">Historical metrics need PostgreSQL; showing the live breaker window only.</span>
            </Panel>
          )}
          <div className="grid gap-3 md:grid-cols-2 2xl:grid-cols-4">
            {d.providers.map((p) => (
              <ProviderCard key={p.model} p={p} />
            ))}
          </div>
          <p className="text-[11px] text-ink-3">
            HEALTHY: circuit closed, error rate under 10%. DEGRADED: half-open, elevated errors, or chaos active. OPEN: circuit
            open, excluded from routing. Live-window counts include failed attempts that were later rescued by fallback.
          </p>
        </div>
      )}
    </QueryState>
  );
}
