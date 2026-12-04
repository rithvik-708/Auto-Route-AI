// @vitest-environment node
import { NextRequest } from "next/server";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { DELETE, GET, POST } from "@/app/api/gateway/[...path]/route";
import { proxy } from "@/proxy";

const ctx = (...path: string[]) => ({ params: Promise.resolve({ path }) });

describe("gateway proxy route", () => {
  let upstream: ReturnType<typeof vi.fn>;
  beforeEach(() => {
    vi.stubEnv("GATEWAY_ADMIN_TOKEN", "secret-token");
    upstream = vi.fn(async () => new Response(JSON.stringify({ ok: true }), { headers: { "content-type": "application/json" } }));
    vi.stubGlobal("fetch", upstream);
  });
  afterEach(() => vi.unstubAllEnvs());

  it("adds the admin token server-side and forwards the query string", async () => {
    const res = await GET(new NextRequest("http://dash.local/api/gateway/admin/routing?x=1"), ctx("admin", "routing"));
    expect(res.status).toBe(200);
    const [url, init] = upstream.mock.calls[0] as [string, RequestInit];
    expect(url).toMatch(/\/admin\/routing\?x=1$/);
    expect(new Headers(init.headers).get("X-Admin-Token")).toBe("secret-token");
  });

  it("refuses paths outside admin/health", async () => {
    const res = await GET(new NextRequest("http://dash.local/api/gateway/v1/chat/completions"), ctx("v1", "chat", "completions"));
    expect(res.status).toBe(404);
    expect(upstream).not.toHaveBeenCalled();
    const traversal = await GET(new NextRequest("http://dash.local/api/gateway/admin/x"), ctx("admin", "..", "v1"));
    expect(traversal.status).toBe(404);
  });

  it("rejects cross-origin mutations", async () => {
    const req = new NextRequest("http://dash.local/api/gateway/admin/chaos", {
      method: "POST",
      headers: { origin: "http://evil.example", host: "dash.local" },
      body: "{}",
    });
    const res = await POST(req, ctx("admin", "chaos"));
    expect(res.status).toBe(403);
    expect(upstream).not.toHaveBeenCalled();
  });

  it("allows same-origin mutations and limits body size", async () => {
    const ok = await DELETE(
      new NextRequest("http://dash.local/api/gateway/admin/chaos/m", { method: "DELETE", headers: { origin: "http://dash.local", host: "dash.local" } }),
      ctx("admin", "chaos", "m"),
    );
    expect(ok.status).toBe(200);
    const big = await POST(
      new NextRequest("http://dash.local/api/gateway/admin/chaos", {
        method: "POST",
        headers: { origin: "http://dash.local", host: "dash.local" },
        body: "x".repeat(20_000),
      }),
      ctx("admin", "chaos"),
    );
    expect(big.status).toBe(413);
  });

  it("explains a missing token instead of calling the gateway", async () => {
    vi.stubEnv("GATEWAY_ADMIN_TOKEN", "");
    const res = await GET(new NextRequest("http://dash.local/api/gateway/admin/routing"), ctx("admin", "routing"));
    expect(res.status).toBe(503);
    expect(await res.json()).toMatchObject({ error: { code: "dashboard_not_configured" } });
  });

  it("returns 502 when the gateway is unreachable, without revealing its address", async () => {
    vi.stubEnv("GATEWAY_URL", "http://internal-gateway.example:8000");
    vi.stubGlobal("fetch", vi.fn(async () => { throw new TypeError("fetch failed"); }));
    const res = await GET(new NextRequest("http://dash.local/api/gateway/health/ready"), ctx("health", "ready"));
    expect(res.status).toBe(502);
    expect(JSON.stringify(await res.json())).not.toContain("internal-gateway");
  });

  it("returns 504 when the gateway times out", async () => {
    vi.stubGlobal("fetch", vi.fn(async () => { throw new DOMException("timed out", "TimeoutError"); }));
    const res = await GET(new NextRequest("http://dash.local/api/gateway/admin/routing"), ctx("admin", "routing"));
    expect(res.status).toBe(504);
  });

  it("refuses to fall back to localhost in production", async () => {
    vi.stubEnv("NODE_ENV", "production");
    vi.stubEnv("GATEWAY_URL", "");
    const res = await GET(new NextRequest("http://dash.local/api/gateway/admin/routing"), ctx("admin", "routing"));
    expect(res.status).toBe(503);
    expect(upstream).not.toHaveBeenCalled();
  });

  it("uses the configured gateway URL", async () => {
    vi.stubEnv("GATEWAY_URL", "https://gw.example.com/");
    await GET(new NextRequest("http://dash.local/api/gateway/health"), ctx("health"));
    expect((upstream.mock.calls[0] as [string])[0]).toBe("https://gw.example.com/health");
  });
});

describe("dashboard basic auth (proxy.ts)", () => {
  afterEach(() => vi.unstubAllEnvs());
  const req = (auth?: string) =>
    new NextRequest("http://dash.local/", auth ? { headers: { authorization: auth } } : undefined);

  it("is open in development when unset", () => {
    vi.stubEnv("NODE_ENV", "development");
    vi.stubEnv("DASHBOARD_BASIC_AUTH", "");
    expect(proxy(req()).status).toBe(200);
  });

  it("fails closed in production when unset", () => {
    vi.stubEnv("NODE_ENV", "production");
    vi.stubEnv("DASHBOARD_BASIC_AUTH", "");
    expect(proxy(req()).status).toBe(503);
    vi.stubEnv("DASHBOARD_AUTH_DISABLED", "true");
    expect(proxy(req()).status).toBe(200);
  });

  it("requires the configured credentials", () => {
    vi.stubEnv("NODE_ENV", "production");
    vi.stubEnv("DASHBOARD_BASIC_AUTH", "judge:pw");
    expect(proxy(req()).status).toBe(401);
    expect(proxy(req(`Basic ${btoa("judge:wrong")}`)).status).toBe(401);
    expect(proxy(req(`Basic ${btoa("judge:pw")}`)).status).toBe(200);
  });
});
