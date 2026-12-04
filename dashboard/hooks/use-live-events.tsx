"use client";

// One shared EventSource for the whole dashboard.
// * Native EventSource reconnects on network errors and sends Last-Event-ID, so the gateway
//   replays missed events. If the server answers with an error status the browser gives up;
//   we then reconnect ourselves after a delay (resuming from the last seen ID).
// * Events are buffered for 300 ms and applied in one state update; affected queries are
//   invalidated instead of polling.
// * History in memory is bounded (MAX_LIVE_EVENTS).

import { useQueryClient } from "@tanstack/react-query";
import { createContext, useContext, useEffect, useMemo, useRef, useState, type ReactNode } from "react";

import { EVENT_STREAM_URL, EVENT_TYPES, parseEvent, pushBounded, queriesAffectedBy, type LiveEvent } from "@/lib/events";

export type StreamStatus = "connecting" | "open" | "reconnecting" | "unavailable";

interface LiveEventsValue {
  events: LiveEvent[];
  status: StreamStatus;
  lastEventAt: number | null;
}

const LiveEventsContext = createContext<LiveEventsValue>({ events: [], status: "connecting", lastEventAt: null });

const FLUSH_MS = 300;
const RECONNECT_MS = 5000;

export function LiveEventsProvider({ children, url = EVENT_STREAM_URL }: { children: ReactNode; url?: string }) {
  const queryClient = useQueryClient();
  const [events, setEvents] = useState<LiveEvent[]>([]);
  const [status, setStatus] = useState<StreamStatus>("connecting");
  const [lastEventAt, setLastEventAt] = useState<number | null>(null);
  const lastIdRef = useRef<string | null>(null);

  useEffect(() => {
    if (typeof window === "undefined" || typeof window.EventSource === "undefined") {
      const t = setTimeout(() => setStatus("unavailable"), 0);
      return () => clearTimeout(t);
    }
    let source: EventSource | null = null;
    let pending: LiveEvent[] = [];
    const stale = new Set<string>();
    let flushTimer: ReturnType<typeof setTimeout> | null = null;
    let reconnectTimer: ReturnType<typeof setTimeout> | null = null;
    let disposed = false;

    const flush = () => {
      flushTimer = null;
      if (pending.length) {
        const batch = pending;
        pending = [];
        setEvents((prev) => pushBounded(prev, batch));
        setLastEventAt(Date.now());
      }
      for (const key of stale) void queryClient.invalidateQueries({ queryKey: [key] });
      stale.clear();
    };

    const onMessage = (e: MessageEvent<string>) => {
      const ev = parseEvent(e.lastEventId, e.data);
      if (!ev) return;
      lastIdRef.current = e.lastEventId || lastIdRef.current;
      pending.push(ev);
      for (const key of queriesAffectedBy(ev.event)) stale.add(key);
      flushTimer ??= setTimeout(flush, FLUSH_MS);
    };

    const connect = () => {
      if (disposed) return;
      const resume = lastIdRef.current ? `?last_event_id=${encodeURIComponent(lastIdRef.current)}` : "";
      source = new EventSource(url + resume);
      for (const type of EVENT_TYPES) source.addEventListener(type, onMessage as EventListener);
      source.onmessage = onMessage;
      source.onopen = () => setStatus("open");
      source.onerror = () => {
        if (!source || source.readyState === EventSource.CLOSED) {
          setStatus("reconnecting");
          source?.close();
          reconnectTimer = setTimeout(connect, RECONNECT_MS);
        } else {
          setStatus("reconnecting"); // browser is retrying on its own
        }
      };
    };

    connect();
    return () => {
      disposed = true;
      source?.close();
      if (flushTimer) clearTimeout(flushTimer);
      if (reconnectTimer) clearTimeout(reconnectTimer);
    };
  }, [url, queryClient]);

  const value = useMemo(() => ({ events, status, lastEventAt }), [events, status, lastEventAt]);
  return <LiveEventsContext.Provider value={value}>{children}</LiveEventsContext.Provider>;
}

export function useLiveEvents(): LiveEventsValue {
  return useContext(LiveEventsContext);
}

export function useLiveEventsOf<T extends LiveEvent>(type: LiveEvent["event"]): T[] {
  const { events } = useLiveEvents();
  return useMemo(() => events.filter((e) => e.event === type) as T[], [events, type]);
}
