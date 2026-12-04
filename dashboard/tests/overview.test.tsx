import { act, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";

import OverviewPage from "@/app/page";
import { LiveEventsProvider } from "@/hooks/use-live-events";

import { latency, overview } from "./fixtures";
import { FakeEventSource, mockFetch, renderWithClient } from "./helpers";

vi.mock("next/navigation", () => ({ usePathname: () => "/" }));

function renderOverview() {
  return renderWithClient(
    <LiveEventsProvider url="/stream">
      <OverviewPage />
    </LiveEventsProvider>,
  );
}

const completed = (id: string, tier: string, success = true) => ({
  request_id: `${id}-0000-0000-0000-000000000000`,
  model: `vendor/${tier}-model`,
  tier,
  complexity: 0.2,
  latency_ms: 640,
  ttft_ms: null,
  input_tokens: 10,
  output_tokens: 20,
  cost: 0.00001,
  baseline_cost: 0.0003,
  savings: 0.00029,
  usage_available: true,
  fallback: false,
  status: success ? 200 : 503,
  success,
  streaming: false,
  error_type: success ? null : "provider_unavailable",
  timestamp: "2026-12-04T10:00:00Z",
});

describe("overview (control room)", () => {
  beforeEach(() => {
    FakeEventSource.reset();
    vi.stubGlobal("EventSource", FakeEventSource);
  });

  it("shows loading states while the API is pending", () => {
    vi.stubGlobal("fetch", vi.fn(() => new Promise<Response>(() => {})));
    renderOverview();
    expect(screen.getAllByRole("status").length).toBeGreaterThan(0);
  });

  it("loads cost, distribution and latency from the API", async () => {
    mockFetch({ "admin/analytics/overview": overview(10), "admin/analytics/latency": latency(10) });
    renderOverview();
    expect(await screen.findByTestId("total-savings")).toHaveTextContent("$0.0242");
    expect(screen.getByTestId("net-savings")).toHaveTextContent("$0.0205");
    expect(screen.getByTestId("shadow-eval-cost")).toHaveTextContent("$0.0037");
    expect(screen.getByTestId("net-cost")).toHaveTextContent("$0.0049");
    expect(screen.getByTestId("actual-spend")).toHaveTextContent("$0.0012");
    expect(screen.getByText("800 ms")).toBeInTheDocument(); // p50
    expect(screen.getByText("Waiting for live requests…")).toBeInTheDocument();
  });

  it("renders empty analytics states without fake numbers", async () => {
    mockFetch({ "admin/analytics/overview": overview(0), "admin/analytics/latency": latency(0) });
    renderOverview();
    expect(await screen.findByText("No requests in this window")).toBeInTheDocument();
    expect(screen.getByText("No routed requests yet")).toBeInTheDocument();
    expect(screen.getByText("No successful requests in this window")).toBeInTheDocument();
  });

  it("flags requests without provider usage as not priced", async () => {
    mockFetch({
      "admin/analytics/overview": overview(10, {
        requests: { total: 10, successful: 10, failed: 0, with_usage: 8, without_usage: 2, fallbacks: 0, streaming: 2 },
        costs: { ...overview(10).costs, coverage: "partial" },
      }),
      "admin/analytics/latency": latency(10),
    });
    renderOverview();
    expect(await screen.findByText(/2 request\(s\) without usage/)).toBeInTheDocument();
  });

  it("shows an error state when the gateway is unreachable", async () => {
    mockFetch({
      "admin/analytics/overview": () => ({ status: 502, body: { error: { code: "gateway_unreachable", message: "Gateway unreachable" } } }),
      "admin/analytics/latency": () => ({ status: 502, body: { error: { code: "gateway_unreachable", message: "Gateway unreachable" } } }),
    });
    renderOverview();
    expect((await screen.findAllByText(/Gateway unreachable/)).length).toBeGreaterThan(0);
  });

  it("SSE events update the live table and ticker, and refresh analytics", async () => {
    const { calls } = mockFetch({ "admin/analytics/overview": overview(10), "admin/analytics/latency": latency(10) });
    renderOverview();
    await screen.findByTestId("total-savings");
    const before = calls.filter((c) => c.path === "admin/analytics/overview").length;
    const es = FakeEventSource.instances[0];
    act(() => {
      es.open();
      es.emit("inference_completed", completed("aaaaaaaa", "fast"), "10-0");
      es.emit("inference_completed", completed("bbbbbbbb", "frontier", false), "11-0");
    });
    expect(await screen.findByText("aaaaaaaa", {}, { timeout: 2000 })).toBeInTheDocument();
    expect(screen.getByText("bbbbbbbb")).toBeInTheDocument();
    expect(within(screen.getByTestId("live-ticker")).getByText("2")).toBeInTheDocument();
    await waitFor(() => expect(calls.filter((c) => c.path === "admin/analytics/overview").length).toBeGreaterThan(before));

    // Filtering the live stream.
    await userEvent.selectOptions(screen.getByLabelText("Filter by tier"), "frontier");
    expect(screen.queryByText("aaaaaaaa")).not.toBeInTheDocument();
    expect(screen.getByText("bbbbbbbb")).toBeInTheDocument();
  });
});
