"use client";

import { Activity, Gauge, ListTree, Scale, Server, SlidersHorizontal } from "lucide-react";
import Link from "next/link";
import { usePathname } from "next/navigation";
import type { ReactNode } from "react";

import { cx } from "@/components/ui/primitives";
import { useLiveEvents, type StreamStatus } from "@/hooks/use-live-events";
import { relative } from "@/lib/formatters";

const NAV = [
  { href: "/", label: "Overview", Icon: Gauge },
  { href: "/requests", label: "Requests", Icon: ListTree },
  { href: "/providers", label: "Providers", Icon: Server },
  { href: "/evaluations", label: "Shadow Evals", Icon: Scale },
  { href: "/routing", label: "Routing", Icon: Activity },
  { href: "/settings", label: "Control Room", Icon: SlidersHorizontal },
];

const STREAM_LABEL: Record<StreamStatus, { text: string; color: string }> = {
  open: { text: "Live", color: "bg-good" },
  connecting: { text: "Connecting", color: "bg-warning" },
  reconnecting: { text: "Reconnecting", color: "bg-warning" },
  unavailable: { text: "Offline", color: "bg-critical" },
};

function StreamIndicator() {
  const { status, lastEventAt } = useLiveEvents();
  const s = STREAM_LABEL[status];
  return (
    <div className="flex items-center gap-2 text-[11px] text-ink-2" data-testid="stream-status">
      <span className={cx("h-1.5 w-1.5 rounded-full", s.color)} aria-hidden />
      <span>{s.text}</span>
      {lastEventAt && <span className="text-ink-3">· last event {relative(lastEventAt / 1000)}</span>}
    </div>
  );
}

export function AppShell({ children }: { children: ReactNode }) {
  const pathname = usePathname();
  return (
    <div className="flex min-h-screen">
      <aside className="sticky top-0 hidden h-screen w-52 shrink-0 flex-col border-r border-line bg-page md:flex">
        <div className="border-b border-line px-4 py-3">
          <div className="text-[13px] font-semibold text-ink">Inference Gateway</div>
          <div className="text-[11px] text-ink-3">Control Room</div>
        </div>
        <nav className="flex flex-col gap-0.5 p-2" aria-label="Main">
          {NAV.map(({ href, label, Icon }) => {
            const active = href === "/" ? pathname === "/" : pathname.startsWith(href);
            return (
              <Link
                key={href}
                href={href}
                aria-current={active ? "page" : undefined}
                className={cx(
                  "flex items-center gap-2 rounded px-2.5 py-1.5 text-[12px]",
                  active ? "bg-white/[0.06] text-ink" : "text-ink-2 hover:bg-white/[0.03] hover:text-ink",
                )}
              >
                <Icon size={14} aria-hidden />
                {label}
              </Link>
            );
          })}
        </nav>
        <div className="mt-auto border-t border-line px-4 py-3 text-[10px] leading-relaxed text-ink-3">
          Costs are simulated from provider-reported tokens. Quality scores are AI-judge estimates.
        </div>
      </aside>
      <div className="flex min-w-0 flex-1 flex-col">
        <header className="sticky top-0 z-10 flex items-center justify-between border-b border-line bg-page/95 px-5 py-2.5 backdrop-blur">
          <nav className="flex gap-3 overflow-x-auto md:hidden" aria-label="Main (mobile)">
            {NAV.map(({ href, label }) => (
              <Link key={href} href={href} className="whitespace-nowrap text-[12px] text-ink-2">
                {label}
              </Link>
            ))}
          </nav>
          <div className="hidden text-[12px] text-ink-2 md:block">
            {NAV.find((n) => (n.href === "/" ? pathname === "/" : pathname.startsWith(n.href)))?.label}
          </div>
          <StreamIndicator />
        </header>
        <main className="flex-1 px-5 py-4">{children}</main>
      </div>
    </div>
  );
}

export function PageHeader({ title, description, actions }: { title: string; description?: string; actions?: ReactNode }) {
  return (
    <div className="mb-4 flex flex-wrap items-end justify-between gap-3">
      <div>
        <h1 className="text-[15px] font-semibold text-ink">{title}</h1>
        {description && <p className="mt-0.5 max-w-3xl text-[12px] text-ink-2">{description}</p>}
      </div>
      {actions}
    </div>
  );
}

export function WindowSelect({ hours, onChange }: { hours: number; onChange: (h: number) => void }) {
  const options = [1, 6, 24, 168];
  return (
    <div className="flex rounded border border-line-strong" role="group" aria-label="Time window">
      {options.map((h) => (
        <button
          key={h}
          onClick={() => onChange(h)}
          aria-pressed={hours === h}
          className={cx("px-2.5 py-1 text-[11px]", hours === h ? "bg-white/10 text-ink" : "text-ink-2 hover:text-ink")}
        >
          {h < 24 ? `${h}h` : `${h / 24}d`}
        </button>
      ))}
    </div>
  );
}
