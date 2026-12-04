"""Provider abstraction.

A provider executes an OpenAI-compatible chat-completions payload against one model. All
implementations raise only ``app.core.exceptions.ProviderError`` subclasses.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, Protocol, runtime_checkable

from app.core.pricing import Price


class Tier(StrEnum):
    FAST = "fast"
    BALANCED = "balanced"
    FRONTIER = "frontier"
    BACKUP = "backup"


@dataclass(frozen=True, slots=True)
class ProviderConfig:
    model_id: str
    tier: Tier
    input_price: float
    output_price: float
    max_retries: int = 1
    timeout_seconds: float = 60.0
    enabled: bool = True
    priority: int = 100
    supports_streaming: bool = True
    supports_stream_usage: bool = True
    # Parameters this model is known not to accept; stripped before sending.
    drop_params: tuple[str, ...] = ()
    # Extra fields merged into every request body (provider-specific configuration).
    extra_body: dict[str, Any] = field(default_factory=dict)

    @property
    def price(self) -> Price:
        return Price(self.input_price, self.output_price)


@dataclass(frozen=True, slots=True)
class Usage:
    prompt_tokens: int
    completion_tokens: int

    @classmethod
    def from_payload(cls, usage: Any) -> Usage | None:
        """Parse an OpenAI usage object; return None if absent or malformed (never guess)."""
        if not isinstance(usage, dict):
            return None
        prompt, completion = usage.get("prompt_tokens"), usage.get("completion_tokens")
        if isinstance(prompt, int) and isinstance(completion, int) and prompt >= 0 and completion >= 0:
            return cls(prompt, completion)
        return None


@dataclass(slots=True)
class ProviderResponse:
    body: dict[str, Any]
    latency_ms: float
    usage: Usage | None


@dataclass(frozen=True, slots=True)
class SSEEvent:
    """One server-sent event from upstream. ``data`` is the raw data payload (JSON text or ``[DONE]``)."""

    data: str
    event: str | None = None

    @property
    def is_done(self) -> bool:
        return self.data.strip() == "[DONE]"

    def encode(self) -> bytes:
        prefix = f"event: {self.event}\n" if self.event else ""
        return f"{prefix}data: {self.data}\n\n".encode()


@runtime_checkable
class ProviderStream(Protocol):
    def events(self) -> AsyncIterator[SSEEvent]: ...

    async def aclose(self) -> None: ...


@runtime_checkable
class InferenceProvider(Protocol):
    config: ProviderConfig

    async def chat(self, payload: dict[str, Any]) -> ProviderResponse: ...

    async def open_stream(self, payload: dict[str, Any]) -> ProviderStream:
        """Start a streaming request. Raises ProviderError if the upstream rejects it before any data."""
        ...
