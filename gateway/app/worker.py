"""Standalone Shadow-Eval worker process: ``python -m app.worker``.

Runs the evaluation consumers, retry promotion, crash recovery and retention purge without an
HTTP server, so the API service can run with ``SHADOW_EVAL_WORKER_ENABLED=false`` and scale
separately. It reuses the application's own lifespan wiring (same Redis, PostgreSQL, provider
registry, circuit breakers, judge and adaptive controller), so there is one source of truth for
how the pieces are connected.

Shutdown: on SIGTERM/SIGINT it stops reading new jobs, lets in-flight evaluations finish
(bounded), acknowledges only what was persisted, and exits. Anything unfinished stays pending
in the Redis consumer group and is reclaimed by the next worker after the visibility timeout.
Liveness is visible through the Redis heartbeat (``/health/ready`` → ``shadow_eval_workers``).
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import signal

from app.config import get_settings
from app.main import create_app

logger = logging.getLogger("gateway.worker")


async def run() -> None:
    settings = get_settings().model_copy(update={"shadow_eval_worker_enabled": True})
    app = create_app(settings)
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        with contextlib.suppress(NotImplementedError, AttributeError):  # Windows has no add_signal_handler
            loop.add_signal_handler(sig, stop.set)
    async with app.router.lifespan_context(app):
        logger.info("worker_process_started")
        with contextlib.suppress(asyncio.CancelledError):  # Ctrl+C on Windows cancels the task
            await stop.wait()
    logger.info("worker_process_stopped")


def main() -> None:
    with contextlib.suppress(KeyboardInterrupt):
        asyncio.run(run())


if __name__ == "__main__":
    main()
