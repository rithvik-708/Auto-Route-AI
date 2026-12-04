"""Adaptive routing-threshold controller.

A heuristic, feedback-driven controller, not an optimiser with guarantees. It nudges the
complexity threshold that splits Fast from Frontier routing, based on judge-estimated quality of
recent Fast-tier answers:

* fewer than ``min_evaluations`` new evaluations since the last adjustment → hold
* inside the cooldown after an adjustment                                → hold
* average < target                     → lower the threshold (more Frontier traffic):
                                           one step, two if the gap is at least ``large_gap``
* average ≥ target + ``increase_margin`` → raise by one step (cautiously more Fast traffic)
* otherwise (hysteresis band)           → hold

Each adjustment consumes its evaluation window (the marker moves to the newest evaluation used),
so one window yields at most one adjustment. A Redis lock plus a compare-and-set keep concurrent
workers/instances from double-applying, and manual mode always wins. The threshold only feeds
``route()``, which still filters out providers whose circuit is open, so adaptation can never
override provider health. The decision policy is a pluggable ``AdaptationPolicy``.
"""

from __future__ import annotations

import asyncio
import logging
import secrets
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal, Protocol

from redis.asyncio import Redis

from app.config import Settings
from app.resilience.redis_store import RoutingMode, ThresholdStore
from app.services.event_publisher import EventPublisher, EventType
from app.shadow_eval.repository import EvaluationRepository, ThresholdChange, WindowStats

logger = logging.getLogger("gateway.shadow_eval.adaptation")

LOCK_WAIT_SECONDS = 2.0
LOCK_KEY = "gateway:routing:adapt_lock"
_RELEASE = """
if redis.call('GET', KEYS[1]) == ARGV[1] then return redis.call('DEL', KEYS[1]) end
return 0
"""


@dataclass(frozen=True, slots=True)
class ControllerConfig:
    threshold_min: float = 0.25
    threshold_max: float = 0.85
    quality_target: float = 4.0
    window: int = 50
    min_evaluations: int = 20
    step: float = 0.05
    cooldown_seconds: float = 120.0
    increase_margin: float = 0.3
    large_gap: float = 0.3

    @classmethod
    def from_settings(cls, s: Settings) -> ControllerConfig:
        return cls(
            threshold_min=s.routing_threshold_min,
            threshold_max=s.routing_threshold_max,
            quality_target=s.routing_quality_target,
            window=s.routing_quality_window,
            min_evaluations=s.routing_min_evaluations,
            step=s.routing_adjustment_step,
            cooldown_seconds=s.routing_adjustment_cooldown_seconds,
            increase_margin=s.routing_increase_margin,
            large_gap=s.routing_large_gap,
        )


@dataclass(frozen=True, slots=True)
class ControllerState:
    threshold: float
    last_adjusted_at: float | None
    eval_marker: int


@dataclass(frozen=True, slots=True)
class Decision:
    action: Literal["lower", "raise", "hold"]
    new_threshold: float
    reason: str


class AdaptationPolicy(Protocol):
    version: str

    def decide(self, state: ControllerState, stats: WindowStats, cfg: ControllerConfig, now: float) -> Decision: ...


class StepHysteresisPolicy:
    version = "step-hysteresis-v1"

    def decide(self, state: ControllerState, stats: WindowStats, cfg: ControllerConfig, now: float) -> Decision:
        th = state.threshold
        if stats.count < cfg.min_evaluations or stats.average is None:
            return Decision("hold", th, f"Insufficient evaluations ({stats.count}/{cfg.min_evaluations})")
        if state.last_adjusted_at is not None and now - state.last_adjusted_at < cfg.cooldown_seconds:
            remaining = cfg.cooldown_seconds - (now - state.last_adjusted_at)
            return Decision("hold", th, f"Cooldown active ({remaining:.0f}s remaining)")
        avg, target = stats.average, cfg.quality_target
        if avg < target:
            steps = 2 if target - avg >= cfg.large_gap else 1
            new = max(cfg.threshold_min, round(th - steps * cfg.step, 4))
            if new >= th:
                return Decision("hold", th, f"Quality {avg:.2f} below target but threshold is at its minimum")
            return Decision("lower", new, f"Quality below target ({avg:.2f} < {target:.1f})")
        if avg >= target + cfg.increase_margin:
            new = min(cfg.threshold_max, round(th + cfg.step, 4))
            if new <= th:
                return Decision("hold", th, f"Quality {avg:.2f} high but threshold is at its maximum")
            return Decision(
                "raise", new, f"Sustained quality above target ({avg:.2f} ≥ {target + cfg.increase_margin:.1f})"
            )
        return Decision("hold", th, f"Quality {avg:.2f} within hysteresis band")


@dataclass(frozen=True, slots=True)
class AdjustmentOutcome:
    applied: bool
    reason: str
    previous_threshold: float | None = None
    new_threshold: float | None = None
    average: float | None = None
    count: int = 0


class ThresholdController:
    def __init__(
        self,
        *,
        redis: Redis,
        store: ThresholdStore,
        repository: EvaluationRepository,
        config: ControllerConfig,
        tiers: frozenset[str],
        policy: AdaptationPolicy | None = None,
        publisher: EventPublisher | None = None,
        clock: Callable[[], float] = time.time,
        lock_ttl_ms: int = 10_000,
    ) -> None:
        self._redis = redis
        self._store = store
        self._repo = repository
        self.config = config
        self._tiers = tiers
        self.policy: AdaptationPolicy = policy or StepHysteresisPolicy()
        self._publisher = publisher
        self._clock = clock
        self._lock_ttl_ms = lock_ttl_ms
        self._release = redis.register_script(_RELEASE)

    @property
    def version(self) -> str:
        return self.policy.version

    async def state(self) -> ControllerState:
        meta = await self._store.meta()
        # Cooldown counts from the last *adaptive* change only: a manual override already resets the
        # evaluation window when adaptive mode resumes, so it must not also start a cooldown.
        last = meta.get("last_adaptive_adjustment_at")
        marker = meta.get("eval_marker")
        return ControllerState(
            threshold=await self._store.get(),
            last_adjusted_at=float(last) if last else None,
            eval_marker=int(marker) if marker and marker.isdigit() else 0,
        )

    async def window(self, state: ControllerState | None = None) -> WindowStats:
        state = state or await self.state()
        return await self._repo.quality_window(after_id=state.eval_marker, limit=self.config.window, tiers=self._tiers)

    async def maybe_adjust(self) -> AdjustmentOutcome:
        token = secrets.token_hex(8)
        # Evaluations often finish together. Wait briefly for a concurrent check instead of
        # skipping: the window it saw may not have included this evaluation. The CAS below still
        # guarantees a single update per window.
        deadline = time.monotonic() + LOCK_WAIT_SECONDS
        while not await self._redis.set(LOCK_KEY, token, nx=True, px=self._lock_ttl_ms):
            if time.monotonic() >= deadline:
                return AdjustmentOutcome(False, "Another adjustment is in progress")
            await asyncio.sleep(0.05)
        try:
            return await self._adjust()
        finally:
            await self._release(keys=[LOCK_KEY], args=[token])

    async def _adjust(self) -> AdjustmentOutcome:
        if await self._store.mode() is RoutingMode.MANUAL:
            return AdjustmentOutcome(False, "Manual mode: adaptive updates paused")
        state = await self.state()
        stats = await self.window(state)
        await self._store.note_observation(average=stats.average, count=stats.count)
        now = self._clock()
        decision = self.policy.decide(state, stats, self.config, now)
        if decision.action == "hold":
            return AdjustmentOutcome(
                False, decision.reason, state.threshold, state.threshold, stats.average, stats.count
            )
        result = await self._store.compare_and_set(
            expected=state.threshold,
            new=decision.new_threshold,
            meta={
                "updated_at": now,
                "source": "adaptive",
                "previous_threshold": repr(state.threshold),
                "rolling_average_score": repr(round(stats.average or 0.0, 4)),
                "evaluation_count": stats.count,
                "last_adjustment_reason": decision.reason,
                "last_adjustment_at": now,
                "last_adaptive_adjustment_at": now,
                "eval_marker": stats.last_eval_id or state.eval_marker,
                "controller_version": self.version,
            },
        )
        if result != "ok":
            logger.info("threshold_adjustment_skipped", extra={"result": result})
            return AdjustmentOutcome(False, f"Not applied ({result})", state.threshold, state.threshold)
        logger.warning(
            "threshold_adjusted",
            extra={
                "previous": state.threshold,
                "new": decision.new_threshold,
                "average": stats.average,
                "count": stats.count,
                "reason": decision.reason,
            },
        )
        try:
            await self._repo.save_threshold_change(
                ThresholdChange(
                    previous_threshold=state.threshold,
                    new_threshold=decision.new_threshold,
                    rolling_quality_score=stats.average,
                    evaluation_count=stats.count,
                    adjustment_reason=decision.reason,
                    source="adaptive",
                    controller_version=self.version,
                )
            )
        except Exception as exc:  # audit write must not undo an applied change; surface it loudly
            logger.error("threshold_history_write_failed", extra={"error_type": type(exc).__name__})
        if self._publisher is not None:
            self._publisher.publish(
                EventType.THRESHOLD_ADJUSTED,
                previous_threshold=state.threshold,
                new_threshold=decision.new_threshold,
                rolling_average_score=stats.average,
                evaluation_count=stats.count,
                reason=decision.reason,
                source="adaptive",
                mode=RoutingMode.ADAPTIVE.value,
            )
        return AdjustmentOutcome(
            True, decision.reason, state.threshold, decision.new_threshold, stats.average, stats.count
        )
