"""SQLAlchemy ORM models (PostgreSQL is the persistent source of truth for telemetry)."""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import Boolean, DateTime, Double, Index, Integer, String, Text, Uuid
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class Base(DeclarativeBase):
    pass


class InferenceRequest(Base):
    __tablename__ = "inference_requests"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    request_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False, index=True)
    timestamp: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    requested_model: Mapped[str] = mapped_column(String(256), nullable=False)
    selected_model: Mapped[str | None] = mapped_column(String(256))
    selected_tier: Mapped[str | None] = mapped_column(String(32))
    complexity_score: Mapped[float | None] = mapped_column(Double)
    routing_reason: Mapped[str | None] = mapped_column(Text)
    fallback_triggered: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    fallback_reason: Mapped[str | None] = mapped_column(Text)
    input_tokens: Mapped[int | None] = mapped_column(Integer)
    output_tokens: Mapped[int | None] = mapped_column(Integer)
    latency_ms: Mapped[float | None] = mapped_column(Double)
    time_to_first_token_ms: Mapped[float | None] = mapped_column(Double)
    simulated_input_cost: Mapped[float | None] = mapped_column(Double)
    simulated_output_cost: Mapped[float | None] = mapped_column(Double)
    simulated_total_cost: Mapped[float | None] = mapped_column(Double)
    frontier_baseline_cost: Mapped[float | None] = mapped_column(Double)
    simulated_savings: Mapped[float | None] = mapped_column(Double)
    http_status: Mapped[int] = mapped_column(Integer, nullable=False)
    success: Mapped[bool] = mapped_column(Boolean, nullable=False)
    streaming: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    error_type: Mapped[str | None] = mapped_column(String(64))
    gateway_overhead_ms: Mapped[float | None] = mapped_column(Double)
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    # Disabled by default (TELEMETRY_STORE_PROMPT_SNIPPET); never the full prompt.
    prompt_snippet: Mapped[str | None] = mapped_column(String(160))

    __table_args__ = (
        Index("ix_inference_requests_timestamp", "timestamp"),
        Index("ix_inference_requests_selected_model", "selected_model"),
        Index("ix_inference_requests_selected_tier", "selected_tier"),
        Index("ix_inference_requests_success", "success"),
        # Dashboard time-series per tier.
        Index("ix_inference_requests_tier_timestamp", "selected_tier", "timestamp"),
    )
