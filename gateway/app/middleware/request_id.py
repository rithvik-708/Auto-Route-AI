"""Per-request correlation ID.

Accepts a caller-supplied ``X-Request-ID`` / ``X-Gateway-Request-ID`` if it is a well-formed
UUID, otherwise generates one. The ID is stored in a contextvar so logs, routing decisions and
telemetry share it, and it is echoed back as ``X-Gateway-Request-ID``.
"""

from __future__ import annotations

import uuid
from contextvars import ContextVar

from starlette.types import ASGIApp, Message, Receive, Scope, Send

REQUEST_ID_HEADER = "X-Gateway-Request-ID"
_request_id: ContextVar[str | None] = ContextVar("request_id", default=None)


def get_request_id() -> str | None:
    return _request_id.get()


def set_request_id(value: str) -> None:
    _request_id.set(value)


def _parse_incoming(scope: Scope) -> str | None:
    for name, value in scope.get("headers", []):
        if name.lower() in (b"x-gateway-request-id", b"x-request-id"):
            try:
                return str(uuid.UUID(value.decode("latin-1")))
            except ValueError:
                return None
    return None


class RequestIDMiddleware:
    """Pure ASGI middleware (works with streaming responses, unlike BaseHTTPMiddleware)."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        request_id = _parse_incoming(scope) or str(uuid.uuid4())
        token = _request_id.set(request_id)
        scope.setdefault("state", {})["request_id"] = request_id

        async def send_wrapper(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = [(k, v) for k, v in message.get("headers", []) if k.lower() != b"x-gateway-request-id"]
                headers.append((REQUEST_ID_HEADER.lower().encode(), request_id.encode()))
                message["headers"] = headers
            await send(message)

        try:
            await self.app(scope, receive, send_wrapper)
        finally:
            _request_id.reset(token)
