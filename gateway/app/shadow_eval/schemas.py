"""Shadow-Eval data contracts: queued jobs, validated judge verdicts, persisted results."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from typing import Annotated, Any

from pydantic import BaseModel, ConfigDict, Field, Strict

DIMENSIONS: tuple[str, ...] = ("correctness", "completeness", "relevance", "clarity", "instruction_following")

Score = Annotated[int, Strict(), Field(ge=1, le=5)]


class EvalJob(BaseModel):
    """One evaluation job. Raw text lives only in the Redis queue (bounded, transient)."""

    model_config = ConfigDict(extra="forbid")

    request_id: str = Field(min_length=1, max_length=64)
    prompt: str
    candidate_response: str
    candidate_model: str = Field(max_length=256)
    candidate_tier: str = Field(max_length=32)
    complexity_score: float | None = None
    streaming: bool = False
    sampled_at: datetime
    prompt_truncated: bool = False
    response_truncated: bool = False
    attempt: int = Field(default=1, ge=1)
    last_error: str | None = Field(default=None, max_length=64)

    def next_attempt(self, error_code: str) -> EvalJob:
        return self.model_copy(update={"attempt": self.attempt + 1, "last_error": error_code[:64]})


class DimensionScores(BaseModel):
    model_config = ConfigDict(extra="forbid")

    correctness: Score
    completeness: Score
    relevance: Score
    clarity: Score
    instruction_following: Score


class JudgeVerdict(BaseModel):
    """Strictly validated judge output. Anything else is rejected as malformed."""

    model_config = ConfigDict(extra="forbid")

    score: Score
    dimensions: DimensionScores
    reason: str = Field(min_length=1, max_length=1000)
    needs_stronger_model: bool = Field(strict=True)


class EvaluationStatus(StrEnum):
    COMPLETED = "completed"
    FAILED = "failed"


class EvaluationRecord(BaseModel):
    """A row for ``shadow_evaluations`` (successful or permanently failed)."""

    request_id: str
    candidate_model: str
    candidate_tier: str
    judge_model: str
    complexity_score: float | None = None
    overall_score: int | None = None
    correctness_score: int | None = None
    completeness_score: int | None = None
    relevance_score: int | None = None
    clarity_score: int | None = None
    instruction_following_score: int | None = None
    reason: str | None = None
    needs_stronger_model: bool | None = None
    evaluation_latency_ms: float | None = None
    queue_wait_ms: float | None = None
    evaluation_status: EvaluationStatus
    error_type: str | None = None
    attempts: int = 1
    prompt_text: str | None = None
    candidate_text: str | None = None
    judge_input_tokens: int | None = None
    judge_output_tokens: int | None = None
    judge_cost: float | None = None
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))

    @classmethod
    def from_verdict(
        cls,
        job: EvalJob,
        verdict: JudgeVerdict,
        *,
        judge_model: str,
        latency_ms: float,
        queue_wait_ms: float | None,
        store_payloads: bool,
        judge_input_tokens: int | None = None,
        judge_output_tokens: int | None = None,
        judge_cost: float | None = None,
    ) -> EvaluationRecord:
        d = verdict.dimensions
        return cls(
            request_id=job.request_id,
            candidate_model=job.candidate_model,
            candidate_tier=job.candidate_tier,
            judge_model=judge_model,
            complexity_score=job.complexity_score,
            overall_score=verdict.score,
            correctness_score=d.correctness,
            completeness_score=d.completeness,
            relevance_score=d.relevance,
            clarity_score=d.clarity,
            instruction_following_score=d.instruction_following,
            reason=verdict.reason,
            needs_stronger_model=verdict.needs_stronger_model,
            evaluation_latency_ms=round(latency_ms, 2),
            queue_wait_ms=None if queue_wait_ms is None else round(queue_wait_ms, 2),
            evaluation_status=EvaluationStatus.COMPLETED,
            attempts=job.attempt,
            prompt_text=job.prompt if store_payloads else None,
            candidate_text=job.candidate_response if store_payloads else None,
            judge_input_tokens=judge_input_tokens,
            judge_output_tokens=judge_output_tokens,
            judge_cost=judge_cost,
        )

    @classmethod
    def failure(
        cls, job: EvalJob, *, judge_model: str, error_type: str, queue_wait_ms: float | None
    ) -> EvaluationRecord:
        return cls(
            request_id=job.request_id,
            candidate_model=job.candidate_model,
            candidate_tier=job.candidate_tier,
            judge_model=judge_model,
            complexity_score=job.complexity_score,
            evaluation_status=EvaluationStatus.FAILED,
            error_type=error_type[:64],
            queue_wait_ms=None if queue_wait_ms is None else round(queue_wait_ms, 2),
            attempts=job.attempt,
        )


@dataclass(slots=True)
class Candidate:
    """What ``InferenceService`` hands to the dispatcher after a request finishes (hot path: no validation)."""

    request_id: str
    messages: list[dict[str, Any]]
    response_text: str | None
    served_model: str | None
    served_tier: str | None
    complexity_score: float | None
    success: bool
    streaming: bool
    finished_at: float  # perf-counter style monotonic seconds, for insertion-latency metrics
    stream_complete: bool = True
