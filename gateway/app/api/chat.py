"""OpenAI-compatible inference endpoints."""

from __future__ import annotations

import time
from collections.abc import AsyncIterator

import anyio
from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse, StreamingResponse
from starlette.types import Send

from app.dependencies import client_rate_limit, get_container, get_inference, require_client_auth
from app.middleware.request_id import get_request_id
from app.schemas.openai import ChatCompletionRequest, ModelCard
from app.services.inference import InferenceService

router = APIRouter(tags=["openai"], dependencies=[Depends(require_client_auth), Depends(client_rate_limit)])


class GatewayStreamingResponse(StreamingResponse):
    """StreamingResponse that always closes its body iterator.

    Starlette cancels ``stream_response`` on client disconnect; if that happens while the
    generator is suspended at ``yield`` it would otherwise only be finalised by GC. Closing it
    explicitly releases the upstream connection and runs telemetry/breaker cleanup promptly.
    """

    async def stream_response(self, send: Send) -> None:
        try:
            await super().stream_response(send)
        finally:
            aclose = getattr(self.body_iterator, "aclose", None)
            if aclose is not None:
                with anyio.CancelScope(shield=True):
                    await aclose()


def _allow_fallback(request: Request) -> bool:
    return request.headers.get("x-gateway-allow-fallback", "").lower() in ("1", "true", "yes")


@router.post("/v1/chat/completions", response_model=None)
async def chat_completions(
    body: ChatCompletionRequest,
    request: Request,
    inference: InferenceService = Depends(get_inference),
) -> JSONResponse | StreamingResponse:
    request_id = get_request_id() or request.scope.get("state", {}).get("request_id", "")
    allow = _allow_fallback(request)
    if body.stream:
        result = await inference.stream(request_id, body, allow_explicit_fallback=allow)
        stream: AsyncIterator[bytes] = result.body
        return GatewayStreamingResponse(
            stream,
            media_type="text/event-stream",
            headers={**result.headers, "Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )
    chat = await inference.chat(request_id, body, allow_explicit_fallback=allow)
    return JSONResponse(chat.body, headers=chat.headers)


@router.get("/v1/models")
async def list_models(request: Request) -> dict[str, object]:
    registry = get_container(request).registry
    cards = [ModelCard(id="auto", owned_by="gateway", tier="auto", enabled=True)]
    cards += [
        ModelCard(
            id=c.model_id,
            owned_by=c.model_id.split("/")[0],
            tier=c.tier.value,
            enabled=c.enabled,
            created=int(time.time()),
        )
        for c in registry.configs()
    ]
    return {"object": "list", "data": [c.model_dump() for c in cards]}
