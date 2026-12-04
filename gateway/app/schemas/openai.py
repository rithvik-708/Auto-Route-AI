"""OpenAI-compatible request/response schemas.

Requests allow extra fields (``extra="allow"``) so newer OpenAI parameters pass through to
providers that understand them; the documented fields are validated.
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator


class ChatMessage(BaseModel):
    model_config = ConfigDict(extra="allow")

    role: Literal["system", "user", "assistant", "tool", "developer", "function"]
    content: str | list[dict[str, Any]] | None = None
    name: str | None = None


class StreamOptions(BaseModel):
    model_config = ConfigDict(extra="allow")

    include_usage: bool | None = None


class ChatCompletionRequest(BaseModel):
    model_config = ConfigDict(extra="allow")

    model: str = Field(min_length=1, max_length=256)
    messages: list[ChatMessage] = Field(min_length=1, max_length=1000)
    temperature: float | None = Field(default=None, ge=0.0, le=2.0)
    top_p: float | None = Field(default=None, ge=0.0, le=1.0)
    max_tokens: int | None = Field(default=None, ge=1)
    max_completion_tokens: int | None = Field(default=None, ge=1)
    stop: str | list[str] | None = None
    stream: bool = False
    stream_options: StreamOptions | None = None
    frequency_penalty: float | None = Field(default=None, ge=-2.0, le=2.0)
    presence_penalty: float | None = Field(default=None, ge=-2.0, le=2.0)
    n: int | None = Field(default=None, ge=1, le=8)
    user: str | None = None

    @field_validator("stop")
    @classmethod
    def _stop_limit(cls, v: str | list[str] | None) -> str | list[str] | None:
        if isinstance(v, list) and len(v) > 4:
            raise ValueError("stop supports at most 4 sequences")
        return v

    @property
    def client_wants_usage(self) -> bool:
        return bool(self.stream_options and self.stream_options.include_usage)

    def message_dicts(self) -> list[dict[str, Any]]:
        return [m.model_dump(exclude_none=True) for m in self.messages]

    def upstream_payload(self) -> dict[str, Any]:
        """Payload forwarded to providers (model/stream are set by the provider adapter).

        ``max_completion_tokens`` is the newer OpenAI name; NIM's OpenAI-compatible endpoints
        accept ``max_tokens``, so it is translated when ``max_tokens`` is not given.
        """
        payload = self.model_dump(exclude_none=True, exclude={"model", "stream"})
        mct = payload.pop("max_completion_tokens", None)
        if mct is not None and "max_tokens" not in payload:
            payload["max_tokens"] = mct
        payload.pop("user", None)  # not forwarded upstream (may contain end-user identifiers)
        return payload


class ModelCard(BaseModel):
    id: str
    object: Literal["model"] = "model"
    created: int = 0
    owned_by: str
    tier: str
    enabled: bool
