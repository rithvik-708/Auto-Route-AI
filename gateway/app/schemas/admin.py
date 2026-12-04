"""Admin API schemas."""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field

from app.resilience.chaos import FailureType


class ChaosRequest(BaseModel):
    model: str = Field(min_length=1)
    failure_type: FailureType
    enabled: bool = True
    duration_seconds: int = Field(default=60, ge=1)


class ThresholdUpdate(BaseModel):
    threshold: float = Field(ge=0.0, le=1.0)
    source: str = Field(default="admin", max_length=64)


class RoutingPreviewRequest(BaseModel):
    model: str = "auto"
    messages: list[dict[str, Any]] = Field(min_length=1)
    stream: bool = False
