"""Reject request bodies larger than ``MAX_REQUEST_BODY_BYTES`` with HTTP 413.

Checks the declared Content-Length up front, and counts the bytes actually received for chunked
uploads (or a Content-Length that understates the body). Pure ASGI, so streaming responses
are unaffected.
"""

from __future__ import annotations

import json

from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.core.exceptions import GatewayError


class RequestTooLargeError(GatewayError):
    http_status = 413
    error_type = "invalid_request_error"
    code = "request_too_large"


def _envelope(max_bytes: int) -> bytes:
    return json.dumps(RequestTooLargeError(f"Request body exceeds {max_bytes} bytes").to_openai()).encode()


class BodySizeLimitMiddleware:
    def __init__(self, app: ASGIApp, *, max_bytes: int) -> None:
        self.app = app
        self.max_bytes = max_bytes

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        declared = next((v for k, v in scope.get("headers", []) if k == b"content-length"), None)
        if declared is not None:
            try:
                too_large = int(declared) > self.max_bytes
            except ValueError:
                too_large = True  # malformed Content-Length
            if too_large:
                await self._reject(send)
                return

        received = 0
        exceeded = False
        started = False
        replaced = False

        async def limited_receive() -> Message:
            nonlocal received, exceeded
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > self.max_bytes:
                    exceeded = True
                    raise RequestTooLargeError(f"Request body exceeds {self.max_bytes} bytes")
            return message

        async def guarded_send(message: Message) -> None:
            # The framework may turn the error raised while reading the body into its own 400;
            # once the limit has tripped, whatever response the app sends becomes the 413.
            nonlocal started, replaced
            if exceeded:
                if not replaced:
                    replaced = True
                    started = True
                    await self._reject(send)
                return
            if message["type"] == "http.response.start":
                started = True
            await send(message)

        try:
            await self.app(scope, limited_receive, guarded_send)
        except RequestTooLargeError:
            if not started:
                await self._reject(send)

    async def _reject(self, send: Send) -> None:
        body = _envelope(self.max_bytes)
        await send(
            {
                "type": "http.response.start",
                "status": 413,
                "headers": [(b"content-type", b"application/json"), (b"content-length", str(len(body)).encode())],
            }
        )
        await send({"type": "http.response.body", "body": body})
