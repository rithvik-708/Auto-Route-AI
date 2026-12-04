import { act, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { LiveEventsProvider, useLiveEvents } from "@/hooks/use-live-events";

import { FakeEventSource, newClient, renderWithClient } from "./helpers";

function Probe() {
  const { events, status } = useLiveEvents();
  return (
    <div>
      <span data-testid="status">{status}</span>
      <span data-testid="count">{events.length}</span>
      <span data-testid="first">{events[0]?.id ?? ""}</span>
    </div>
  );
}

describe("LiveEventsProvider", () => {
  beforeEach(() => {
    vi.useFakeTimers();
    FakeEventSource.reset();
    vi.stubGlobal("EventSource", FakeEventSource);
  });
  afterEach(() => vi.useRealTimers());

  it("opens one stream, batches events and invalidates affected queries", async () => {
    const client = newClient();
    const spy = vi.spyOn(client, "invalidateQueries");
    renderWithClient(
      <LiveEventsProvider url="/stream">
        <Probe />
      </LiveEventsProvider>,
      client,
    );
    expect(FakeEventSource.instances).toHaveLength(1);
    const es = FakeEventSource.instances[0];
    act(() => es.open());
    expect(screen.getByTestId("status")).toHaveTextContent("open");

    act(() => {
      es.emit("inference_completed", { request_id: "r1" }, "1-0");
      es.emit("threshold_adjusted", { new_threshold: 0.5 }, "2-0");
    });
    // Nothing applied until the flush window passes.
    expect(screen.getByTestId("count")).toHaveTextContent("0");
    await act(async () => {
      vi.advanceTimersByTime(350);
    });
    expect(screen.getByTestId("count")).toHaveTextContent("2");
    expect(screen.getByTestId("first")).toHaveTextContent("2-0");
    const keys = spy.mock.calls.map((c) => (c[0] as { queryKey: string[] }).queryKey[0]);
    expect(keys).toEqual(expect.arrayContaining(["overview", "requests", "routing", "routing-history"]));
  });

  it("ignores malformed events", async () => {
    renderWithClient(
      <LiveEventsProvider url="/stream">
        <Probe />
      </LiveEventsProvider>,
    );
    const es = FakeEventSource.instances[0];
    act(() => {
      es.listeners.get("inference_completed")?.forEach((fn) => fn(new MessageEvent("x", { data: "{oops", lastEventId: "9-0" })));
    });
    await act(async () => {
      vi.advanceTimersByTime(350);
    });
    expect(screen.getByTestId("count")).toHaveTextContent("0");
  });

  it("reconnects after the server closes the stream, resuming from the last event id", async () => {
    renderWithClient(
      <LiveEventsProvider url="/stream">
        <Probe />
      </LiveEventsProvider>,
    );
    const first = FakeEventSource.instances[0];
    act(() => {
      first.open();
      first.emit("shadow_eval_queued", { request_id: "r1" }, "5-1");
    });
    act(() => first.fail(true));
    expect(screen.getByTestId("status")).toHaveTextContent("reconnecting");
    expect(first.readyState).toBe(2);
    await act(async () => {
      vi.advanceTimersByTime(5000);
    });
    expect(FakeEventSource.instances).toHaveLength(2);
    expect(FakeEventSource.instances[1].url).toBe("/stream?last_event_id=5-1");
  });

  it("lets the browser retry transient errors itself", () => {
    renderWithClient(
      <LiveEventsProvider url="/stream">
        <Probe />
      </LiveEventsProvider>,
    );
    act(() => FakeEventSource.instances[0].fail(false));
    expect(screen.getByTestId("status")).toHaveTextContent("reconnecting");
    act(() => {
      vi.advanceTimersByTime(10_000);
    });
    expect(FakeEventSource.instances).toHaveLength(1);
  });

  it("closes the stream on unmount", () => {
    const { unmount } = renderWithClient(
      <LiveEventsProvider url="/stream">
        <Probe />
      </LiveEventsProvider>,
    );
    unmount();
    expect(FakeEventSource.instances[0].readyState).toBe(2);
  });
});
