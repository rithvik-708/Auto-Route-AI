import { fireEvent, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it } from "vitest";

import { EvaluationDrawer, EvaluationHistory, EvaluationSummaryPanels } from "@/components/evaluations/evaluation-views";
import { ProviderGrid } from "@/components/providers/provider-grid";
import { RoutingStatePanel, ThresholdHistoryPanels } from "@/components/routing/routing-views";
import { ChaosPanel, ShadowEvalControls, ThresholdControls } from "@/components/settings/settings-forms";

import { evaluation, provider, routing, shadowConfig, summary } from "./fixtures";
import { mockFetch, renderWithClient } from "./helpers";

describe("provider health", () => {
  it("renders each provider's status with a text label", async () => {
    mockFetch({
      "admin/providers/metrics": {
        window_hours: 24,
        history_available: false,
        providers: [
          provider(),
          provider({ model: "vendor/frontier", tier: "frontier", status: "OPEN", circuit_state: "OPEN" }),
        ],
      },
    });
    renderWithClient(<ProviderGrid hours={24} />);
    const open = await screen.findByTestId("provider-vendor/frontier");
    expect(within(open).getByText("OPEN")).toBeInTheDocument();
    expect(within(screen.getByTestId("provider-vendor/fast-model")).getByText("HEALTHY")).toBeInTheDocument();
    expect(screen.getByText(/Historical metrics need PostgreSQL/)).toBeInTheDocument();
  });

  it("shows an error state with retry when the API fails", async () => {
    mockFetch({ "admin/providers/metrics": () => ({ status: 503, body: { error: { code: "x", message: "Gateway down" } } }) });
    renderWithClient(<ProviderGrid hours={24} />);
    expect(await screen.findByText(/Gateway down/)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /retry/i })).toBeInTheDocument();
  });
});

describe("evaluations", () => {
  it("labels scores as an AI judge estimate and flags insufficient data", async () => {
    mockFetch({ "admin/evaluations/summary": summary() });
    renderWithClient(<EvaluationSummaryPanels hours={24} />);
    expect(await screen.findByText("AI judge estimate")).toBeInTheDocument();
    expect(screen.getByTestId("eval-count")).toHaveTextContent("estimate needs 20+");
    expect(screen.getByText("3.67 / 5")).toBeInTheDocument();
    expect(screen.getByText("No completed evaluations yet")).toBeInTheDocument();
  });

  it("paginates and filters history through the API", async () => {
    const { calls } = mockFetch({
      "admin/evaluations": (url: URL) => ({
        body: { page: Number(url.searchParams.get("page")), page_size: 20, total: 45, items: [evaluation()] },
      }),
    });
    renderWithClient(<EvaluationHistory />);
    await screen.findByText("1 / 3", { exact: false });
    await userEvent.click(screen.getByRole("button", { name: "Next" }));
    await waitFor(() => expect(calls.at(-1)?.url.searchParams.get("page")).toBe("2"));
    await userEvent.selectOptions(screen.getByLabelText("Filter by status"), "failed");
    await waitFor(() => {
      const last = calls.at(-1)!.url.searchParams;
      expect(last.get("status")).toBe("failed");
      expect(last.get("page")).toBe("1");
    });
  });

  it("drawer shows the breakdown, reasoning and the not-human-verified note", async () => {
    mockFetch({ "admin/evaluations/req-1": evaluation({ request_id: "req-1", needs_stronger_model: true }) });
    renderWithClient(<EvaluationDrawer requestId="req-1" onClose={() => {}} />);
    expect(await screen.findByText("Accurate and concise.")).toBeInTheDocument();
    expect(screen.getByText(/Not human-verified/)).toBeInTheDocument();
    expect(screen.getByText("Stronger model recommended")).toBeInTheDocument();
    expect(screen.getByText(/are not stored/)).toBeInTheDocument();
  });
});

describe("routing", () => {
  it("renders the backend-generated explanation and mode", async () => {
    mockFetch({ "admin/routing": routing({ mode: "manual" }) });
    renderWithClient(<RoutingStatePanel />);
    expect(await screen.findByTestId("routing-explanation")).toHaveTextContent("Only 0 of 20 required evaluations");
    expect(screen.getByText("manual override")).toBeInTheDocument();
    expect(screen.getByTestId("current-threshold")).toHaveTextContent("0.55");
  });
});

describe("routing history", () => {
  it("lists adjustments newest first from the chronological API response", async () => {
    const change = (id: number, prev: number, next: number, at: string) => ({
      id,
      previous_threshold: prev,
      new_threshold: next,
      rolling_quality_score: 3.5,
      evaluation_count: 20,
      adjustment_reason: `change ${id}`,
      source: "adaptive",
      controller_version: "step-hysteresis-v1",
      created_at: at,
    });
    const { calls } = mockFetch({
      "admin/routing/history": {
        items: [change(1, 0.55, 0.45, "2026-12-04T10:00:00Z"), change(2, 0.45, 0.4, "2026-12-04T11:00:00Z")],
      },
    });
    renderWithClient(<ThresholdHistoryPanels />);
    const rows = within(await screen.findByTestId("adjustment-log")).getAllByRole("row");
    expect(rows[1]).toHaveTextContent("change 2");
    expect(rows[2]).toHaveTextContent("change 1");
    expect(calls[0].url.searchParams.get("limit")).toBe("500");
  });
});

describe("controls", () => {
  it("injects chaos with the selected model, type and duration", async () => {
    const { calls } = mockFetch({
      "admin/providers/metrics": { window_hours: 1, history_available: true, providers: [provider(), provider({ model: "vendor/b" })] },
      "admin/chaos": { chaos_enabled: true, active: [] },
      "POST admin/chaos": { ok: true },
    });
    renderWithClient(<ChaosPanel />);
    await screen.findByRole("option", { name: "vendor/b" });
    await userEvent.selectOptions(screen.getByLabelText("Model"), "vendor/b");
    await userEvent.selectOptions(screen.getByLabelText("Failure type"), "timeout");
    fireEvent.change(screen.getByLabelText("Duration in seconds"), { target: { value: "30" } });
    await userEvent.click(screen.getByRole("button", { name: /SIMULATE FAILURE/ }));
    await waitFor(() => expect(calls.find((c) => c.method === "POST")).toBeDefined());
    expect(calls.find((c) => c.method === "POST")?.body).toEqual({
      model: "vendor/b",
      failure_type: "timeout",
      duration_seconds: 30,
      enabled: true,
    });
  });

  it("lists active chaos and stops it", async () => {
    const now = Date.now() / 1000;
    const { calls } = mockFetch({
      "admin/providers/metrics": { window_hours: 1, history_available: true, providers: [provider()] },
      "admin/chaos": {
        chaos_enabled: true,
        active: [{ model: "vendor/fast-model", failure_type: "503", enabled: true, created_at: now, expires_at: now + 40, remaining_seconds: 40 }],
      },
      "DELETE admin/chaos/vendor/fast-model": { ok: true },
    });
    renderWithClient(<ChaosPanel />);
    const list = await screen.findByTestId("active-chaos");
    expect(within(list).getByText(/s left/)).toBeInTheDocument();
    await userEvent.click(within(list).getByRole("button", { name: /STOP CHAOS/ }));
    await waitFor(() => expect(calls.some((c) => c.method === "DELETE")).toBe(true));
  });

  it("disables chaos submission when the gateway has chaos off", async () => {
    mockFetch({
      "admin/providers/metrics": { window_hours: 1, history_available: true, providers: [provider()] },
      "admin/chaos": { chaos_enabled: false, active: [] },
    });
    renderWithClient(<ChaosPanel />);
    expect(await screen.findByText(/Chaos is disabled/)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /SIMULATE FAILURE/ })).toBeDisabled();
  });

  it("validates and sends a manual threshold, and shows API errors", async () => {
    const { calls } = mockFetch({
      "admin/routing": routing(),
      "PATCH admin/routing/threshold": () => ({ status: 429, body: { error: { code: "admin_rate_limited", message: "Too many admin requests" } } }),
    });
    renderWithClient(<ThresholdControls />);
    const input = await screen.findByLabelText("Threshold value");
    await userEvent.type(input, "1.5");
    expect(screen.getByText(/between 0 and 1/)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Set manual" })).toBeDisabled();
    await userEvent.clear(input);
    await userEvent.type(input, "0.4");
    await userEvent.click(screen.getByRole("button", { name: "Set manual" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("Too many admin requests");
    expect(calls.find((c) => c.method === "PATCH")?.body).toEqual({ threshold: 0.4, reason: "Manual override" });
  });

  it("returns to adaptive mode from manual", async () => {
    const { calls } = mockFetch({
      "admin/routing": routing({ mode: "manual" }),
      "POST admin/routing/adaptive-mode": routing(),
    });
    renderWithClient(<ThresholdControls />);
    await userEvent.click(await screen.findByRole("button", { name: /Return to adaptive mode/ }));
    await waitFor(() => expect(calls.find((c) => c.method === "POST")?.body).toEqual({ enabled: true }));
  });

  it("freezes the threshold by switching adaptive mode off", async () => {
    const { calls } = mockFetch({
      "admin/routing": routing(),
      "POST admin/routing/adaptive-mode": routing({ mode: "manual" }),
    });
    renderWithClient(<ThresholdControls />);
    await userEvent.click(await screen.findByRole("button", { name: /Switch to manual/ }));
    await waitFor(() => expect(calls.find((c) => c.method === "POST")?.body).toEqual({ enabled: false }));
  });

  it("converts the sample-rate percentage to a fraction and toggles pause", async () => {
    const { calls } = mockFetch({
      "admin/shadow-eval/config": shadowConfig(),
      "admin/evaluations/queue": { available: true, queued: 3, in_flight: 1 },
      "PATCH admin/shadow-eval/config": shadowConfig(),
    });
    renderWithClient(<ShadowEvalControls />);
    await userEvent.type(await screen.findByLabelText("Sample rate percent"), "25");
    await userEvent.click(screen.getByRole("button", { name: "Apply" }));
    await waitFor(() => expect(calls.find((c) => c.method === "PATCH")?.body).toEqual({ sample_rate: 0.25 }));
    await userEvent.click(screen.getByRole("button", { name: "Pause workers" }));
    await waitFor(() => expect(calls.filter((c) => c.method === "PATCH").at(-1)?.body).toEqual({ paused: true }));
  });
});
