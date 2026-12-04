"""NVIDIA NIM provider adapter (OpenAI-compatible hosted endpoints).

Uses a shared, pooled ``httpx.AsyncClient`` owned by the application lifespan. Never logs the
Authorization header, request messages or the API key.
"""

from __future__ import annotations

import json
import logging
import time
from collections.abc import AsyncIterator
from typing import Any

import httpx

from app.core.exceptions import (
    MalformedResponseError,
    ProviderError,
    ProviderNetworkError,
    ProviderTimeoutError,
    error_from_status,
)
from app.logging_config import redact
from app.providers.base import ProviderConfig, ProviderResponse, SSEEvent, Usage

logger = logging.getLogger("gateway.provider.nvidia")

_MAX_ERROR_DETAIL = 200


def _sanitize_detail(raw: bytes) -> str:
    """Extract a short, secret-free error message from an upstream error body."""
    text = raw[:2048].decode("utf-8", errors="replace")
    try:
        parsed = json.loads(text)
        if isinstance(parsed, dict):
            err = parsed.get("error", parsed)
            if isinstance(err, dict):
                text = str(err.get("message") or err.get("detail") or err)
            else:
                text = str(parsed.get("detail") or err)
    except (json.JSONDecodeError, ValueError):
        pass
    text = " ".join(text.split())[:_MAX_ERROR_DETAIL]
    return str(redact(text))


def build_upstream_payload(config: ProviderConfig, payload: dict[str, Any], *, stream: bool) -> dict[str, Any]:
    body = {k: v for k, v in payload.items() if v is not None and k not in config.drop_params}
    body["model"] = config.model_id
    body["stream"] = stream
    if stream:
        if config.supports_stream_usage:
            opts = dict(body.get("stream_options") or {})
            opts["include_usage"] = True
            body["stream_options"] = opts
        else:
            body.pop("stream_options", None)
    else:
        body.pop("stream_options", None)
    body.update(config.extra_body)
    return body


class NimStream:
    """Wraps an open streaming httpx response and yields parsed SSE events."""

    def __init__(self, response: httpx.Response, model: str) -> None:
        self._response = response
        self._model = model
        self._closed = False

    async def events(self) -> AsyncIterator[SSEEvent]:
        event_name: str | None = None
        data_lines: list[str] = []
        try:
            async for line in self._response.aiter_lines():
                if line == "":
                    if data_lines:
                        yield SSEEvent(data="\n".join(data_lines), event=event_name)
                    event_name, data_lines = None, []
                    continue
                if line.startswith(":"):
                    continue  # SSE comment / keep-alive
                field, _, value = line.partition(":")
                value = value[1:] if value.startswith(" ") else value
                if field == "data":
                    data_lines.append(value)
                elif field == "event":
                    event_name = value
            if data_lines:
                yield SSEEvent(data="\n".join(data_lines), event=event_name)
        except httpx.TimeoutException as exc:
            raise ProviderTimeoutError(f"Stream read timeout for '{self._model}'", model=self._model) from exc
        except httpx.HTTPError as exc:
            raise ProviderNetworkError(
                f"Stream interrupted for '{self._model}': {type(exc).__name__}", model=self._model
            ) from exc

    async def aclose(self) -> None:
        if not self._closed:
            self._closed = True
            await self._response.aclose()


class NimProvider:
    def __init__(self, config: ProviderConfig, client: httpx.AsyncClient, base_url: str, api_key: str) -> None:
        self.config = config
        self._client = client
        self._url = base_url.rstrip("/") + "/chat/completions"
        self._api_key = api_key

    def _headers(self, stream: bool) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self._api_key}",
            "Accept": "text/event-stream" if stream else "application/json",
            "Content-Type": "application/json",
        }

    def _timeout(self) -> httpx.Timeout:
        t = self.config.timeout_seconds
        return httpx.Timeout(t, connect=min(10.0, t))

    async def chat(self, payload: dict[str, Any]) -> ProviderResponse:
        model = self.config.model_id
        body = build_upstream_payload(self.config, payload, stream=False)
        start = time.perf_counter()
        try:
            response = await self._client.post(
                self._url, json=body, headers=self._headers(False), timeout=self._timeout()
            )
        except httpx.TimeoutException as exc:
            raise ProviderTimeoutError(f"Timeout calling '{model}'", model=model) from exc
        except httpx.HTTPError as exc:
            raise ProviderNetworkError(f"Network error calling '{model}': {type(exc).__name__}", model=model) from exc
        latency_ms = (time.perf_counter() - start) * 1000

        if response.status_code != 200:
            raise error_from_status(response.status_code, model=model, detail=_sanitize_detail(response.content))
        try:
            data = response.json()
        except (json.JSONDecodeError, ValueError) as exc:
            raise MalformedResponseError(f"Non-JSON response from '{model}'", model=model) from exc
        if not isinstance(data, dict) or not isinstance(data.get("choices"), list) or not data["choices"]:
            raise MalformedResponseError(f"Response from '{model}' has no choices", model=model)
        return ProviderResponse(body=data, latency_ms=latency_ms, usage=Usage.from_payload(data.get("usage")))

    async def open_stream(self, payload: dict[str, Any]) -> NimStream:
        model = self.config.model_id
        body = build_upstream_payload(self.config, payload, stream=True)
        request = self._client.build_request(
            "POST", self._url, json=body, headers=self._headers(True), timeout=self._timeout()
        )
        try:
            response = await self._client.send(request, stream=True)
        except httpx.TimeoutException as exc:
            raise ProviderTimeoutError(f"Timeout opening stream to '{model}'", model=model) from exc
        except httpx.HTTPError as exc:
            raise ProviderNetworkError(
                f"Network error opening stream to '{model}': {type(exc).__name__}", model=model
            ) from exc

        if response.status_code != 200:
            try:
                raw = await response.aread()
            except httpx.HTTPError:
                raw = b""
            finally:
                await response.aclose()
            raise error_from_status(response.status_code, model=model, detail=_sanitize_detail(raw))
        content_type = response.headers.get("content-type", "")
        if "text/event-stream" not in content_type:
            await response.aclose()
            raise MalformedResponseError(
                f"Expected an event stream from '{model}', got '{content_type.split(';')[0]}'", model=model
            )
        return NimStream(response, model)


__all__ = ["NimProvider", "NimStream", "ProviderError", "build_upstream_payload"]
