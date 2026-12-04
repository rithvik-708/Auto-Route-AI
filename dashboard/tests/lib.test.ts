import { describe, expect, it, vi } from "vitest";

import { sortRows } from "@/components/requests/request-tables";
import { ApiError, api, buildUrl } from "@/lib/api";
import { MAX_LIVE_EVENTS, parseEvent, pushBounded, queriesAffectedBy } from "@/lib/events";
import { ms, ratio, relative, score, shortModel, usd } from "@/lib/formatters";
import type { RequestRow } from "@/lib/types";

import { mockFetch } from "./helpers";

describe("api client", () => {
  it("builds proxy URLs and drops empty query values", () => {
    expect(buildUrl("/admin/evaluations", { page: 2, model: "", status: undefined, ok: false })).toBe(
      "/api/gateway/admin/evaluations?page=2&ok=false",
    );
  });

  it("surfaces the gateway error envelope as ApiError", async () => {
    mockFetch({ "admin/routing": () => ({ status: 429, body: { error: { code: "admin_rate_limited", message: "Slow down" } } }) });
    const err = await api.get("admin/routing").catch((e: unknown) => e);
    expect(err).toBeInstanceOf(ApiError);
    expect(err).toMatchObject({ status: 429, code: "admin_rate_limited", message: "Slow down" });
  });

  it("handles a non-JSON error body", async () => {
    vi.stubGlobal("fetch", vi.fn(async () => new Response("<html>bad gateway</html>", { status: 502 })));
    await expect(api.get("admin/routing")).rejects.toMatchObject({ status: 502, code: "http_502" });
  });

  it("sends JSON bodies for mutations", async () => {
    const { calls } = mockFetch({ "PATCH admin/routing/threshold": { ok: true } });
    await api.patch("admin/routing/threshold", { threshold: 0.4 });
    expect(calls[0]).toMatchObject({ method: "PATCH", body: { threshold: 0.4 } });
  });
});

describe("events", () => {
  it("parses known events and rejects unknown or malformed ones", () => {
    expect(parseEvent("1-0", JSON.stringify({ event: "threshold_adjusted", new_threshold: 0.5 }), 5)).toMatchObject({
      id: "1-0",
      event: "threshold_adjusted",
      receivedAt: 5,
    });
    expect(parseEvent("2-0", JSON.stringify({ event: "made_up" }))).toBeNull();
    expect(parseEvent("3-0", "{not json")).toBeNull();
  });

  it("keeps the buffer bounded, newest first", () => {
    let list: number[] = [];
    for (let i = 0; i < MAX_LIVE_EVENTS + 50; i += 10) list = pushBounded(list, Array.from({ length: 10 }, (_, k) => i + k));
    expect(list).toHaveLength(MAX_LIVE_EVENTS);
    expect(list[0]).toBe(MAX_LIVE_EVENTS + 49);
  });

  it("maps events to the queries they make stale", () => {
    expect(queriesAffectedBy("threshold_adjusted")).toEqual(["routing", "routing-history"]);
    expect(queriesAffectedBy("shadow_eval_completed")).toContain("eval-summary");
    expect(queriesAffectedBy("inference_started")).toEqual([]);
  });
});

describe("formatters", () => {
  it("formats missing values as a dash, never zero", () => {
    expect(usd(null)).toBe("—");
    expect(ms(undefined)).toBe("—");
    expect(ratio(null)).toBe("—");
    expect(score(null)).toBe("—");
  });

  it("formats numbers", () => {
    expect(usd(0.000123)).toBe("$0.000123");
    expect(ms(1500)).toBe("1.50 s");
    expect(ratio(0.125)).toBe("12.5%");
    expect(shortModel("vendor/some-model")).toBe("some-model");
    expect(relative("2026-01-01T00:00:00Z", Date.parse("2026-01-01T00:02:00Z"))).toBe("2m ago");
  });
});

describe("sortRows", () => {
  const row = (id: string, latency: number | null): RequestRow => ({
    request_id: id,
    timestamp: null,
    prompt_snippet: null,
    complexity: null,
    model: null,
    tier: null,
    latency_ms: latency,
    cost: null,
    usage_available: false,
    fallback: false,
    status: 200,
    success: true,
    streaming: false,
    error_type: null,
  });
  it("sorts both directions and keeps nulls last", () => {
    const rows = [row("a", 30), row("b", null), row("c", 10)];
    expect(sortRows(rows, "latency_ms", "asc").map((r) => r.request_id)).toEqual(["c", "a", "b"]);
    expect(sortRows(rows, "latency_ms", "desc").map((r) => r.request_id)).toEqual(["a", "c", "b"]);
  });
});
