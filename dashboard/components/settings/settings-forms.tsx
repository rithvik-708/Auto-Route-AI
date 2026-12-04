"use client";

import { FlaskConical, Power, Square } from "lucide-react";
import { useEffect, useState, type FormEvent } from "react";

import { Button, Panel, Pill, QueryState, Stat, inputClass } from "@/components/ui/primitives";
import { useProviders } from "@/hooks/use-providers";
import {
  useChaos,
  useEvalQueue,
  useInjectChaos,
  useRouting,
  useSetAdaptive,
  useSetThreshold,
  useShadowConfig,
  useStopChaos,
  useUpdateShadowConfig,
} from "@/hooks/use-telemetry";
import { ApiError } from "@/lib/api";
import { num } from "@/lib/formatters";

function errorText(e: unknown): string | null {
  if (!e) return null;
  if (e instanceof ApiError) return e.message;
  return e instanceof Error ? e.message : "Request failed";
}

function MutationError({ error }: { error: unknown }) {
  const text = errorText(error);
  return text ? (
    <p role="alert" className="text-[11px] text-critical">
      {text}
    </p>
  ) : null;
}

function useNow(intervalMs = 1000) {
  // null until mounted: reading the clock during render would break prerendering.
  const [now, setNow] = useState<number | null>(null);
  useEffect(() => {
    const first = setTimeout(() => setNow(Date.now()), 0);
    const t = setInterval(() => setNow(Date.now()), intervalMs);
    return () => {
      clearTimeout(first);
      clearInterval(t);
    };
  }, [intervalMs]);
  return now;
}

// ----------------------------------------------------------------------------- chaos
export function ChaosPanel() {
  const providers = useProviders(1);
  const chaos = useChaos();
  const inject = useInjectChaos();
  const stop = useStopChaos();
  const now = useNow();
  const [model, setModel] = useState("");
  const [failure, setFailure] = useState<"429" | "503" | "timeout">("503");
  const [duration, setDuration] = useState(60);

  const models = providers.data?.providers.map((p) => p.model) ?? [];
  const selected = model || models[0] || "";
  const disabled = chaos.data ? !chaos.data.chaos_enabled : false;

  const submit = (e: FormEvent) => {
    e.preventDefault();
    if (!selected) return;
    inject.mutate({ model: selected, failure_type: failure, duration_seconds: duration });
  };

  return (
    <Panel title="Chaos testing" subtitle="Inject simulated provider failures to exercise circuit breakers and fallback">
      {disabled && (
        <p className="mb-3 text-[12px] text-warning">Chaos is disabled on the gateway (GATEWAY_CHAOS_ENABLED=false).</p>
      )}
      <form onSubmit={submit} className="flex flex-wrap items-end gap-3" aria-label="Inject chaos">
        <label className="flex flex-col gap-1 text-[11px] text-ink-3">
          Model
          <select className={inputClass} value={selected} onChange={(e) => setModel(e.target.value)} aria-label="Model">
            {models.map((m) => (
              <option key={m} value={m}>
                {m}
              </option>
            ))}
          </select>
        </label>
        <label className="flex flex-col gap-1 text-[11px] text-ink-3">
          Failure type
          <select className={inputClass} value={failure} onChange={(e) => setFailure(e.target.value as typeof failure)} aria-label="Failure type">
            <option value="503">HTTP 503</option>
            <option value="429">HTTP 429</option>
            <option value="timeout">Timeout</option>
          </select>
        </label>
        <label className="flex flex-col gap-1 text-[11px] text-ink-3">
          Duration (s)
          <input
            className={`${inputClass} w-24`}
            type="number"
            min={1}
            max={3600}
            value={duration}
            onChange={(e) => setDuration(Math.max(1, Number(e.target.value) || 1))}
            aria-label="Duration in seconds"
          />
        </label>
        <Button type="submit" variant="danger" disabled={!selected || disabled || inject.isPending}>
          <FlaskConical size={12} aria-hidden /> SIMULATE FAILURE
        </Button>
      </form>
      <MutationError error={inject.error ?? stop.error} />

      <div className="mt-4 border-t border-line pt-3">
        <div className="mb-2 text-[11px] uppercase tracking-wide text-ink-3">Active injections</div>
        <QueryState
          query={chaos}
          isEmpty={(c) => c.active.length === 0}
          empty={<p className="text-[12px] text-ink-3">No active chaos.</p>}
        >
          {(c) => (
            <ul className="flex flex-col gap-2" data-testid="active-chaos">
              {c.active.map((r) => {
                const left = now === null ? r.remaining_seconds : Math.max(0, Math.round(r.expires_at - now / 1000));
                return (
                  <li key={r.model} className="flex items-center justify-between gap-3 text-[12px]">
                    <span className="min-w-0 truncate font-mono text-[11px]">{r.model}</span>
                    <span className="flex shrink-0 items-center gap-3">
                      <Pill tone="warn">{r.failure_type}</Pill>
                      <span className="w-16 text-right text-ink-2 tabular">{left}s left</span>
                      <Button onClick={() => stop.mutate(r.model)} disabled={stop.isPending}>
                        <Square size={11} aria-hidden /> STOP CHAOS
                      </Button>
                    </span>
                  </li>
                );
              })}
            </ul>
          )}
        </QueryState>
      </div>
    </Panel>
  );
}

// ----------------------------------------------------------------------------- threshold
export function ThresholdControls() {
  const routing = useRouting();
  const setThreshold = useSetThreshold();
  const setAdaptive = useSetAdaptive();
  const [value, setValue] = useState<string>("");
  const [reason, setReason] = useState("");

  return (
    <Panel title="Routing threshold" subtitle="A manual value pins the threshold until adaptive mode is re-enabled">
      <QueryState query={routing}>
        {(r) => {
          const parsed = Number(value);
          const valid = value !== "" && Number.isFinite(parsed) && parsed >= 0 && parsed <= 1;
          return (
            <div className="flex flex-col gap-3">
              <div className="flex items-center gap-4">
                <Stat label="Current" value={r.current_threshold.toFixed(2)} />
                <Stat
                  label="Mode"
                  value={r.mode === "manual" ? <Pill tone="warn">manual</Pill> : <Pill tone="good">adaptive</Pill>}
                />
              </div>
              <form
                className="flex flex-wrap items-end gap-3"
                aria-label="Set manual threshold"
                onSubmit={(e) => {
                  e.preventDefault();
                  if (valid) setThreshold.mutate({ threshold: parsed, reason: reason.trim() || undefined });
                }}
              >
                <label className="flex flex-col gap-1 text-[11px] text-ink-3">
                  Threshold (0–1)
                  <input
                    className={`${inputClass} w-24`}
                    type="number"
                    step={0.01}
                    min={0}
                    max={1}
                    placeholder={r.current_threshold.toFixed(2)}
                    value={value}
                    onChange={(e) => setValue(e.target.value)}
                    aria-label="Threshold value"
                  />
                </label>
                <label className="flex flex-1 flex-col gap-1 text-[11px] text-ink-3">
                  Reason (optional)
                  <input
                    className={inputClass}
                    maxLength={200}
                    value={reason}
                    onChange={(e) => setReason(e.target.value)}
                    aria-label="Reason"
                  />
                </label>
                <Button type="submit" variant="primary" disabled={!valid || setThreshold.isPending}>
                  Set manual
                </Button>
              </form>
              {value !== "" && !valid && <p className="text-[11px] text-critical">Enter a value between 0 and 1.</p>}
              {valid && (parsed < r.threshold_bounds[0] || parsed > r.threshold_bounds[1]) && (
                <p className="text-[11px] text-warning">
                  Outside the adaptive bounds ({r.threshold_bounds[0]}–{r.threshold_bounds[1]}); allowed for a manual override.
                </p>
              )}
              <div>
                <Button
                  onClick={() => setAdaptive.mutate(r.mode === "manual")}
                  disabled={setAdaptive.isPending}
                >
                  <Power size={12} aria-hidden /> {r.mode === "manual" ? "Return to adaptive mode" : "Switch to manual (freeze)"}
                </Button>
              </div>
              <MutationError error={setThreshold.error ?? setAdaptive.error} />
            </div>
          );
        }}
      </QueryState>
    </Panel>
  );
}

// ----------------------------------------------------------------------------- shadow-eval
export function ShadowEvalControls() {
  const config = useShadowConfig();
  const queue = useEvalQueue();
  const update = useUpdateShadowConfig();
  const [rate, setRate] = useState<string>("");

  return (
    <Panel title="Shadow evaluation" subtitle="Changes apply to new requests immediately (stored in Redis)">
      <QueryState query={config}>
        {(c) => {
          const pct = Number(rate);
          const validRate = rate !== "" && Number.isFinite(pct) && pct >= 0 && pct <= 100;
          return (
            <div className="flex flex-col gap-4">
              <div className="grid grid-cols-2 gap-4 md:grid-cols-4">
                <Stat label="Sampling" value={c.enabled ? `${(c.sample_rate * 100).toFixed(0)}%` : "off"} />
                <Stat label="Workers" value={c.worker_running ? (c.paused ? "paused" : `${c.worker_concurrency} running`) : "stopped"} />
                <Stat
                  label="Queue"
                  value={queue.data?.available ? num((queue.data.queued ?? 0) + (queue.data.in_flight ?? 0)) : "—"}
                  sub={`capacity ${num(c.queue_capacity)}`}
                />
                <Stat label="Judge" value={<span className="font-mono text-[12px]">{c.judge_model ?? "—"}</span>} />
              </div>
              <div className="flex flex-wrap items-end gap-3">
                <Button onClick={() => update.mutate({ enabled: !c.enabled })} disabled={update.isPending}>
                  <Power size={12} aria-hidden /> {c.enabled ? "Disable sampling" : "Enable sampling"}
                </Button>
                <Button onClick={() => update.mutate({ paused: !c.paused })} disabled={update.isPending}>
                  {c.paused ? "Resume workers" : "Pause workers"}
                </Button>
                <form
                  className="flex items-end gap-2"
                  aria-label="Set sample rate"
                  onSubmit={(e) => {
                    e.preventDefault();
                    if (validRate) update.mutate({ sample_rate: pct / 100 });
                  }}
                >
                  <label className="flex flex-col gap-1 text-[11px] text-ink-3">
                    Sample rate (%)
                    <input
                      className={`${inputClass} w-24`}
                      type="number"
                      min={0}
                      max={100}
                      step={1}
                      placeholder={(c.sample_rate * 100).toFixed(0)}
                      value={rate}
                      onChange={(e) => setRate(e.target.value)}
                      aria-label="Sample rate percent"
                    />
                  </label>
                  <Button type="submit" variant="primary" disabled={!validRate || update.isPending}>
                    Apply
                  </Button>
                </form>
              </div>
              <MutationError error={update.error} />
              <p className="text-[11px] text-ink-3">
                Eligible tiers: {c.eligible_tiers.join(", ") || "—"} · max attempts {c.max_attempts} · payload storage{" "}
                {c.store_payloads ? "on" : "off"} · retention {c.retention_days}d · config source {c.source}
              </p>
            </div>
          );
        }}
      </QueryState>
    </Panel>
  );
}

