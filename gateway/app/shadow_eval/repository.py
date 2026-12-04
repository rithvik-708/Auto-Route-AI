"""Persistence for evaluations and threshold history (PostgreSQL; in-memory for tests)."""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Protocol

from sqlalchemy import delete, func, insert, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.db.models import RoutingThresholdHistory, ShadowEvaluation
from app.shadow_eval.schemas import EvaluationRecord, EvaluationStatus


@dataclass(frozen=True, slots=True)
class WindowStats:
    """Completed evaluations newer than the controller's marker (most recent ``limit``)."""

    count: int
    average: float | None
    last_eval_id: int | None


@dataclass(frozen=True, slots=True)
class ThresholdChange:
    previous_threshold: float | None
    new_threshold: float
    rolling_quality_score: float | None
    evaluation_count: int
    adjustment_reason: str
    source: str
    controller_version: str
    created_at: datetime = field(default_factory=lambda: datetime.now(UTC))


class EvaluationRepository(Protocol):
    async def save_evaluation(self, record: EvaluationRecord) -> int: ...
    async def quality_window(self, *, after_id: int, limit: int, tiers: frozenset[str]) -> WindowStats: ...
    async def latest_eval_id(self) -> int: ...
    async def save_threshold_change(self, change: ThresholdChange) -> None: ...
    async def purge_older_than(self, cutoff: datetime) -> int: ...


def _row(record: EvaluationRecord) -> dict[str, object]:
    data = record.model_dump()
    data["request_id"] = uuid.UUID(record.request_id)
    data["evaluation_status"] = record.evaluation_status.value
    return data


class PostgresEvaluationRepository:
    def __init__(self, sessionmaker: async_sessionmaker[AsyncSession]) -> None:
        self._sessionmaker = sessionmaker

    async def save_evaluation(self, record: EvaluationRecord) -> int:
        async with self._sessionmaker() as session, session.begin():
            result = await session.execute(insert(ShadowEvaluation).returning(ShadowEvaluation.id), [_row(record)])
            return int(result.scalar_one())

    async def quality_window(self, *, after_id: int, limit: int, tiers: frozenset[str]) -> WindowStats:
        recent = (
            select(ShadowEvaluation.id, ShadowEvaluation.overall_score)
            .where(
                ShadowEvaluation.evaluation_status == EvaluationStatus.COMPLETED.value,
                ShadowEvaluation.candidate_tier.in_(sorted(tiers)),
                ShadowEvaluation.id > after_id,
            )
            .order_by(ShadowEvaluation.id.desc())
            .limit(limit)
            .subquery()
        )
        stmt = select(func.count(), func.avg(recent.c.overall_score), func.max(recent.c.id))
        async with self._sessionmaker() as session:
            count, avg, last_id = (await session.execute(stmt)).one()
        return WindowStats(int(count), None if avg is None else float(avg), None if last_id is None else int(last_id))

    async def latest_eval_id(self) -> int:
        async with self._sessionmaker() as session:
            value = (await session.execute(select(func.max(ShadowEvaluation.id)))).scalar()
        return int(value or 0)

    async def save_threshold_change(self, change: ThresholdChange) -> None:
        async with self._sessionmaker() as session, session.begin():
            await session.execute(
                insert(RoutingThresholdHistory),
                [
                    {
                        "previous_threshold": change.previous_threshold,
                        "new_threshold": change.new_threshold,
                        "rolling_quality_score": change.rolling_quality_score,
                        "evaluation_count": change.evaluation_count,
                        "adjustment_reason": change.adjustment_reason,
                        "source": change.source,
                        "controller_version": change.controller_version,
                        "created_at": change.created_at,
                    }
                ],
            )

    async def purge_older_than(self, cutoff: datetime) -> int:
        async with self._sessionmaker() as session, session.begin():
            result = await session.execute(delete(ShadowEvaluation).where(ShadowEvaluation.created_at < cutoff))
        return int(result.rowcount or 0)


class MemoryEvaluationRepository:
    """In-process implementation with the same semantics (unit/integration tests without PostgreSQL)."""

    def __init__(self) -> None:
        self.evaluations: list[tuple[int, EvaluationRecord]] = []
        self.changes: list[ThresholdChange] = []
        self.fail_saves = 0  # tests: number of upcoming save_evaluation calls that raise

    async def save_evaluation(self, record: EvaluationRecord) -> int:
        if self.fail_saves > 0:
            self.fail_saves -= 1
            raise OSError("simulated database outage")
        new_id = (self.evaluations[-1][0] + 1) if self.evaluations else 1
        self.evaluations.append((new_id, record))
        return new_id

    async def quality_window(self, *, after_id: int, limit: int, tiers: frozenset[str]) -> WindowStats:
        rows = [
            (i, r)
            for i, r in self.evaluations
            if i > after_id
            and r.evaluation_status is EvaluationStatus.COMPLETED
            and r.candidate_tier in tiers
            and r.overall_score is not None
        ][-limit:]
        if not rows:
            return WindowStats(0, None, None)
        scores = [r.overall_score for _, r in rows if r.overall_score is not None]
        return WindowStats(len(rows), sum(scores) / len(scores), rows[-1][0])

    async def latest_eval_id(self) -> int:
        return self.evaluations[-1][0] if self.evaluations else 0

    async def save_threshold_change(self, change: ThresholdChange) -> None:
        self.changes.append(change)

    async def purge_older_than(self, cutoff: datetime) -> int:
        before = len(self.evaluations)
        self.evaluations = [(i, r) for i, r in self.evaluations if r.created_at >= cutoff]
        return before - len(self.evaluations)
