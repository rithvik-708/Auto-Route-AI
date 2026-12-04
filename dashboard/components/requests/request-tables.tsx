"use client";

import { ArrowDown, ArrowUp, ChevronLeft, ChevronRight } from "lucide-react";
import Link from "next/link";
import { useMemo, useState } from "react";

import { Button, EmptyState, ErrorState, LoadingState, Panel, Pill, TierTag, cx, inputClass } from "@/components/ui/primitives";
import { useLiveEventsOf } from "@/hooks/use-live-events";
import { useRequests, type RequestFilters } from "@/hooks/use-telemetry";
import type { InferenceCompletedEvent } from "@/lib/events";
import { ms, shortId, shortModel, time, usd } from "@/lib/formatters";
import type { RequestRow } from "@/lib/types";

type SortKey = "timestamp" | "latency_ms" | "cost" | "complexity";

function StatusCell({ row }: { row: Pick<RequestRow, "success" | "status" | "error_type"> }) {
  return row.success ? (
    <Pill tone="good">{row.status ?? 200}</Pill>
  ) : (
    <span title={row.error_type ?? undefined}>
      <Pill tone="bad">{row.status ?? "ERR"}</Pill>
    </span>
  );
}

function SortHeader({
  label,
  k,
  sort,
  order,
  onSort,
  align = "left",
}: {
  label: string;
  k: SortKey;
  sort: SortKey;
  order: "asc" | "desc";
  onSort: (k: SortKey) => void;
  align?: "left" | "right";
}) {
  const active = sort === k;
  return (
    <th className={cx("px-2 py-1.5 font-normal", align === "right" && "text-right")} aria-sort={active ? (order === "asc" ? "ascending" : "descending") : "none"}>
      <button onClick={() => onSort(k)} className={cx("inline-flex items-center gap-0.5 hover:text-ink", active && "text-ink")}>
        {label}
        {active && (order === "asc" ? <ArrowUp size={10} aria-hidden /> : <ArrowDown size={10} aria-hidden />)}
      </button>
    </th>
  );
}

function RowsTable({
  rows,
  sort,
  order,
  onSort,
  showSnippet,
}: {
  rows: RequestRow[];
  sort: SortKey;
  order: "asc" | "desc";
  onSort: (k: SortKey) => void;
  showSnippet: boolean;
}) {
  return (
    <div className="overflow-x-auto">
      <table className="w-full min-w-[860px] text-left text-[12px] tabular">
        <thead className="text-[11px] text-ink-3">
          <tr className="border-b border-line">
            <SortHeader label="Time" k="timestamp" sort={sort} order={order} onSort={onSort} />
            <th className="px-2 py-1.5 font-normal">Request</th>
            {showSnippet && <th className="px-2 py-1.5 font-normal">Prompt</th>}
            <SortHeader label="Complexity" k="complexity" sort={sort} order={order} onSort={onSort} align="right" />
            <th className="px-2 py-1.5 font-normal">Model</th>
            <th className="px-2 py-1.5 font-normal">Tier</th>
            <SortHeader label="Latency" k="latency_ms" sort={sort} order={order} onSort={onSort} align="right" />
            <SortHeader label="Cost" k="cost" sort={sort} order={order} onSort={onSort} align="right" />
            <th className="px-2 py-1.5 font-normal">Fallback</th>
            <th className="px-2 py-1.5 font-normal">Status</th>
          </tr>
        </thead>
        <tbody>
          {rows.map((r) => (
            <tr key={`${r.request_id}-${r.timestamp}`} className="border-b border-line/60 hover:bg-white/[0.02]">
              <td className="px-2 py-1.5 text-ink-2">{time(r.timestamp)}</td>
              <td className="px-2 py-1.5 font-mono text-[11px] text-ink-2" title={r.request_id}>
                {shortId(r.request_id)}
              </td>
              {showSnippet && (
                <td className="max-w-[220px] truncate px-2 py-1.5 text-ink-2" title={r.prompt_snippet ?? undefined}>
                  {r.prompt_snippet ?? <span className="text-ink-3">hidden</span>}
                </td>
              )}
              <td className="px-2 py-1.5 text-right">{r.complexity === null ? "—" : r.complexity.toFixed(3)}</td>
              <td className="px-2 py-1.5" title={r.model ?? undefined}>
                {shortModel(r.model)}
              </td>
              <td className="px-2 py-1.5">
                <TierTag tier={r.tier} />
              </td>
              <td className="px-2 py-1.5 text-right">{ms(r.latency_ms)}</td>
              <td className="px-2 py-1.5 text-right">
                {r.usage_available ? usd(r.cost) : <span className="text-ink-3" title="Provider did not report usage">n/a</span>}
              </td>
              <td className="px-2 py-1.5">{r.fallback ? <Pill tone="warn">fallback</Pill> : <span className="text-ink-3">—</span>}</td>
              <td className="px-2 py-1.5">
                <StatusCell row={r} />
              </td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

function eventToRow(e: InferenceCompletedEvent): RequestRow {
  return {
    request_id: e.request_id,
    timestamp: e.timestamp,
    prompt_snippet: e.prompt_snippet ?? null,
    complexity: e.complexity,
    model: e.model,
    tier: e.tier,
    latency_ms: e.latency_ms,
    cost: e.cost,
    usage_available: e.usage_available,
    fallback: e.fallback,
    status: e.status,
    success: e.success,
    streaming: e.streaming,
    error_type: e.error_type,
  };
}

const SORT_FIELD: Record<SortKey, keyof RequestRow> = {
  timestamp: "timestamp",
  latency_ms: "latency_ms",
  cost: "cost",
  complexity: "complexity",
};

export function sortRows(rows: RequestRow[], sort: SortKey, order: "asc" | "desc"): RequestRow[] {
  const field = SORT_FIELD[sort];
  const dir = order === "asc" ? 1 : -1;
  return [...rows].sort((a, b) => {
    const av = a[field];
    const bv = b[field];
    if (av === null || av === undefined) return 1;
    if (bv === null || bv === undefined) return -1;
    return (av < bv ? -1 : av > bv ? 1 : 0) * dir;
  });
}

const LIVE_PAGE = 25;

/** Live stream: rows come only from SSE events (bounded buffer), newest first. */
export function LiveRequestStream() {
  const events = useLiveEventsOf<InferenceCompletedEvent>("inference_completed");
  const [sort, setSort] = useState<SortKey>("timestamp");
  const [order, setOrder] = useState<"asc" | "desc">("desc");
  const [tier, setTier] = useState("");
  const [status, setStatus] = useState<"" | "ok" | "error">("");
  const [page, setPage] = useState(0);

  const rows = useMemo(() => {
    const filtered = events
      .map(eventToRow)
      .filter((r) => !tier || r.tier === tier)
      .filter((r) => !status || (status === "ok" ? r.success : !r.success));
    return sortRows(filtered, sort, order);
  }, [events, sort, order, tier, status]);
  const pages = Math.max(1, Math.ceil(rows.length / LIVE_PAGE));
  const current = Math.min(page, pages - 1);
  const showSnippet = rows.some((r) => r.prompt_snippet);

  const onSort = (k: SortKey) => {
    if (k === sort) setOrder(order === "asc" ? "desc" : "asc");
    else {
      setSort(k);
      setOrder("desc");
    }
  };

  return (
    <Panel
      title="Live request stream"
      subtitle="Server-Sent Events · newest first · in-memory buffer capped at 500 events"
      actions={
        <>
          <select aria-label="Filter by tier" className={inputClass} value={tier} onChange={(e) => { setTier(e.target.value); setPage(0); }}>
            <option value="">All tiers</option>
            <option value="fast">fast</option>
            <option value="balanced">balanced</option>
            <option value="frontier">frontier</option>
            <option value="backup">backup</option>
          </select>
          <select aria-label="Filter by status" className={inputClass} value={status} onChange={(e) => { setStatus(e.target.value as "" | "ok" | "error"); setPage(0); }}>
            <option value="">All statuses</option>
            <option value="ok">Success</option>
            <option value="error">Errors</option>
          </select>
          <Link href="/requests" className="text-[11px] text-ink-2 underline-offset-2 hover:text-ink hover:underline">
            History →
          </Link>
        </>
      }
    >
      {rows.length === 0 ? (
        <EmptyState title={events.length ? "No events match the filters" : "Waiting for live requests…"} hint="Rows appear as the gateway completes requests." />
      ) : (
        <>
          <RowsTable rows={rows.slice(current * LIVE_PAGE, (current + 1) * LIVE_PAGE)} sort={sort} order={order} onSort={onSort} showSnippet={showSnippet} />
          <Pager page={current + 1} pages={pages} total={rows.length} onPage={(p) => setPage(p - 1)} />
        </>
      )}
    </Panel>
  );
}

function Pager({ page, pages, total, onPage }: { page: number; pages: number; total: number; onPage: (p: number) => void }) {
  return (
    <div className="mt-3 flex items-center justify-between text-[11px] text-ink-2">
      <span>{total} rows</span>
      <div className="flex items-center gap-2">
        <Button onClick={() => onPage(page - 1)} disabled={page <= 1} title="Previous page">
          <ChevronLeft size={12} aria-hidden /> Prev
        </Button>
        <span className="tabular" aria-live="polite">
          Page {page} / {pages}
        </span>
        <Button onClick={() => onPage(page + 1)} disabled={page >= pages} title="Next page">
          Next <ChevronRight size={12} aria-hidden />
        </Button>
      </div>
    </div>
  );
}

/** Historical requests from PostgreSQL, server-side paginated, sorted and filtered. */
export function RequestHistory({ hours }: { hours: number }) {
  const [f, setF] = useState<RequestFilters>({ hours, page: 1, page_size: 25, sort: "timestamp", order: "desc" });
  const filters = { ...f, hours };
  const query = useRequests(filters);
  const update = (patch: Partial<RequestFilters>) => setF((prev) => ({ ...prev, page: 1, ...patch }));
  const onSort = (k: SortKey) => update(k === f.sort ? { order: f.order === "asc" ? "desc" : "asc" } : { sort: k, order: "desc" });

  return (
    <Panel
      title="Request history"
      subtitle="Persisted telemetry (PostgreSQL)"
      actions={
        <>
          <select aria-label="Filter by tier" className={inputClass} value={f.tier ?? ""} onChange={(e) => update({ tier: e.target.value || undefined })}>
            <option value="">All tiers</option>
            <option value="fast">fast</option>
            <option value="balanced">balanced</option>
            <option value="frontier">frontier</option>
            <option value="backup">backup</option>
          </select>
          <select
            aria-label="Filter by outcome"
            className={inputClass}
            value={f.success === undefined ? "" : f.success ? "ok" : "error"}
            onChange={(e) => update({ success: e.target.value === "" ? undefined : e.target.value === "ok" })}
          >
            <option value="">All statuses</option>
            <option value="ok">Success</option>
            <option value="error">Errors</option>
          </select>
          <label className="flex items-center gap-1 text-[11px] text-ink-2">
            <input type="checkbox" checked={f.fallback === true} onChange={(e) => update({ fallback: e.target.checked ? true : undefined })} />
            Fallback only
          </label>
        </>
      }
    >
      {query.isPending ? (
        <LoadingState />
      ) : query.isError ? (
        <ErrorState error={query.error} onRetry={() => void query.refetch()} />
      ) : query.data.items.length === 0 ? (
        <EmptyState title="No requests match" />
      ) : (
        <>
          <RowsTable rows={query.data.items} sort={f.sort} order={f.order} onSort={onSort} showSnippet={query.data.items.some((r) => r.prompt_snippet)} />
          <Pager
            page={query.data.page}
            pages={Math.max(1, Math.ceil(query.data.total / query.data.page_size))}
            total={query.data.total}
            onPage={(p) => setF((prev) => ({ ...prev, page: p }))}
          />
        </>
      )}
    </Panel>
  );
}
