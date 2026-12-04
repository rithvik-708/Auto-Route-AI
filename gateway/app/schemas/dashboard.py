"""Request/response schemas for the Day 2 dashboard API."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field


class Page(BaseModel):
    page: int
    page_size: int
    total: int
    items: list[dict[str, Any]]


class ManualThresholdUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    threshold: float = Field(ge=0.0, le=1.0)
    reason: str = Field(default="Manual override", min_length=1, max_length=200)


class AdaptiveModeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool = True


class ShadowEvalConfigUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool | None = None
    sample_rate: float | None = Field(default=None, ge=0.0, le=1.0)
    paused: bool | None = None


class ShadowEvalConfigOut(BaseModel):
    enabled: bool
    sample_rate: float
    paused: bool
    eligible_tiers: list[str]
    worker_concurrency: int
    worker_running: bool
    queue_capacity: int
    max_attempts: int
    store_payloads: bool
    retention_days: int
    judge_model: str | None
    min_requests_for_estimate: int
    source: Literal["redis", "defaults"]


class RoutingStateOut(BaseModel):
    mode: Literal["adaptive", "manual"]
    current_threshold: float
    initial_threshold: float
    previous_threshold: float | None
    quality_target: float
    rolling_average_score: float | None
    evaluation_count: int
    window_size: int
    min_evaluations: int
    last_adjustment_reason: str | None
    last_adjustment_at: str | None
    last_adjustment_source: str | None
    cooldown_seconds: int
    threshold_bounds: tuple[float, float]
    adjustment_step: float
    increase_margin: float
    controller_version: str | None
    explanation: dict[str, Any]
    label: str = "Quality figures are AI-judge estimates, not human-verified."
