"""Adaptive threshold controller: pure policy rules and the Redis-backed controller."""

from __future__ import annotations

import asyncio
import uuid

import pytest
from redis.asyncio import Redis

from app.resilience.redis_store import RoutingMode, ThresholdStore
from app.shadow_eval.adaptation import (
    ControllerConfig,
    ControllerState,
    StepHysteresisPolicy,
    ThresholdController,
)
from app.shadow_eval.repository import MemoryEvaluationRepository, WindowStats
from app.shadow_eval.schemas import EvaluationRecord, EvaluationStatus
from tests.conftest import FakeClock

CFG = ControllerConfig(min_evaluations=20, cooldown_seconds=120)
POLICY = StepHysteresisPolicy()
NOW = 1_700_000_000.0


def state(th: float = 0.55, last: float | None = None) -> ControllerState:
    return ControllerState(threshold=th, last_adjusted_at=last, eval_marker=0)


def stats(avg: float | None, n: int = 25) -> WindowStats:
    return WindowStats(n, avg, n)


# ----------------------------------------------------------------------------- pure policy
def test_low_quality_lowers_threshold_by_two_steps_for_large_gap() -> None:
    d = POLICY.decide(state(0.55), stats(3.6), CFG, NOW)
    assert d.action == "lower" and d.new_threshold == pytest.approx(0.45)
    assert "below target" in d.reason


def test_slightly_low_quality_lowers_by_one_step() -> None:
    d = POLICY.decide(state(0.55), stats(3.9), CFG, NOW)
    assert d.action == "lower" and d.new_threshold == pytest.approx(0.50)


def test_high_quality_cautiously_raises() -> None:
    d = POLICY.decide(state(0.45), stats(4.5), CFG, NOW)
    assert d.action == "raise" and d.new_threshold == pytest.approx(0.50)


def test_hysteresis_band_holds() -> None:
    for avg in (4.0, 4.1, 4.29):
        assert POLICY.decide(state(0.55), stats(avg), CFG, NOW).action == "hold"


def test_insufficient_evaluations_hold() -> None:
    d = POLICY.decide(state(0.55), stats(1.0, n=19), CFG, NOW)
    assert d.action == "hold" and "Insufficient" in d.reason
    assert POLICY.decide(state(0.55), WindowStats(0, None, None), CFG, NOW).action == "hold"


def test_cooldown_blocks_rapid_changes() -> None:
    d = POLICY.decide(state(0.55, last=NOW - 30), stats(2.0), CFG, NOW)
    assert d.action == "hold" and "Cooldown" in d.reason
    assert POLICY.decide(state(0.55, last=NOW - 121), stats(2.0), CFG, NOW).action == "lower"


def test_bounds_are_enforced() -> None:
    low = POLICY.decide(state(0.27), stats(1.0), CFG, NOW)
    assert low.new_threshold == pytest.approx(CFG.threshold_min)
    assert POLICY.decide(state(CFG.threshold_min), stats(1.0), CFG, NOW).action == "hold"
    high = POLICY.decide(state(0.83), stats(5.0), CFG, NOW)
    assert high.new_threshold == pytest.approx(CFG.threshold_max)
    assert POLICY.decide(state(CFG.threshold_max), stats(5.0), CFG, NOW).action == "hold"


# ----------------------------------------------------------------------------- Redis-backed controller
def ev(score: int, tier: str = "fast", status: EvaluationStatus = EvaluationStatus.COMPLETED) -> EvaluationRecord:
    return EvaluationRecord(
        request_id=str(uuid.uuid4()),
        candidate_model="test/fast",
        candidate_tier=tier,
        judge_model="test/frontier",
        overall_score=score if status is EvaluationStatus.COMPLETED else None,
        evaluation_status=status,
    )


async def seed(repo: MemoryEvaluationRepository, scores: list[int], **kw: object) -> None:
    for s in scores:
        await repo.save_evaluation(ev(s, **kw))  # type: ignore[arg-type]


@pytest.fixture
async def setup(redis: Redis) -> tuple[ThresholdController, ThresholdStore, MemoryEvaluationRepository, FakeClock]:
    clock = FakeClock(NOW)
    store = ThresholdStore(redis, 0.55, clock=clock)
    await store.seed()
    repo = MemoryEvaluationRepository()
    ctl = ThresholdController(
        redis=redis, store=store, repository=repo, config=CFG, tiers=frozenset({"fast"}), clock=clock
    )
    return ctl, store, repo, clock


@pytest.mark.redis
async def test_controller_lowers_then_consumes_window(setup) -> None:
    ctl, store, repo, clock = setup
    await seed(repo, [4, 3] * 10 + [4, 3, 4, 3, 3])  # 25 evals, avg 3.48
    out = await ctl.maybe_adjust()
    assert out.applied and out.new_threshold == pytest.approx(0.45)
    assert await store.get() == pytest.approx(0.45)
    meta = await store.meta()
    assert meta["source"] == "adaptive" and meta["eval_marker"] == "25"
    assert len(repo.changes) == 1 and repo.changes[0].previous_threshold == pytest.approx(0.55)

    # The same window cannot cause a second adjustment, even after the cooldown.
    clock.advance(1000)
    again = await ctl.maybe_adjust()
    assert not again.applied and "Insufficient" in again.reason


@pytest.mark.redis
async def test_failed_and_other_tier_evaluations_are_ignored(setup) -> None:
    ctl, store, repo, _ = setup
    await seed(repo, [1] * 30, tier="frontier")
    await seed(repo, [1] * 30, status=EvaluationStatus.FAILED)
    await seed(repo, [5] * 5)
    out = await ctl.maybe_adjust()
    assert not out.applied and out.count == 5
    assert await store.get() == pytest.approx(0.55)


@pytest.mark.redis
async def test_manual_mode_prevents_automatic_updates(setup) -> None:
    ctl, store, repo, _ = setup
    await store.set_manual(0.7)
    await seed(repo, [1] * 30)
    out = await ctl.maybe_adjust()
    assert not out.applied and "Manual" in out.reason
    assert await store.get() == pytest.approx(0.7) and await store.mode() is RoutingMode.MANUAL

    # Resuming adaptive mode restarts the window after the newest evaluation.
    await store.set_adaptive(eval_marker=await repo.latest_eval_id())
    assert not (await ctl.maybe_adjust()).applied
    await seed(repo, [1] * 20)
    out = await ctl.maybe_adjust()
    assert out.applied and out.new_threshold == pytest.approx(0.6)


@pytest.mark.redis
async def test_compare_and_set_rejects_stale_and_manual_updates(redis: Redis) -> None:
    store = ThresholdStore(redis, 0.55)
    await store.seed()
    assert await store.compare_and_set(expected=0.40, new=0.35, meta={"source": "adaptive"}) == "conflict"
    assert await store.compare_and_set(expected=0.55, new=0.50, meta={"source": "adaptive"}) == "ok"
    await store.set_manual(0.9)
    assert await store.compare_and_set(expected=0.9, new=0.85, meta={"source": "adaptive"}) == "manual"
    assert await store.get() == pytest.approx(0.9)


@pytest.mark.redis
async def test_concurrent_adjustments_apply_exactly_once(setup) -> None:
    ctl, store, repo, _ = setup
    await seed(repo, [2] * 30)
    outcomes = await asyncio.gather(*(ctl.maybe_adjust() for _ in range(10)))
    assert sum(o.applied for o in outcomes) == 1
    assert await store.get() == pytest.approx(0.45)
    assert len(repo.changes) == 1


@pytest.mark.redis
async def test_concurrent_controllers_on_separate_instances(redis: Redis) -> None:
    """Two gateway instances (separate controller objects) sharing Redis still apply once."""
    store = ThresholdStore(redis, 0.55)
    await store.seed()
    repo = MemoryEvaluationRepository()
    await seed(repo, [2] * 30)
    ctls = [
        ThresholdController(
            redis=redis, store=ThresholdStore(redis, 0.55), repository=repo, config=CFG, tiers=frozenset({"fast"})
        )
        for _ in range(3)
    ]
    outcomes = await asyncio.gather(*(c.maybe_adjust() for c in ctls for _ in range(3)))
    assert sum(o.applied for o in outcomes) == 1
    assert await store.get() == pytest.approx(0.45)


@pytest.mark.redis
async def test_judge_unavailable_retains_threshold(setup) -> None:
    """No evaluations arriving (judge down) means no adjustment: the last valid threshold stays."""
    ctl, store, _, clock = setup
    for _ in range(3):
        clock.advance(500)
        assert not (await ctl.maybe_adjust()).applied
    assert await store.get() == pytest.approx(0.55)
