"""Access logging: one structured line when a request is received and one when it completes."""

from __future__ import annotations

import logging
import time

from starlette.types import ASGIApp, Message, Receive, Scope, Send

logger = logging.getLogger("gateway.access")


class AccessLogMiddleware:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        start = time.perf_counter()
        method, path = scope["method"], scope["path"]
        status = {"code": 500}
        logger.info("request_received", extra={"method": method, "path": path})

        async def send_wrapper(message: Message) -> None:
            if message["type"] == "http.response.start":
                status["code"] = message["status"]
            await send(message)

        try:
            await self.app(scope, receive, send_wrapper)
        finally:
            # For streaming responses this fires after the final chunk (or disconnect).
            logger.info(
                "request_completed",
                extra={
                    "method": method,
                    "path": path,
                    "status": status["code"],
                    "total_latency_ms": round((time.perf_counter() - start) * 1000, 2),
                },
            )
