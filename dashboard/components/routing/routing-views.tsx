"use client";

import { ArrowDown, ArrowUp, Minus } from "lucide-react";

import { DonutChart, TimeSeriesChart } from "@/components/charts/charts";
import { EmptyState, Panel, Pill, QueryState, Stat, TIER_COLORS } from "@/components/ui/primitives";
import { useOverview, useRouting, useRoutingHistory } from "@/hooks/use-telemetry";
import { dateTime, num, relative, score } from "@/lib/formatters";
import type { RoutingState, ThresholdChange } from "@/lib/types";

export function RoutingStatePanel() {
  const query = useRouting();
  return (
    <QueryState query={query}>
      {(r: RoutingState) => (
        <div className="grid gap-4 xl:grid-cols-3">
          <Panel
            title="Routing threshold"
            subtitle={r.label}
            className="xl:col-span-2"
            actions={r.mode === "manual" ? <Pill tone="warn">manual override</Pill> : <Pill tone="good">adaptive</Pill>}
          >
            <div className="grid grid-cols-2 gap-4 md:grid-cols-4">
              <Stat label="Current threshold" value={r.current_threshold.toFixed(2)} emphasis testId="current-threshold" />
              <Stat label="Previous" value={r.previous_threshold === null ? "—" : r.previous_threshold.toFixed(2)} sub={`initial ${r.initial_threshold.toFixed(2)}`} />
              <Stat
                label="Rolling judge score"
                value={r.rolling_average_score === null ? "—" : `${score(r.rolling_average_score)} / 5`}
                sub={`target ${r.quality_target.toFixed(1)} · ${num(r.evaluation_count)} of ${r.window_size} evals`}
              />
              <Stat label="Last adjustment" value={relative(r.last_adjustment_at)} sub={r.last_adjustment_source ?? undefined} />
            </div>
            <dl className="mt-4 grid grid-cols-2 gap-x-6 gap-y-1 text-[11px] md:grid-cols-4">
              <Meta k="Bounds" v={`${r.threshold_bounds[0].toFixed(2)} – ${r.threshold_bounds[1].toFixed(2)}`} />
              <Meta k="Step" v={r.adjustment_step.toFixed(2)} />
              <Meta k="Min evaluations" v={String(r.min_evaluations)} />
              <Meta k="Cooldown" v={`${r.cooldown_seconds}s`} />
              <Meta k="Raise margin" v={`+${r.increase_margin.toFixed(1)}`} />
              <Meta k="Controller" v={r.controller_version ?? "—"} />
            </dl>
          </Panel>

          <Panel title="Why the threshold is where it is">
            <div className="flex flex-col gap-2 text-[12px]" data-testid="routing-explanation">
              <p className="font-medium text-ink">{r.explanation.decision}</p>
              <p className="text-ink-2">{r.explanation.reason}</p>
              <p className="text-ink-2">{r.explanation.effect}</p>
              <p className="border-t border-line pt-2 text-[11px] text-ink-3">{r.explanation.rule}</p>
              {r.last_adjustment_reason && (
                <p className="text-[11px] text-ink-3">Last reason: {r.last_adjustment_reason}</p>
              )}
            </div>
          </Panel>
        </div>
      )}
    </QueryState>
  );
}

function Meta({ k, v }: { k: string; v: string }) {
  return (
    <div className="flex justify-between gap-2">
      <dt className="text-ink-3">{k}</dt>
      <dd className="text-ink tabular">{v}</dd>
    </div>
  );
}

function Direction({ c }: { c: ThresholdChange }) {
  if (c.previous_threshold === null || c.previous_threshold === c.new_threshold)
    return <Minus size={12} className="text-ink-3" aria-label="unchanged" />;
  return c.new_threshold < c.previous_threshold ? (
    <ArrowDown size={12} className="text-ink-2" aria-label="lowered" />
  ) : (
    <ArrowUp size={12} className="text-ink-2" aria-label="raised" />
  );
}

export function ThresholdHistoryPanels() {
  const query = useRoutingHistory();
  return (
    <QueryState query={query}>
      {(d) => {
        // API returns the newest N changes in chronological order: charts use it as-is,
        // the log lists newest first.
        const newestFirst = [...d.items].reverse();
        const points = d.items.map((c) => ({
          bucket: c.created_at,
          threshold: c.new_threshold,
          quality: c.rolling_quality_score,
        }));
        return (
          <div className="grid gap-4 xl:grid-cols-2">
            <Panel title="Threshold over time" subtitle="Each point is one adjustment (adaptive or manual)">
              {points.length === 0 ? (
                <EmptyState title="No adjustments yet" hint="The controller waits for enough evaluations before acting." />
              ) : (
                <TimeSeriesChart
                  ariaLabel="Routing threshold history"
                  data={points}
                  bucketSeconds={60}
                  yDomain={[0, 1]}
                  format={(v) => (v === null ? "—" : v.toFixed(2))}
                  series={[{ key: "threshold", label: "Threshold", color: "var(--series-1)" }]}
                />
              )}
            </Panel>
            <Panel title="Rolling judge score at adjustment" subtitle="Quality estimate that triggered each change">
              {points.every((p) => p.quality === null) ? (
                <EmptyState title="No quality-driven adjustments yet" />
              ) : (
                <TimeSeriesChart
                  ariaLabel="Rolling judge score at each adjustment"
                  data={points}
                  bucketSeconds={60}
                  yDomain={[1, 5]}
                  referenceY={{ y: 4, label: "target" }}
                  format={(v) => (v === null ? "—" : v.toFixed(2))}
                  series={[{ key: "quality", label: "Rolling score", color: "var(--series-3)" }]}
                />
              )}
            </Panel>
            <Panel title="Adjustment log" className="xl:col-span-2">
              {d.items.length === 0 ? (
                <EmptyState title="No adjustments recorded" />
              ) : (
                <div className="max-h-80 overflow-y-auto">
                  <table className="w-full text-left text-[12px] tabular" data-testid="adjustment-log">
                    <thead className="sticky top-0 bg-panel text-[11px] text-ink-3">
                      <tr className="border-b border-line">
                        <th className="py-1.5 font-normal">Time</th>
                        <th className="py-1.5 font-normal">Change</th>
                        <th className="py-1.5 text-right font-normal">Score</th>
                        <th className="py-1.5 text-right font-normal">Evals</th>
                        <th className="py-1.5 font-normal">Source</th>
                        <th className="py-1.5 font-normal">Reason</th>
                      </tr>
                    </thead>
                    <tbody>
                      {newestFirst.map((c) => (
                        <tr key={c.id} className="border-b border-line/60 align-top">
                          <td className="py-1.5 pr-3 text-ink-2">{dateTime(c.created_at)}</td>
                          <td className="py-1.5 pr-3">
                            <span className="inline-flex items-center gap-1">
                              <Direction c={c} />
                              {c.previous_threshold === null ? "—" : c.previous_threshold.toFixed(2)} → {c.new_threshold.toFixed(2)}
                            </span>
                          </td>
                          <td className="py-1.5 text-right">{score(c.rolling_quality_score)}</td>
                          <td className="py-1.5 text-right">{c.evaluation_count}</td>
                          <td className="py-1.5 pl-3">
                            <Pill tone={c.source === "manual" ? "warn" : "neutral"}>{c.source}</Pill>
                          </td>
                          <td className="py-1.5 pl-3 text-ink-2">{c.adjustment_reason}</td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              )}
            </Panel>
          </div>
        );
      }}
    </QueryState>
  );
}

export function RoutingDistributionPanel({ hours }: { hours: number }) {
  const query = useOverview(hours);
  return (
    <Panel title="Routing distribution" subtitle="Served requests by tier (fallbacks counted at the tier that answered)">
      <QueryState query={query} isEmpty={(o) => o.requests.total === 0} empty={<EmptyState title="No traffic in this window" />}>
        {(o) => (
          <DonutChart
            ariaLabel="Requests by served tier"
            centerLabel="requests"
            centerValue={num(o.requests.total)}
            data={o.tiers.map((t) => ({ label: t.tier, value: t.requests, color: TIER_COLORS[t.tier] ?? "var(--text-muted)" }))}
          />
        )}
      </QueryState>
    </Panel>
  );
}
