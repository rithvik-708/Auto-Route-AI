// Optional HTTP Basic auth for the whole dashboard.
//
// The dashboard's server proxy holds the gateway admin token, so anyone who can open the
// dashboard can operate the gateway. Set DASHBOARD_BASIC_AUTH="user:password" whenever the
// dashboard is reachable by anyone but you (it is unset for local development on 127.0.0.1).

import { NextResponse, type NextRequest } from "next/server";

function safeEqual(a: string, b: string): boolean {
  if (a.length !== b.length) return false;
  let diff = 0;
  for (let i = 0; i < a.length; i++) diff |= a.charCodeAt(i) ^ b.charCodeAt(i);
  return diff === 0;
}

export function proxy(request: NextRequest) {
  const expected = process.env.DASHBOARD_BASIC_AUTH;
  if (!expected) return NextResponse.next();
  const header = request.headers.get("authorization") ?? "";
  const [scheme, encoded] = header.split(" ");
  if (scheme === "Basic" && encoded) {
    try {
      if (safeEqual(atob(encoded), expected)) return NextResponse.next();
    } catch {
      // malformed base64 → fall through to 401
    }
  }
  return new NextResponse("Authentication required", {
    status: 401,
    headers: { "WWW-Authenticate": 'Basic realm="Gateway Control Room"' },
  });
}

export const config = {
  matcher: ["/((?!_next/static|_next/image|favicon.ico).*)"],
};
