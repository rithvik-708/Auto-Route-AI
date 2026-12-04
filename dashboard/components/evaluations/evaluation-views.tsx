"use client";

import { X } from "lucide-react";
import { useEffect, useState } from "react";

import { CategoryBars, TimeSeriesChart } from "@/components/charts/charts";
import {
  Button,
  EmptyState,
  ErrorState,
  LoadingState,
  Panel,
  Pill,
  QueryState,
  Stat,
  inputClass,
} from "@/components/ui/primitives";
import { useEvalSummary, useEvaluation, useEvaluations, type EvaluationFilters } from "@/hooks/use-telemetry";
import { dateTime, ms, num, ratio, score, shortId, shortModel } from "@/lib/formatters";
import type { Dimensions, Evaluation } from "@/lib/types";

export const DIMENSIONS: { key: keyof Dimensions; label: string; color: string }[] = [
  { key: "correctness", label: "Correctness", color: "var(--series-1)" },
  { key: "completeness", label: "Completeness", color: "var(--series-2)" },
  { key: "relevance", label: "Relevance", color: "var(--series-3)" },
  { key: "clarity", label: "Clarity", color: "var(--series-4)" },
  { key: "instruction_following", label: "Instruction following", color: "var(--series-5)" },
];

export function EvaluationSummaryPanels({ hours }: { hours: number }) {
  const query = useEvalSummary(hours);
  return (
    <QueryState query={query}>
      {(s) => (
        <div className="grid gap-4 xl:grid-cols-3">
          <Panel title="Shadow-Eval summary" subtitle={s.label} className="xl:col-span-3">
            <div className="grid grid-cols-2 gap-4 md:grid-cols-4 xl:grid-cols-8">
              <Stat label="Evaluations" value={num(s.completed)} sub={s.sufficient_data ? undefined : `estimate needs ${s.min_requests_for_estimate}+`} testId="eval-count" />
              <Stat label="Avg judge score" value={s.average_score === null ? "—" : `${score(s.average_score)} / 5`} emphasis />
              <Stat label="Judge failures" value={num(s.failed)} />
              <Stat label="Stronger model advised" value={num(s.needs_stronger_model)} />
              <Stat label="Pending jobs" value={num((s.queue.queued ?? 0) + (s.queue.in_flight ?? 0))} sub={`${num(s.queue.retry_scheduled ?? 0)} awaiting retry`} />
              <Stat label="Dead-lettered" value={num(s.queue.counters?.dead_lettered ?? 0)} />
              <Stat label="Judge latency p95" value={ms(s.queue.worker?.judge_latency_ms?.p95 ?? null)} />
              <Stat label="Success rate" value={ratio(s.queue.worker?.success_rate ?? null)} sub={s.queue.worker?.running ? (s.queue.worker.paused ? "workers paused" : "workers running") : "workers stopped"} />
            </div>
          </Panel>

          <Panel title="Quality trend" subtitle="Average AI-judge score per bucket, overall and by dimension" className="xl:col-span-2">
            {s.trend.length === 0 ? (
              <EmptyState title="No completed evaluations yet" hint="Fast-tier responses are sampled at the configured rate." />
            ) : (
              <TimeSeriesChart
                ariaLabel="Judge score trend"
                data={s.trend}
                bucketSeconds={s.bucket_seconds}
                yDomain={[1, 5]}
                format={(v) => (v === null ? "—" : v.toFixed(2))}
                referenceY={{ y: 4, label: "target 4.0" }}
                series={[
                  { key: "average_score", label: "Overall", color: "var(--text-primary)" },
                  ...DIMENSIONS.map((d) => ({ key: d.key, label: d.label, color: d.color, dashed: true })),
                ]}
                height={220}
              />
            )}
          </Panel>

          <Panel title="Score distribution" subtitle="Overall score, 1–5">
            {s.completed === 0 ? (
              <EmptyState title="No scores yet" />
            ) : (
              <CategoryBars
                ariaLabel="Distribution of overall judge scores"
                color="var(--series-1)"
                data={Object.entries(s.score_distribution).map(([k, v]) => ({ label: k, value: v }))}
              />
            )}
          </Panel>

          <Panel title="Dimension averages" className="xl:col-span-1">
            <ul className="flex flex-col gap-2 text-[12px]">
              {DIMENSIONS.map((d) => {
                const v = s.dimension_averages[d.key];
                return (
                  <li key={d.key} className="flex items-center gap-2">
                    <span className="w-36 text-ink-2">{d.label}</span>
                    <div className="h-1.5 flex-1 rounded-full bg-white/5">
                      <div className="h-1.5 rounded-full" style={{ width: v ? `${(v / 5) * 100}%` : 0, background: d.color }} />
                    </div>
                    <span className="w-10 text-right text-ink tabular">{score(v)}</span>
                  </li>
                );
              })}
            </ul>
          </Panel>

          <Panel title="By candidate model" className="xl:col-span-2">
            {s.by_model.length === 0 ? (
              <EmptyState title="No evaluations yet" />
            ) : (
              <table className="w-full text-left text-[12px] tabular">
                <thead className="text-[11px] text-ink-3">
                  <tr className="border-b border-line">
                    <th className="py-1.5 font-normal">Model</th>
                    <th className="py-1.5 text-right font-normal">Evaluations</th>
                    <th className="py-1.5 text-right font-normal">Avg score</th>
                    <th className="py-1.5 text-right font-normal">Failed</th>
                  </tr>
                </thead>
                <tbody>
                  {s.by_model.map((m) => (
                    <tr key={m.model} className="border-b border-line/60">
                      <td className="py-1.5 font-mono text-[11px]">{m.model}</td>
                      <td className="py-1.5 text-right">{m.evaluations}</td>
                      <td className="py-1.5 text-right">{score(m.average_score)}</td>
                      <td className="py-1.5 text-right">{m.failed}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            )}
          </Panel>
        </div>
      )}
    </QueryState>
  );
}

function ScoreCell({ v }: { v: number | null }) {
  if (v === null) return <span className="text-ink-3">—</span>;
  const tone = v >= 4 ? "text-ink" : v === 3 ? "text-warning" : "text-critical";
  return <span className={tone}>{v}</span>;
}

export function EvaluationHistory() {
  const [f, setF] = useState<EvaluationFilters>({ page: 1, page_size: 20, sort: "created_at", order: "desc" });
  const [selected, setSelected] = useState<string | null>(null);
  const query = useEvaluations(f);
  const update = (patch: Partial<EvaluationFilters>) => setF((prev) => ({ ...prev, page: 1, ...patch }));

  return (
    <Panel
      title="Evaluation history"
      subtitle="Click a row for the full breakdown and judge reasoning"
      actions={
        <>
          <select aria-label="Filter by status" className={inputClass} value={f.status ?? ""} onChange={(e) => update({ status: (e.target.value || undefined) as EvaluationFilters["status"] })}>
            <option value="">All</option>
            <option value="completed">Completed</option>
            <option value="failed">Failed</option>
          </select>
          <select aria-label="Minimum score" className={inputClass} value={f.min_score ?? ""} onChange={(e) => update({ min_score: e.target.value ? Number(e.target.value) : undefined })}>
            <option value="">Any score</option>
            {[2, 3, 4, 5].map((n) => (
              <option key={n} value={n}>
                ≥ {n}
              </option>
            ))}
          </select>
          <select aria-label="Sort" className={inputClass} value={`${f.sort}:${f.order}`} onChange={(e) => { const [sort, order] = e.target.value.split(":"); update({ sort: sort as EvaluationFilters["sort"], order: order as "asc" | "desc" }); }}>
            <option value="created_at:desc">Newest</option>
            <option value="overall_score:asc">Lowest score</option>
            <option value="overall_score:desc">Highest score</option>
            <option value="evaluation_latency_ms:desc">Slowest judge</option>
          </select>
        </>
      }
    >
      {query.isPending ? (
        <LoadingState />
      ) : query.isError ? (
        <ErrorState error={query.error} onRetry={() => void query.refetch()} />
      ) : query.data.items.length === 0 ? (
        <EmptyState title="No evaluations match" />
      ) : (
        <>
          <div className="overflow-x-auto">
            <table className="w-full min-w-[900px] text-left text-[12px] tabular">
              <thead className="text-[11px] text-ink-3">
                <tr className="border-b border-line">
                  <th className="px-2 py-1.5 font-normal">Time</th>
                  <th className="px-2 py-1.5 font-normal">Request</th>
                  <th className="px-2 py-1.5 font-normal">Candidate</th>
                  <th className="px-2 py-1.5 font-normal">Judge</th>
                  <th className="px-2 py-1.5 text-right font-normal">Overall</th>
                  {DIMENSIONS.map((d) => (
                    <th key={d.key} className="px-2 py-1.5 text-right font-normal" title={d.label}>
                      {d.label.split(" ")[0].slice(0, 6)}
                    </th>
                  ))}
                  <th className="px-2 py-1.5 text-right font-normal">Latency</th>
                  <th className="px-2 py-1.5 font-normal">Status</th>
                </tr>
              </thead>
              <tbody>
                {query.data.items.map((e) => (
                  <tr
                    key={e.id}
                    tabIndex={0}
                    onClick={() => setSelected(e.request_id)}
                    onKeyDown={(k) => k.key === "Enter" && setSelected(e.request_id)}
                    className="cursor-pointer border-b border-line/60 hover:bg-white/[0.03]"
                  >
                    <td className="px-2 py-1.5 text-ink-2">{dateTime(e.created_at)}</td>
                    <td className="px-2 py-1.5 font-mono text-[11px] text-ink-2">{shortId(e.request_id)}</td>
                    <td className="px-2 py-1.5">{shortModel(e.candidate_model)}</td>
                    <td className="px-2 py-1.5 text-ink-2">{shortModel(e.judge_model)}</td>
                    <td className="px-2 py-1.5 text-right font-medium">
                      <ScoreCell v={e.overall_score} />
                    </td>
                    {DIMENSIONS.map((d) => (
                      <td key={d.key} className="px-2 py-1.5 text-right">
                        <ScoreCell v={e.dimensions[d.key]} />
                      </td>
                    ))}
                    <td className="px-2 py-1.5 text-right">{ms(e.evaluation_latency_ms)}</td>
                    <td className="px-2 py-1.5">
                      {e.status === "completed" ? <Pill tone="good">done</Pill> : <Pill tone="bad">{e.error_type ?? "failed"}</Pill>}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
          <div className="mt-3 flex items-center justify-between text-[11px] text-ink-2">
            <span>{query.data.total} evaluations</span>
            <div className="flex items-center gap-2">
              <Button onClick={() => setF((p) => ({ ...p, page: p.page - 1 }))} disabled={f.page <= 1}>Prev</Button>
              <span className="tabular">
                Page {query.data.page} / {Math.max(1, Math.ceil(query.data.total / query.data.page_size))}
              </span>
              <Button onClick={() => setF((p) => ({ ...p, page: p.page + 1 }))} disabled={query.data.page * query.data.page_size >= query.data.total}>
                Next
              </Button>
            </div>
          </div>
        </>
      )}
      {selected && <EvaluationDrawer requestId={selected} onClose={() => setSelected(null)} />}
    </Panel>
  );
}

export function EvaluationDrawer({ requestId, onClose }: { requestId: string; onClose: () => void }) {
  const query = useEvaluation(requestId);
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => e.key === "Escape" && onClose();
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [onClose]);

  return (
    <div className="fixed inset-0 z-30 flex justify-end bg-black/50" onClick={onClose}>
      <aside
        role="dialog"
        aria-modal="true"
        aria-label="Evaluation detail"
        className="h-full w-full max-w-lg overflow-y-auto border-l border-line-strong bg-panel p-5"
        onClick={(e) => e.stopPropagation()}
      >
        <div className="mb-4 flex items-start justify-between">
          <div>
            <h2 className="text-[14px] font-semibold text-ink">Evaluation</h2>
            <p className="font-mono text-[11px] text-ink-3">{requestId}</p>
          </div>
          <button onClick={onClose} aria-label="Close" className="text-ink-2 hover:text-ink">
            <X size={16} />
          </button>
        </div>
        <QueryState query={query}>
          {(e: Evaluation) => (
            <div className="flex flex-col gap-4 text-[12px]">
              <p className="rounded border border-line bg-panel-2 px-3 py-2 text-[11px] text-ink-2">
                AI judge evaluation by {e.judge_model}. Not human-verified; treat as an estimate.
              </p>
              <div className="grid grid-cols-3 gap-3">
                <Stat label="Overall" value={e.overall_score === null ? "—" : `${e.overall_score} / 5`} emphasis />
                <Stat label="Judge latency" value={ms(e.evaluation_latency_ms)} />
                <Stat label="Queue wait" value={ms(e.queue_wait_ms)} />
              </div>
              <div>
                <div className="mb-2 text-[11px] uppercase tracking-wide text-ink-3">Score breakdown</div>
                <ul className="flex flex-col gap-1.5">
                  {DIMENSIONS.map((d) => (
                    <li key={d.key} className="flex items-center gap-2">
                      <span className="w-36 text-ink-2">{d.label}</span>
                      <div className="h-1.5 flex-1 rounded-full bg-white/5">
                        <div className="h-1.5 rounded-full" style={{ width: e.dimensions[d.key] ? `${(e.dimensions[d.key]! / 5) * 100}%` : 0, background: d.color }} />
                      </div>
                      <span className="w-6 text-right text-ink tabular">{e.dimensions[d.key] ?? "—"}</span>
                    </li>
                  ))}
                </ul>
              </div>
              <div>
                <div className="mb-1 text-[11px] uppercase tracking-wide text-ink-3">Judge reasoning</div>
                <p className="whitespace-pre-wrap text-ink">{e.reason ?? (e.error_type ? `Evaluation failed: ${e.error_type}` : "—")}</p>
              </div>
              <div className="flex flex-wrap gap-2">
                {e.needs_stronger_model === true && <Pill tone="warn">Stronger model recommended</Pill>}
                {e.needs_stronger_model === false && <Pill tone="good">Candidate model sufficient</Pill>}
                <Pill>candidate: {e.candidate_model}</Pill>
                <Pill>attempts: {e.attempts}</Pill>
              </div>
              {e.payloads_stored ? (
                <div className="flex flex-col gap-3">
                  <Payload title="Prompt" text={e.prompt_text} />
                  <Payload title="Candidate answer" text={e.candidate_text} />
                </div>
              ) : (
                <p className="text-[11px] text-ink-3">
                  Prompt and answer text are not stored (SHADOW_EVAL_STORE_PAYLOADS=false).
                </p>
              )}
            </div>
          )}
        </QueryState>
      </aside>
    </div>
  );
}

function Payload({ title, text }: { title: string; text: string | null | undefined }) {
  return (
    <div>
      <div className="mb-1 text-[11px] uppercase tracking-wide text-ink-3">{title}</div>
      <pre className="max-h-60 overflow-auto whitespace-pre-wrap rounded border border-line bg-panel-2 p-2 font-mono text-[11px] text-ink-2">
        {text ?? "—"}
      </pre>
    </div>
  );
}

