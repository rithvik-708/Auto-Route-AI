"use client";

// Chart conventions (validated palette in globals.css):
// * thin marks: 2px lines, 2px surface gaps between fills, rounded bar ends
// * one y-axis per chart; recessive grid/axes; legend whenever there are >= 2 series
// * crosshair tooltip on line charts, per-mark tooltip on bars/donut; values lead, labels follow

import type { ReactNode } from "react";
import {
  Bar,
  BarChart,
  CartesianGrid,
  Cell,
  Line,
  LineChart,
  Pie,
  PieChart,
  ReferenceLine,
  ResponsiveContainer,
  Tooltip,
  XAxis,
  YAxis,
  type TooltipContentProps,
} from "recharts";

import { bucketLabel } from "@/lib/formatters";

export interface SeriesSpec {
  key: string;
  label: string;
  color: string;
  dashed?: boolean;
}

type TooltipPayloadItem = { dataKey?: unknown; value?: unknown; color?: string; name?: unknown; payload?: unknown };

function TooltipBox({ title, rows }: { title: ReactNode; rows: { color: string; label: string; value: string }[] }) {
  return (
    <div className="rounded border border-line-strong bg-[#1b1b1b] px-2.5 py-2 text-[11px] shadow-lg">
      <div className="mb-1 text-ink-3">{title}</div>
      {rows.map((r) => (
        <div key={r.label} className="flex items-center gap-2">
          <span className="h-0.5 w-3" style={{ background: r.color }} aria-hidden />
          <span className="font-medium text-ink tabular">{r.value}</span>
          <span className="text-ink-2">{r.label}</span>
        </div>
      ))}
    </div>
  );
}

export function Legend({ series }: { series: { label: string; color: string; value?: string; line?: boolean }[] }) {
  return (
    <ul className="flex flex-wrap gap-x-4 gap-y-1 text-[11px] text-ink-2">
      {series.map((s) => (
        <li key={s.label} className="flex items-center gap-1.5">
          <span
            className={s.line ? "h-0.5 w-3" : "h-2 w-2 rounded-sm"}
            style={{ background: s.color }}
            aria-hidden
          />
          {s.label}
          {s.value && <span className="text-ink tabular">{s.value}</span>}
        </li>
      ))}
    </ul>
  );
}

export function TimeSeriesChart<T extends { bucket: string }>({
  data,
  series,
  bucketSeconds,
  format,
  height = 200,
  yDomain,
  referenceY,
  ariaLabel,
}: {
  data: T[];
  series: SeriesSpec[];
  bucketSeconds: number;
  format: (v: number | null) => string;
  height?: number;
  yDomain?: [number | "auto", number | "auto"];
  referenceY?: { y: number; label: string };
  ariaLabel: string;
}) {
  const content = ({ active, payload, label }: TooltipContentProps) => {
    if (!active || !payload?.length) return null;
    const rows = (payload as readonly TooltipPayloadItem[]).map((p) => {
      const spec = series.find((s) => s.key === p.dataKey);
      return {
        color: spec?.color ?? "#999",
        label: spec?.label ?? String(p.dataKey),
        value: format(typeof p.value === "number" ? p.value : null),
      };
    });
    return <TooltipBox title={new Date(String(label)).toLocaleString("en-GB", { hour12: false })} rows={rows} />;
  };
  return (
    <div>
      {series.length > 1 && (
        <div className="mb-2">
          <Legend series={series.map((s) => ({ label: s.label, color: s.color, line: true }))} />
        </div>
      )}
      <div style={{ height }} role="img" aria-label={ariaLabel}>
        <ResponsiveContainer width="100%" height="100%">
          <LineChart data={data} margin={{ top: 4, right: 8, bottom: 0, left: 0 }}>
            <CartesianGrid vertical={false} strokeWidth={1} />
            <XAxis
              dataKey="bucket"
              tickFormatter={(v: string) => bucketLabel(v, bucketSeconds)}
              tickLine={false}
              minTickGap={32}
            />
            <YAxis
              width={56}
              tickLine={false}
              axisLine={false}
              domain={yDomain ?? [0, "auto"]}
              tickFormatter={(v: number) => format(v)}
            />
            {referenceY && (
              <ReferenceLine
                y={referenceY.y}
                stroke="var(--text-muted)"
                strokeDasharray="4 4"
                label={{ value: referenceY.label, position: "insideTopRight", fill: "var(--text-secondary)", fontSize: 10 }}
              />
            )}
            <Tooltip content={content} cursor={{ stroke: "var(--text-muted)", strokeWidth: 1 }} />
            {series.map((s) => (
              <Line
                key={s.key}
                type="monotone"
                dataKey={s.key}
                stroke={s.color}
                strokeWidth={2}
                strokeDasharray={s.dashed ? "5 4" : undefined}
                dot={false}
                activeDot={{ r: 4, strokeWidth: 2, stroke: "var(--panel)" }}
                connectNulls
                isAnimationActive={false}
              />
            ))}
          </LineChart>
        </ResponsiveContainer>
      </div>
    </div>
  );
}

export function DonutChart({
  data,
  ariaLabel,
  centerLabel,
  centerValue,
}: {
  data: { label: string; value: number; color: string }[];
  ariaLabel: string;
  centerLabel: string;
  centerValue: string;
}) {
  const total = data.reduce((acc, d) => acc + d.value, 0);
  const content = ({ active, payload }: TooltipContentProps) => {
    if (!active || !payload?.length) return null;
    const p = (payload as readonly TooltipPayloadItem[])[0];
    const d = p.payload as { label: string; value: number; color: string };
    const share = total ? ((d.value / total) * 100).toFixed(1) : "0";
    return <TooltipBox title={d.label} rows={[{ color: d.color, label: `${share}% of requests`, value: String(d.value) }]} />;
  };
  return (
    <div className="flex items-center gap-5">
      <div className="relative h-36 w-36 shrink-0" role="img" aria-label={ariaLabel}>
        <ResponsiveContainer width="100%" height="100%">
          <PieChart>
            <Pie
              data={data}
              dataKey="value"
              nameKey="label"
              innerRadius="68%"
              outerRadius="100%"
              stroke="var(--panel)"
              strokeWidth={2}
              isAnimationActive={false}
            >
              {data.map((d) => (
                <Cell key={d.label} fill={d.color} />
              ))}
            </Pie>
            <Tooltip content={content} />
          </PieChart>
        </ResponsiveContainer>
        <div className="pointer-events-none absolute inset-0 flex flex-col items-center justify-center">
          <div className="text-lg font-medium text-ink tabular">{centerValue}</div>
          <div className="text-[10px] uppercase tracking-wide text-ink-3">{centerLabel}</div>
        </div>
      </div>
      <ul className="flex flex-col gap-1.5 text-[12px]">
        {data.map((d) => (
          <li key={d.label} className="flex items-center gap-2">
            <span className="h-2 w-2 rounded-sm" style={{ background: d.color }} aria-hidden />
            <span className="w-20 text-ink-2">{d.label}</span>
            <span className="text-ink tabular">{d.value}</span>
            <span className="text-ink-3 tabular">{total ? `${((d.value / total) * 100).toFixed(1)}%` : ""}</span>
          </li>
        ))}
      </ul>
    </div>
  );
}

export function CategoryBars({
  data,
  color,
  ariaLabel,
  format = (v) => String(v),
  height = 160,
}: {
  data: { label: string; value: number }[];
  color: string;
  ariaLabel: string;
  format?: (v: number) => string;
  height?: number;
}) {
  const content = ({ active, payload }: TooltipContentProps) => {
    if (!active || !payload?.length) return null;
    const d = (payload as readonly TooltipPayloadItem[])[0].payload as { label: string; value: number };
    return <TooltipBox title={d.label} rows={[{ color, label: "", value: format(d.value) }]} />;
  };
  return (
    <div style={{ height }} role="img" aria-label={ariaLabel}>
      <ResponsiveContainer width="100%" height="100%">
        <BarChart data={data} margin={{ top: 14, right: 4, bottom: 0, left: 0 }} barCategoryGap={2}>
          <CartesianGrid vertical={false} />
          <XAxis dataKey="label" tickLine={false} />
          <YAxis width={36} tickLine={false} axisLine={false} allowDecimals={false} />
          <Tooltip content={content} cursor={{ fill: "rgba(255,255,255,0.04)" }} />
          <Bar
            dataKey="value"
            fill={color}
            radius={[4, 4, 0, 0]}
            isAnimationActive={false}
            label={{ position: "top", fill: "var(--text-secondary)", fontSize: 10 }}
          />
        </BarChart>
      </ResponsiveContainer>
    </div>
  );
}

export function Sparkline({
  values,
  color = "var(--series-1)",
  ariaLabel,
}: {
  values: (number | null)[];
  color?: string;
  ariaLabel: string;
}) {
  if (values.filter((v) => v !== null).length < 2)
    return <div className="flex h-8 items-center text-[10px] text-ink-3">not enough data</div>;
  const data = values.map((v, i) => ({ i, v }));
  return (
    <div className="h-8 w-full" role="img" aria-label={ariaLabel}>
      <ResponsiveContainer width="100%" height="100%">
        <LineChart data={data} margin={{ top: 2, right: 2, bottom: 2, left: 2 }}>
          <YAxis hide domain={["auto", "auto"]} />
          <Line type="monotone" dataKey="v" stroke={color} strokeWidth={1.5} dot={false} connectNulls isAnimationActive={false} />
        </LineChart>
      </ResponsiveContainer>
    </div>
  );
}
