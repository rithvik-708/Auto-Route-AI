"""Analytics queries and evaluation persistence against real PostgreSQL."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import insert
from sqlalchemy.ext.asyncio import AsyncEngine

from app.db.models import InferenceRequest
from app.db.session import create_sessionmaker
from app.services.analytics import AnalyticsService, bucket_seconds, tier_share
from app.shadow_eval.repository import PostgresEvaluationRepository, ThresholdChange
from app.shadow_eval.schemas import EvaluationRecord, EvaluationStatus

pytestmark = pytest.mark.postgres


def row(**kw: object) -> dict[str, object]:
    base: dict[str, object] = {
        "request_id": uuid.uuid4(),
        "timestamp": datetime.now(UTC) - timedelta(minutes=5),
        "requested_model": "auto",
        "selected_model": "test/fast",
        "selected_tier": "fast",
        "complexity_score": 0.2,
        "fallback_triggered": False,
        "input_tokens": 1000,
        "output_tokens": 1000,
        "latency_ms": 100.0,
        "gateway_overhead_ms": 2.0,
        "simulated_total_cost": 0.0006,
        "frontier_baseline_cost": 0.015,
        "simulated_savings": 0.0144,
        "http_status": 200,
        "success": True,
        "streaming": False,
        "attempts": 1,
    }
    base.update(kw)
    return base


@pytest.fixture
async def analytics(engine: AsyncEngine) -> AnalyticsService:
    return AnalyticsService(create_sessionmaker(engine))


async def insert_rows(engine: AsyncEngine, rows: list[dict[str, object]]) -> None:
    # executemany takes its column list from the first row, so give every row the same keys.
    keys = {k for r in rows for k in r}
    rows = [{k: r.get(k) for k in keys} for r in rows]
    async with engine.begin() as conn:
        await conn.execute(insert(InferenceRequest), rows)


async def test_costs_are_computed_from_persisted_usage(engine: AsyncEngine, analytics: AnalyticsService) -> None:
    await insert_rows(
        engine,
        [
            row(),
            row(),
            row(
                selected_tier="frontier",
                selected_model="test/frontier",
                simulated_total_cost=0.015,
                simulated_savings=0.0,
            ),
            # success without usage: counted, never priced
            row(
                input_tokens=None,
                output_tokens=None,
                simulated_total_cost=None,
                frontier_baseline_cost=None,
                simulated_savings=None,
            ),
            row(
                success=False,
                http_status=429,
                input_tokens=None,
                output_tokens=None,
                simulated_total_cost=None,
                frontier_baseline_cost=None,
                simulated_savings=None,
                error_type="rate_limited",
            ),
            row(timestamp=datetime.now(UTC) - timedelta(days=3)),  # outside the 24 h window
        ],
    )
    data = await analytics.costs(24)
    req, costs = data["requests"], data["costs"]
    assert req == {
        "total": 5,
        "successful": 4,
        "failed": 1,
        "with_usage": 3,
        "without_usage": 1,
        "fallbacks": 0,
        "streaming": 0,
    }
    assert costs["actual_cost"] == pytest.approx(0.0006 * 2 + 0.015)
    assert costs["frontier_baseline_cost"] == pytest.approx(0.015 * 3)
    assert costs["savings"] == pytest.approx(0.0144 * 2)
    assert costs["savings_pct"] == pytest.approx(0.0288 / 0.045 * 100, rel=1e-3)
    assert costs["avg_cost_per_request"] == pytest.approx((0.0012 + 0.015) / 3)
    assert costs["coverage"] == "partial"
    # No evaluations yet: net cost equals inference cost.
    assert costs["shadow_eval_cost"] == 0 and costs["net_cost"] == pytest.approx(costs["actual_cost"])
    assert costs["pricing"] == "simulated"


async def test_net_cost_includes_shadow_eval_judge_cost(engine: AsyncEngine, analytics: AnalyticsService) -> None:
    await insert_rows(engine, [row(), row()])  # actual 0.0012, baseline 0.030
    repo = PostgresEvaluationRepository(create_sessionmaker(engine))

    def ev(cost: float | None, status: EvaluationStatus = EvaluationStatus.COMPLETED) -> EvaluationRecord:
        return EvaluationRecord(
            request_id=str(uuid.uuid4()),
            candidate_model="test/fast",
            candidate_tier="fast",
            judge_model="test/frontier",
            overall_score=4 if status is EvaluationStatus.COMPLETED else None,
            evaluation_status=status,
            judge_cost=cost,
        )

    for record in (ev(0.002), ev(0.003), ev(None), ev(None, EvaluationStatus.FAILED)):
        await repo.save_evaluation(record)
    costs = (await analytics.costs(24))["costs"]
    assert costs["shadow_eval_cost"] == pytest.approx(0.005)
    assert costs["shadow_evaluations"] == 3 and costs["shadow_evaluations_without_cost"] == 1
    assert costs["net_cost"] == pytest.approx(0.0012 + 0.005)
    assert costs["net_savings"] == pytest.approx(0.030 - 0.0062)
    assert costs["net_savings_pct"] == pytest.approx((0.030 - 0.0062) / 0.030 * 100, rel=1e-3)


async def test_empty_window_is_well_defined(analytics: AnalyticsService) -> None:
    data = await analytics.overview(24)
    assert data["requests"]["total"] == 0
    assert data["costs"]["savings_pct"] is None and data["costs"]["avg_cost_per_request"] is None
    assert data["costs"]["coverage"] == "none" and data["tiers"] == []
    assert data["latency"]["gateway_p95_ms"] is None


async def test_tier_distribution_and_latency(engine: AsyncEngine, analytics: AnalyticsService) -> None:
    await insert_rows(
        engine,
        [row(latency_ms=float(i * 10)) for i in range(1, 11)]
        + [row(selected_tier="frontier", fallback_triggered=True, latency_ms=500.0)]
        + [row(streaming=True, time_to_first_token_ms=80.0, gateway_overhead_ms=None, latency_ms=300.0)],
    )
    tiers = {t["tier"]: t for t in await analytics.tier_distribution(24)}
    assert tiers["fast"]["requests"] == 11 and tiers["frontier"]["fallbacks"] == 1
    assert tier_share(list(tiers.values()))["frontier"] == pytest.approx(1 / 12, rel=1e-3)
    lat = await analytics.latency(24)
    s = lat["summary"]
    assert s["requests"] == 12 and s["gateway_p50_ms"] == pytest.approx(65.0)
    assert s["provider_avg_ms"] is not None and s["ttft_p50_ms"] == pytest.approx(80.0) and s["ttft_samples"] == 1
    assert sum(b["requests"] for b in lat["series"]) == 12


async def test_request_history_pagination_filters_and_sorting(engine: AsyncEngine, analytics: AnalyticsService) -> None:
    now = datetime.now(UTC)
    await insert_rows(
        engine,
        [row(timestamp=now - timedelta(seconds=i), latency_ms=float(i)) for i in range(30)]
        + [row(selected_tier="frontier", success=False, http_status=503) for _ in range(3)],
    )
    page1 = await analytics.requests(
        hours=24,
        page=1,
        page_size=10,
        tier="fast",
        model=None,
        success=None,
        fallback=None,
        sort="timestamp",
        descending=True,
    )
    page3 = await analytics.requests(
        hours=24,
        page=3,
        page_size=10,
        tier="fast",
        model=None,
        success=None,
        fallback=None,
        sort="timestamp",
        descending=True,
    )
    assert page1["total"] == 30 and len(page1["items"]) == 10 and len(page3["items"]) == 10
    assert page1["items"][0]["latency_ms"] == 0.0 and page3["items"][-1]["latency_ms"] == 29.0
    failed = await analytics.requests(
        hours=24,
        page=1,
        page_size=10,
        tier=None,
        model=None,
        success=False,
        fallback=None,
        sort="latency_ms",
        descending=True,
    )
    assert failed["total"] == 3 and all(not i["success"] for i in failed["items"])
    assert failed["items"][0]["prompt_snippet"] is None
    empty = await analytics.requests(
        hours=24,
        page=99,
        page_size=10,
        tier=None,
        model=None,
        success=None,
        fallback=None,
        sort="timestamp",
        descending=True,
    )
    assert empty["items"] == [] and empty["total"] == 33


async def test_provider_metrics(engine: AsyncEngine, analytics: AnalyticsService) -> None:
    await insert_rows(engine, [row(), row(), row(success=False, http_status=429), row(success=False, http_status=503)])
    m = (await analytics.provider_metrics(24))["test/fast"]
    assert m["requests"] == 4 and m["http_429"] == 1 and m["http_5xx"] == 1 and m["error_rate"] == 0.5
    assert m["last_success_at"] and m["last_failure_at"] and m["sparkline"]


def evaluation(score: int | None, status: EvaluationStatus = EvaluationStatus.COMPLETED, **kw: object):
    base: dict[str, object] = {
        "request_id": str(uuid.uuid4()),
        "candidate_model": "test/fast",
        "candidate_tier": "fast",
        "judge_model": "test/frontier",
        "overall_score": score,
        "correctness_score": score,
        "completeness_score": score,
        "relevance_score": score,
        "clarity_score": score,
        "instruction_following_score": score,
        "reason": "ok" if score else None,
        "needs_stronger_model": score is not None and score < 3,
        "evaluation_latency_ms": 1500.0,
        "evaluation_status": status,
    }
    base.update(kw)
    return EvaluationRecord(**base)  # type: ignore[arg-type]


async def test_evaluations_persist_and_feed_controller_window(engine: AsyncEngine, analytics: AnalyticsService) -> None:
    repo = PostgresEvaluationRepository(create_sessionmaker(engine))
    ids = [await repo.save_evaluation(evaluation(s)) for s in (5, 4, 3, 2)]
    await repo.save_evaluation(evaluation(None, EvaluationStatus.FAILED, error_type="judge_timeout"))
    await repo.save_evaluation(evaluation(1, candidate_tier="balanced"))
    assert ids == sorted(ids)

    window = await repo.quality_window(after_id=0, limit=50, tiers=frozenset({"fast"}))
    assert window.count == 4 and window.average == pytest.approx(3.5) and window.last_eval_id == ids[-1]
    window = await repo.quality_window(after_id=ids[1], limit=50, tiers=frozenset({"fast"}))
    assert window.count == 2 and window.average == pytest.approx(2.5)
    assert (await repo.quality_window(after_id=0, limit=2, tiers=frozenset({"fast"}))).average == pytest.approx(2.5)

    summary = await analytics.evaluation_summary(24)
    assert summary["completed"] == 5 and summary["failed"] == 1
    assert summary["score_distribution"] == {"1": 1, "2": 1, "3": 1, "4": 1, "5": 1}
    assert summary["dimension_averages"]["correctness"] == pytest.approx(3.0)
    assert summary["needs_stronger_model"] == 2 and "AI judge" in summary["label"]
    assert {m["model"] for m in summary["by_model"]} == {"test/fast"}

    listing = await analytics.evaluations(
        page=1,
        page_size=3,
        model=None,
        status="completed",
        min_score=3,
        max_score=None,
        sort="overall_score",
        descending=True,
    )
    assert listing["total"] == 3 and [i["overall_score"] for i in listing["items"]] == [5, 4, 3]
    assert "prompt_text" not in listing["items"][0]


async def test_evaluation_detail_hides_payloads_unless_allowed(
    engine: AsyncEngine, analytics: AnalyticsService
) -> None:
    repo = PostgresEvaluationRepository(create_sessionmaker(engine))
    rec = evaluation(4, prompt_text="the prompt", candidate_text="the answer")
    await repo.save_evaluation(rec)
    hidden = await analytics.evaluation(uuid.UUID(rec.request_id), include_text=False)
    shown = await analytics.evaluation(uuid.UUID(rec.request_id), include_text=True)
    assert hidden is not None and "prompt_text" not in hidden
    assert shown is not None and shown["prompt_text"] == "the prompt"
    assert await analytics.evaluation(uuid.uuid4(), include_text=False) is None


async def test_evaluation_detail_reports_judge_cost(engine: AsyncEngine, analytics: AnalyticsService) -> None:
    repo = PostgresEvaluationRepository(create_sessionmaker(engine))
    priced = evaluation(4).model_copy(
        update={"judge_input_tokens": 900, "judge_output_tokens": 100, "judge_cost": 0.0039}
    )
    unpriced = evaluation(4)
    for rec in (priced, unpriced):
        await repo.save_evaluation(rec)
    a = await analytics.evaluation(uuid.UUID(priced.request_id), include_text=False)
    b = await analytics.evaluation(uuid.UUID(unpriced.request_id), include_text=False)
    assert a is not None and a["judge_cost"] == pytest.approx(0.0039)
    assert a["judge_input_tokens"] == 900 and a["judge_output_tokens"] == 100
    assert b is not None and b["judge_cost"] is None  # unknown usage stays unknown


async def test_threshold_history_and_retention(engine: AsyncEngine, analytics: AnalyticsService) -> None:
    repo = PostgresEvaluationRepository(create_sessionmaker(engine))
    for prev, new in ((0.55, 0.45), (0.45, 0.5)):
        await repo.save_threshold_change(
            ThresholdChange(prev, new, 3.6, 25, "Quality below target", "adaptive", "step-hysteresis-v1")
        )
    history = await analytics.threshold_history(10)
    assert [h["new_threshold"] for h in history] == [0.45, 0.5]  # chronological
    assert history[0]["controller_version"] == "step-hysteresis-v1"

    await repo.save_evaluation(evaluation(4, created_at=datetime.now(UTC) - timedelta(days=40)))
    await repo.save_evaluation(evaluation(4))
    assert await repo.purge_older_than(datetime.now(UTC) - timedelta(days=30)) == 1


def test_bucket_width() -> None:
    assert bucket_seconds(1) == 60 and bucket_seconds(24) == 1440 and bucket_seconds(720) == 43200
