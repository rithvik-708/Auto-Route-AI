"use client";

import { AlertTriangle, CheckCircle2, CircleSlash, Loader2, OctagonX, RefreshCw } from "lucide-react";
import type { ReactNode } from "react";

import { ApiError } from "@/lib/api";
import type { HealthStatus } from "@/lib/types";

export function cx(...parts: (string | false | null | undefined)[]): string {
  return parts.filter(Boolean).join(" ");
}

export function Panel({
  title,
  subtitle,
  actions,
  children,
  className,
  bodyClassName,
}: {
  title?: ReactNode;
  subtitle?: ReactNode;
  actions?: ReactNode;
  children: ReactNode;
  className?: string;
  bodyClassName?: string;
}) {
  return (
    <section className={cx("rounded-md border border-line bg-panel", className)}>
      {(title || actions) && (
        <header className="flex items-start justify-between gap-3 border-b border-line px-4 py-2.5">
          <div className="min-w-0">
            {title && <h2 className="text-[12px] font-medium uppercase tracking-wide text-ink-2">{title}</h2>}
            {subtitle && <p className="mt-0.5 text-[11px] text-ink-3">{subtitle}</p>}
          </div>
          {actions && <div className="flex shrink-0 items-center gap-2">{actions}</div>}
        </header>
      )}
      <div className={cx("p-4", bodyClassName)}>{children}</div>
    </section>
  );
}

export function Stat({
  label,
  value,
  sub,
  emphasis,
  testId,
}: {
  label: ReactNode;
  value: ReactNode;
  sub?: ReactNode;
  emphasis?: boolean;
  testId?: string;
}) {
  return (
    <div className="min-w-0" data-testid={testId}>
      <div className="text-[11px] uppercase tracking-wide text-ink-3">{label}</div>
      <div className={cx("mt-1 truncate font-medium text-ink", emphasis ? "text-2xl" : "text-lg")}>{value}</div>
      {sub && <div className="mt-0.5 text-[11px] text-ink-2">{sub}</div>}
    </div>
  );
}

const STATUS_STYLE: Record<HealthStatus, { color: string; Icon: typeof CheckCircle2 }> = {
  HEALTHY: { color: "text-good", Icon: CheckCircle2 },
  DEGRADED: { color: "text-warning", Icon: AlertTriangle },
  OPEN: { color: "text-critical", Icon: OctagonX },
  DISABLED: { color: "text-ink-3", Icon: CircleSlash },
};

/** Status always ships as icon + label, never color alone. */
export function StatusBadge({ status }: { status: HealthStatus }) {
  const { color, Icon } = STATUS_STYLE[status];
  return (
    <span className={cx("inline-flex items-center gap-1 text-[11px] font-medium", color)}>
      <Icon size={12} aria-hidden />
      {status}
    </span>
  );
}

export function Pill({ children, tone = "neutral" }: { children: ReactNode; tone?: "neutral" | "good" | "bad" | "warn" }) {
  const tones = {
    neutral: "border-line-strong text-ink-2",
    good: "border-good/40 text-good",
    bad: "border-critical/50 text-critical",
    warn: "border-warning/40 text-warning",
  };
  return <span className={cx("inline-flex items-center rounded border px-1.5 py-px text-[10px]", tones[tone])}>{children}</span>;
}

export const TIER_COLORS: Record<string, string> = {
  fast: "var(--series-1)",
  balanced: "var(--series-2)",
  frontier: "var(--series-3)",
  backup: "var(--series-4)",
};

export function TierTag({ tier }: { tier: string | null | undefined }) {
  if (!tier) return <span className="text-ink-3">—</span>;
  return (
    <span className="inline-flex items-center gap-1.5 text-ink">
      <span className="h-2 w-2 rounded-sm" style={{ background: TIER_COLORS[tier] ?? "var(--text-muted)" }} aria-hidden />
      {tier}
    </span>
  );
}

// ----------------------------------------------------------------------------- loading / empty / error
export function LoadingState({ label = "Loading", className }: { label?: string; className?: string }) {
  return (
    <div role="status" className={cx("flex items-center gap-2 py-6 text-ink-3", className)}>
      <Loader2 size={14} className="animate-spin" aria-hidden />
      {label}…
    </div>
  );
}

export function EmptyState({ title, hint }: { title: string; hint?: ReactNode }) {
  return (
    <div className="py-6 text-center">
      <div className="text-ink-2">{title}</div>
      {hint && <div className="mt-1 text-[11px] text-ink-3">{hint}</div>}
    </div>
  );
}

export function ErrorState({ error, onRetry }: { error: unknown; onRetry?: () => void }) {
  const message =
    error instanceof ApiError
      ? `${error.message}${error.code ? ` (${error.code})` : ""}`
      : error instanceof Error
        ? error.message
        : "Something went wrong";
  return (
    <div role="alert" className="flex items-start justify-between gap-3 rounded border border-critical/30 bg-critical/5 p-3">
      <div className="flex items-start gap-2 text-[12px] text-ink">
        <AlertTriangle size={14} className="mt-0.5 shrink-0 text-critical" aria-hidden />
        <span>{message}</span>
      </div>
      {onRetry && (
        <button onClick={onRetry} className="inline-flex shrink-0 items-center gap-1 text-[11px] text-ink-2 hover:text-ink">
          <RefreshCw size={12} aria-hidden /> Retry
        </button>
      )}
    </div>
  );
}

interface QueryLike<T> {
  data: T | undefined;
  isPending: boolean;
  isError: boolean;
  error: unknown;
  refetch: () => unknown;
}

/** Renders loading / error / empty states for a query, then the children with data. */
export function QueryState<T>({
  query,
  isEmpty,
  empty,
  children,
  loadingLabel,
}: {
  query: QueryLike<T>;
  isEmpty?: (data: T) => boolean;
  empty?: ReactNode;
  children: (data: T) => ReactNode;
  loadingLabel?: string;
}) {
  if (query.isPending) return <LoadingState label={loadingLabel} />;
  if (query.isError || query.data === undefined)
    return <ErrorState error={query.error} onRetry={() => void query.refetch()} />;
  if (isEmpty?.(query.data)) return <>{empty ?? <EmptyState title="No data yet" />}</>;
  return <>{children(query.data)}</>;
}

export function Button({
  children,
  onClick,
  disabled,
  variant = "default",
  type = "button",
  title,
}: {
  children: ReactNode;
  onClick?: () => void;
  disabled?: boolean;
  variant?: "default" | "danger" | "primary";
  type?: "button" | "submit";
  title?: string;
}) {
  const variants = {
    default: "border-line-strong text-ink hover:bg-white/5",
    primary: "border-s1/60 bg-s1/15 text-ink hover:bg-s1/25",
    danger: "border-critical/60 bg-critical/10 text-ink hover:bg-critical/20",
  };
  return (
    <button
      type={type}
      onClick={onClick}
      disabled={disabled}
      title={title}
      className={cx(
        "inline-flex items-center gap-1.5 rounded border px-2.5 py-1 text-[12px] font-medium disabled:cursor-not-allowed disabled:opacity-40",
        variants[variant],
      )}
    >
      {children}
    </button>
  );
}

export const inputClass =
  "rounded border border-line-strong bg-panel-2 px-2 py-1 text-[12px] text-ink focus:border-s1 focus:outline-none";
