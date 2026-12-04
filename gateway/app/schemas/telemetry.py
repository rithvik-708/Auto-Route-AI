"""Telemetry record: one row per inference request (success or failure)."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

from pydantic import BaseModel, Field


class TelemetryRecord(BaseModel):
    id: uuid.UUID = Field(default_factory=uuid.uuid4)
    request_id: uuid.UUID
    timestamp: datetime = Field(default_factory=lambda: datetime.now(UTC))
    requested_model: str
    selected_model: str | None = None
    selected_tier: str | None = None
    complexity_score: float | None = None
    routing_reason: str | None = None
    fallback_triggered: bool = False
    fallback_reason: str | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None
    latency_ms: float | None = None
    time_to_first_token_ms: float | None = None
    simulated_input_cost: float | None = None
    simulated_output_cost: float | None = None
    simulated_total_cost: float | None = None
    frontier_baseline_cost: float | None = None
    simulated_savings: float | None = None
    http_status: int
    success: bool
    streaming: bool = False
    error_type: str | None = None
    gateway_overhead_ms: float | None = None
    attempts: int = 0
    prompt_snippet: str | None = None
