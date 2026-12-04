"""SQLAlchemy ORM models (PostgreSQL is the persistent source of truth for telemetry)."""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import (
    BigInteger,
    Boolean,
    DateTime,
    Double,
    Identity,
    Index,
    Integer,
    SmallInteger,
    String,
    Text,
    Uuid,
)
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


class ShadowEvaluation(Base):
    """AI-judge evaluation of a sampled response (judge-estimated quality, not ground truth).

    ``request_id`` links to ``inference_requests.request_id``. It is not a foreign key because that
    column is not unique (telemetry rows are append-only and may be written after the evaluation
    is queued); the join is by value. Raw text columns stay NULL unless SHADOW_EVAL_STORE_PAYLOADS.
    """

    __tablename__ = "shadow_evaluations"

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=False), primary_key=True)
    request_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    candidate_model: Mapped[str] = mapped_column(String(256), nullable=False)
    candidate_tier: Mapped[str] = mapped_column(String(32), nullable=False)
    judge_model: Mapped[str] = mapped_column(String(256), nullable=False)
    complexity_score: Mapped[float | None] = mapped_column(Double)
    overall_score: Mapped[int | None] = mapped_column(SmallInteger)
    correctness_score: Mapped[int | None] = mapped_column(SmallInteger)
    completeness_score: Mapped[int | None] = mapped_column(SmallInteger)
    relevance_score: Mapped[int | None] = mapped_column(SmallInteger)
    clarity_score: Mapped[int | None] = mapped_column(SmallInteger)
    instruction_following_score: Mapped[int | None] = mapped_column(SmallInteger)
    reason: Mapped[str | None] = mapped_column(Text)
    needs_stronger_model: Mapped[bool | None] = mapped_column(Boolean)
    evaluation_latency_ms: Mapped[float | None] = mapped_column(Double)
    queue_wait_ms: Mapped[float | None] = mapped_column(Double)
    evaluation_status: Mapped[str] = mapped_column(String(16), nullable=False)
    error_type: Mapped[str | None] = mapped_column(String(64))
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    prompt_text: Mapped[str | None] = mapped_column(Text)
    candidate_text: Mapped[str | None] = mapped_column(Text)
    # Judge cost (Day 3, migration 0002): provider-reported tokens over all judge calls for this
    # evaluation x the judge model's simulated price. NULL when the provider reported no usage.
    judge_input_tokens: Mapped[int | None] = mapped_column(Integer)
    judge_output_tokens: Mapped[int | None] = mapped_column(Integer)
    judge_cost: Mapped[float | None] = mapped_column(Double)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)

    __table_args__ = (
        Index("ix_shadow_evaluations_request_id", "request_id"),
        Index("ix_shadow_evaluations_created_at", "created_at"),
        Index("ix_shadow_evaluations_candidate_model", "candidate_model"),
        Index("ix_shadow_evaluations_overall_score", "overall_score"),
        # Controller window: latest completed evaluations per tier.
        Index("ix_shadow_evaluations_status_tier_id", "evaluation_status", "candidate_tier", "id"),
    )


class RoutingThresholdHistory(Base):
    """Audit log of every routing-threshold change (adaptive or manual)."""

    __tablename__ = "routing_threshold_history"

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=False), primary_key=True)
    previous_threshold: Mapped[float | None] = mapped_column(Double)
    new_threshold: Mapped[float] = mapped_column(Double, nullable=False)
    rolling_quality_score: Mapped[float | None] = mapped_column(Double)
    evaluation_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    adjustment_reason: Mapped[str] = mapped_column(Text, nullable=False)
    source: Mapped[str] = mapped_column(String(32), nullable=False)
    controller_version: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)

    __table_args__ = (Index("ix_routing_threshold_history_created_at", "created_at"),)
