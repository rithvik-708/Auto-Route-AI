"""Asynchronous telemetry persistence.

Inference responses never wait on the database: records go into a bounded in-memory queue and a
background worker writes them to PostgreSQL in batches.

Failure handling is explicit, never silent:
  * queue full      -> the record is dropped, ``dropped_queue_full`` is incremented, a warning is logged
  * DB write error  -> logged with the batch size, retried once after a short delay; if the retry
                      fails the batch is dropped, ``dropped_db_error`` is incremented, an error is logged
  * shutdown        -> the queue is drained (bounded by a timeout); leftovers are counted and logged

Counters are exposed through ``stats()`` on ``/health/ready``.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import re
from dataclasses import dataclass
from typing import Any, Protocol

from sqlalchemy import insert
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.db.models import InferenceRequest
from app.schemas.telemetry import TelemetryRecord

logger = logging.getLogger("gateway.telemetry")

_SNIPPET_MAX = 120
_SANITIZE = (
    (re.compile(r"[\w.+-]+@[\w-]+\.[\w.]+"), "[email]"),
    (re.compile(r"\b(?:\d[ -]?){12,19}\b"), "[number]"),
    (re.compile(r"(?i)\b(?:sk|nvapi|key|token)[-_][A-Za-z0-9_\-]{8,}"), "[secret]"),
)


def sanitize_snippet(text: str) -> str:
    snippet = " ".join(text.split())[:_SNIPPET_MAX]
    for pattern, repl in _SANITIZE:
        snippet = pattern.sub(repl, snippet)
    return snippet


class TelemetrySink(Protocol):
    def submit(self, record: TelemetryRecord) -> bool: ...

    def stats(self) -> dict[str, Any]: ...

    async def start(self) -> None: ...

    async def stop(self) -> None: ...


@dataclass
class _Counters:
    submitted: int = 0
    persisted: int = 0
    dropped_queue_full: int = 0
    dropped_db_error: int = 0
    db_errors: int = 0
    dropped_shutdown: int = 0


class MemoryTelemetrySink:
    """In-memory sink for tests and for running without a database."""

    def __init__(self) -> None:
        self.records: list[TelemetryRecord] = []

    def submit(self, record: TelemetryRecord) -> bool:
        self.records.append(record)
        return True

    def stats(self) -> dict[str, Any]:
        return {"backend": "memory", "persisted": len(self.records)}

    async def start(self) -> None:
        return None

    async def stop(self) -> None:
        return None


class PostgresTelemetrySink:
    def __init__(
        self,
        sessionmaker: async_sessionmaker[AsyncSession],
        *,
        queue_size: int = 10_000,
        batch_size: int = 100,
        flush_interval: float = 0.5,
        retry_delay: float = 1.0,
        shutdown_timeout: float = 10.0,
    ) -> None:
        self._sessionmaker = sessionmaker
        self._queue: asyncio.Queue[TelemetryRecord] = asyncio.Queue(maxsize=queue_size)
        self._batch_size = batch_size
        self._flush_interval = flush_interval
        self._retry_delay = retry_delay
        self._shutdown_timeout = shutdown_timeout
        self._worker: asyncio.Task[None] | None = None
        self._stopping = asyncio.Event()
        self.counters = _Counters()

    def submit(self, record: TelemetryRecord) -> bool:
        try:
            self._queue.put_nowait(record)
        except asyncio.QueueFull:
            self.counters.dropped_queue_full += 1
            logger.warning(
                "telemetry_dropped_queue_full",
                extra={"request_id": str(record.request_id), "dropped_total": self.counters.dropped_queue_full},
            )
            return False
        self.counters.submitted += 1
        return True

    def stats(self) -> dict[str, Any]:
        return {
            "backend": "postgres",
            "queue_depth": self._queue.qsize(),
            "queue_capacity": self._queue.maxsize,
            "worker_running": bool(self._worker and not self._worker.done()),
            **vars(self.counters),
        }

    async def start(self) -> None:
        if self._worker is None:
            self._worker = asyncio.create_task(self._run(), name="telemetry-writer")

    async def stop(self) -> None:
        self._stopping.set()
        if self._worker is None:
            return
        try:
            await asyncio.wait_for(self._worker, timeout=self._shutdown_timeout)
        except TimeoutError:
            self._worker.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._worker
        leftover = self._queue.qsize()
        if leftover:
            self.counters.dropped_shutdown += leftover
            logger.error("telemetry_dropped_on_shutdown", extra={"count": leftover})

    async def flush(self) -> None:
        """Persist everything currently queued (used by tests and shutdown)."""
        while not self._queue.empty():
            await self._write(self._take_batch())

    def _take_batch(self, limit: int | None = None) -> list[TelemetryRecord]:
        limit = self._batch_size if limit is None else limit
        batch: list[TelemetryRecord] = []
        while len(batch) < limit:
            try:
                batch.append(self._queue.get_nowait())
            except asyncio.QueueEmpty:
                break
        return batch

    async def _run(self) -> None:
        while True:
            if self._stopping.is_set() and self._queue.empty():
                return
            try:
                first = await asyncio.wait_for(self._queue.get(), timeout=self._flush_interval)
            except TimeoutError:
                continue
            batch = [first, *self._take_batch(self._batch_size - 1)]
            await self._write(batch)

    async def _write(self, batch: list[TelemetryRecord]) -> None:
        if not batch:
            return
        rows = [r.model_dump() for r in batch]
        for attempt in (1, 2):
            try:
                async with self._sessionmaker() as session, session.begin():
                    await session.execute(insert(InferenceRequest), rows)
                self.counters.persisted += len(rows)
                return
            except (SQLAlchemyError, OSError) as exc:
                self.counters.db_errors += 1
                logger.error(
                    "telemetry_write_failed",
                    extra={"batch_size": len(rows), "attempt": attempt, "error_type": type(exc).__name__},
                )
                if attempt == 1:
                    await asyncio.sleep(self._retry_delay)
        self.counters.dropped_db_error += len(rows)
        logger.error(
            "telemetry_batch_dropped", extra={"batch_size": len(rows), "dropped_total": self.counters.dropped_db_error}
        )
