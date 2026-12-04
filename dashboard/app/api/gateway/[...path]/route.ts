// Server-side proxy to the gateway admin API.
//
// * The admin token lives only in the server environment (GATEWAY_ADMIN_TOKEN) and is added here,
//   so browsers never see it and native EventSource (which cannot send headers) works.
// * Only /admin/* and /health/* paths are forwarded; methods and body size are restricted.
// * State-changing calls must come from this dashboard's own origin (CSRF protection).
// * SSE responses are streamed through untouched; the upstream request is aborted when the
//   browser disconnects.

import type { NextRequest } from "next/server";

// Non-streaming admin calls are bounded; event streams run until the platform's function limit
// (maxDuration below), after which the browser reconnects and resumes from Last-Event-ID.
const REQUEST_TIMEOUT_MS = 30_000;

function gatewayUrl(): string | null {
  const configured = process.env.GATEWAY_URL;
  if (configured) return configured.replace(/\/+$/, "");
  // Local development default only: a production build must name its gateway explicitly.
  return process.env.NODE_ENV === "production" ? null : "http://127.0.0.1:8000";
}
const ALLOWED_PATH = /^(admin|health)(\/[A-Za-z0-9._~%:\-/]*)?$/;
const MAX_BODY_BYTES = 16 * 1024;
const FORWARD_REQUEST_HEADERS = ["content-type", "last-event-id", "accept"];

function errorResponse(status: number, code: string, message: string): Response {
  return Response.json({ error: { code, message, type: "dashboard_proxy_error" } }, { status });
}

function sameOrigin(request: NextRequest): boolean {
  const origin = request.headers.get("origin");
  if (!origin) return request.headers.get("sec-fetch-site") !== "cross-site";
  const host = request.headers.get("x-forwarded-host") ?? request.headers.get("host");
  try {
    return new URL(origin).host === host;
  } catch {
    return false;
  }
}

async function forward(request: NextRequest, ctx: { params: Promise<{ path: string[] }> }): Promise<Response> {
  const { path } = await ctx.params;
  const joined = path.join("/");
  if (!ALLOWED_PATH.test(joined) || joined.includes("..")) {
    return errorResponse(404, "not_proxied", "Path is not exposed through the dashboard proxy");
  }
  const method = request.method.toUpperCase();
  if (method !== "GET" && !sameOrigin(request)) {
    return errorResponse(403, "cross_origin_rejected", "Cross-origin state-changing requests are not allowed");
  }
  const token = process.env.GATEWAY_ADMIN_TOKEN;
  const base = gatewayUrl();
  if (!token || !base) {
    return errorResponse(
      503,
      "dashboard_not_configured",
      "Set GATEWAY_URL and GATEWAY_ADMIN_TOKEN in the dashboard's server environment",
    );
  }

  const headers = new Headers({ "X-Admin-Token": token });
  for (const name of FORWARD_REQUEST_HEADERS) {
    const value = request.headers.get(name);
    if (value) headers.set(name, value);
  }
  let body: string | undefined;
  if (method !== "GET" && method !== "HEAD") {
    body = await request.text();
    if (new TextEncoder().encode(body).length > MAX_BODY_BYTES) {
      return errorResponse(413, "body_too_large", "Request body too large");
    }
  }

  const target = `${base}/${joined}${request.nextUrl.search}`;
  const isStream = joined.startsWith("admin/events/stream");
  const signal = isStream ? request.signal : AbortSignal.any([request.signal, AbortSignal.timeout(REQUEST_TIMEOUT_MS)]);
  let upstream: Response;
  try {
    upstream = await fetch(target, { method, headers, body, signal, cache: "no-store" });
  } catch (err) {
    if (request.signal.aborted) return new Response(null, { status: 499 });
    const timedOut = (err as Error).name === "TimeoutError";
    // The gateway address stays server-side: the browser only learns that it is unreachable.
    return errorResponse(
      timedOut ? 504 : 502,
      timedOut ? "gateway_timeout" : "gateway_unreachable",
      timedOut ? "The gateway did not answer in time" : "The gateway is unreachable",
    );
  }

  const outHeaders = new Headers();
  for (const name of ["content-type", "cache-control", "x-gateway-request-id"]) {
    const value = upstream.headers.get(name);
    if (value) outHeaders.set(name, value);
  }
  if (outHeaders.get("content-type")?.startsWith("text/event-stream")) {
    outHeaders.set("cache-control", "no-cache, no-transform");
    outHeaders.set("x-accel-buffering", "no");
  }
  return new Response(upstream.body, { status: upstream.status, headers: outHeaders });
}

// Vercel/Next: keep event streams open as long as the plan allows (Hobby max 300 s); the client
// reconnects with Last-Event-ID when the function ends, so no events are lost.
export const maxDuration = 300;

export const GET = forward;
export const POST = forward;
export const PUT = forward;
export const PATCH = forward;
export const DELETE = forward;
