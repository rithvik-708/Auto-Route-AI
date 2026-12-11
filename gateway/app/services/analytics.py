"""Read-side analytics over PostgreSQL telemetry and evaluations (dashboard API).

Each panel is one aggregate query (no N+1). Costs are summed only over rows that carry provider-
reported usage; rows without usage are counted and reported, never estimated.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import Float, Select, and_, cast, func, literal, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.sql.elements import ColumnElement

from app.db.models import InferenceRequest, RoutingThresholdHistory, ShadowEvaluation

IR = InferenceRequest
SE = ShadowEvaluation

REQUEST_SORTS: dict[str, ColumnElement[Any]] = {
    "timestamp": IR.timestamp,
    "latency_ms": IR.latency_ms,
    "cost": IR.simulated_total_cost,
    "complexity": IR.complexity_score,
}
EVAL_SORTS: dict[str, ColumnElement[Any]] = {
    "created_at": SE.created_at,
    "overall_score": SE.overall_score,
    "evaluation_latency_ms": SE.evaluation_latency_ms,
}


def _f(value: Any, digits: int = 8) -> float | None:
    return None if value is None else round(float(value), digits)


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value else None


def _since(hours: int) -> datetime:
    return datetime.now(UTC) - timedelta(hours=hours)


def bucket_seconds(hours: int, points: int = 60) -> int:
    """Bucket width giving about ``points`` buckets, rounded to a whole minute (min 60 s)."""
    return max(60, round(hours * 3600 / points / 60) * 60)


def _bucket(col: ColumnElement[Any], seconds: int) -> ColumnElement[Any]:
    epoch = func.extract("epoch", col)
    return func.to_timestamp(func.floor(epoch / seconds) * seconds)


def _p(pct: float, col: ColumnElement[Any]) -> ColumnElement[Any]:
    return func.percentile_cont(pct).within_group(col)


class AnalyticsService:
    def __init__(self, sessionmaker: async_sessionmaker[AsyncSession]) -> None:
        self._sm = sessionmaker

    async def _one(self, stmt: Select[Any]) -> Any:
        async with self._sm() as session:
            return (await session.execute(stmt)).one()

    async def _all(self, stmt: Select[Any]) -> list[Any]:
        async with self._sm() as session:
            return list((await session.execute(stmt)).all())

    # ------------------------------------------------------------------ costs / overview
    async def costs(self, hours: int) -> dict[str, Any]:
        has_usage = and_(IR.input_tokens.is_not(None), IR.output_tokens.is_not(None))
        row = await self._one(
            select(
                func.count(),
                func.count().filter(IR.success.is_(True)),
                func.count().filter(and_(IR.success.is_(True), has_usage)),
                func.count().filter(IR.fallback_triggered.is_(True)),
                func.count().filter(IR.streaming.is_(True)),
                func.sum(IR.simulated_total_cost),
                func.sum(IR.frontier_baseline_cost),
                func.sum(IR.simulated_savings),
                func.sum(IR.input_tokens),
                func.sum(IR.output_tokens),
            ).where(IR.timestamp >= _since(hours))
        )
        total, ok, with_usage, fallbacks, streaming, actual, baseline, savings, tin, tout = row
        actual, baseline, savings = (float(x or 0.0) for x in (actual, baseline, savings))
        # Shadow-Eval overhead: judge calls made in the same window (judge tokens x the judge
        # model's simulated price). Evaluations whose judge usage was not reported are counted.
        evals, judged_with_cost, judge_cost = await self._one(
            select(
                func.count(),
                func.count(SE.judge_cost),
                func.sum(SE.judge_cost),
            ).where(SE.created_at >= _since(hours), SE.evaluation_status == "completed")
        )
        judge_cost = float(judge_cost or 0.0)
        net_cost = actual + judge_cost
        net_savings = baseline - net_cost
        coverage = "none" if with_usage == 0 else ("complete" if with_usage == ok else "partial")
        return {
            "window_hours": hours,
            "requests": {
                "total": total,
                "successful": ok,
                "failed": total - ok,
                "with_usage": with_usage,
                "without_usage": ok - with_usage,
                "fallbacks": fallbacks,
                "streaming": streaming,
            },
            "tokens": {"input": int(tin or 0), "output": int(tout or 0)},
            "costs": {
                "actual_cost": round(actual, 8),
                "frontier_baseline_cost": round(baseline, 8),
                "savings": round(savings, 8),
                "savings_pct": round(savings / baseline * 100, 2) if baseline > 0 else None,
                "avg_cost_per_request": round(actual / with_usage, 10) if with_usage else None,
                # Cost figures cover only requests with provider-reported usage.
                "coverage": coverage,
                "basis": "provider_reported_usage",
                # Net accounting: Net Cost = user inference + Shadow-Eval judge cost;
                # Net Savings = all-frontier baseline - Net Cost.
                "shadow_eval_cost": round(judge_cost, 8),
                "shadow_evaluations": evals,
                "shadow_evaluations_without_cost": evals - judged_with_cost,
                "net_cost": round(net_cost, 8),
                "net_savings": round(net_savings, 8),
                "net_savings_pct": round(net_savings / baseline * 100, 2) if baseline > 0 else None,
                "pricing": "simulated",
            },
        }

    async def tier_distribution(self, hours: int) -> list[dict[str, Any]]:
        # Labelled so GROUP BY reuses the select expression: two separate bind parameters for
        # "unrouted" would otherwise make PostgreSQL treat them as different expressions.
        tier = func.coalesce(IR.selected_tier, literal("unrouted")).label("tier")
        rows = await self._all(
            select(
                tier,
                func.count(),
                func.count().filter(IR.fallback_triggered.is_(True)),
                func.count().filter(IR.success.is_(False)),
            )
            .where(IR.timestamp >= _since(hours))
            .group_by(tier)
        )
        return [{"tier": t, "requests": n, "fallbacks": fb, "failed": failed} for t, n, fb, failed in rows]

    async def overview(self, hours: int) -> dict[str, Any]:
        costs = await self.costs(hours)
        costs["tiers"] = await self.tier_distribution(hours)
        costs["latency"] = (await self.latency(hours, include_series=False))["summary"]
        return costs

    # ------------------------------------------------------------------ latency
    async def latency(self, hours: int, *, include_series: bool = True) -> dict[str, Any]:
        since = _since(hours)
        ok = and_(IR.timestamp >= since, IR.success.is_(True))
        provider = IR.latency_ms - IR.gateway_overhead_ms
        row = await self._one(
            select(
                func.count(),
                func.avg(IR.latency_ms),
                _p(0.5, IR.latency_ms),
                _p(0.95, IR.latency_ms),
                func.avg(provider),
                _p(0.95, provider),
                func.avg(IR.gateway_overhead_ms),
                _p(0.5, IR.time_to_first_token_ms),
                _p(0.95, IR.time_to_first_token_ms),
                func.count(IR.time_to_first_token_ms),
            ).where(ok)
        )
        n, avg, p50, p95, pavg, pp95, overhead, t50, t95, tn = row
        out: dict[str, Any] = {
            "window_hours": hours,
            "summary": {
                "requests": n,
                "gateway_avg_ms": _f(avg, 2),
                "gateway_p50_ms": _f(p50, 2),
                "gateway_p95_ms": _f(p95, 2),
                # Provider latency = total minus measured gateway overhead (non-streaming requests).
                "provider_avg_ms": _f(pavg, 2),
                "provider_p95_ms": _f(pp95, 2),
                "gateway_overhead_avg_ms": _f(overhead, 3),
                "ttft_p50_ms": _f(t50, 2),
                "ttft_p95_ms": _f(t95, 2),
                "ttft_samples": tn,
            },
        }
        if include_series:
            secs = bucket_seconds(hours)
            b = _bucket(IR.timestamp, secs).label("bucket")
            rows = await self._all(
                select(
                    b,
                    func.count(),
                    func.avg(IR.latency_ms),
                    _p(0.95, IR.latency_ms),
                    func.avg(provider),
                    func.avg(IR.time_to_first_token_ms),
                )
                .where(ok)
                .group_by(b)
                .order_by(b)
            )
            out["bucket_seconds"] = secs
            out["series"] = [
                {
                    "bucket": _iso(bk),
                    "requests": cnt,
                    "gateway_avg_ms": _f(a, 2),
                    "gateway_p95_ms": _f(q, 2),
                    "provider_avg_ms": _f(pa, 2),
                    "ttft_avg_ms": _f(tt, 2),
                }
                for bk, cnt, a, q, pa, tt in rows
            ]
        return out

    async def cost_series(self, hours: int) -> dict[str, Any]:
        secs = bucket_seconds(hours)
        b = _bucket(IR.timestamp, secs).label("bucket")
        rows = await self._all(
            select(
                b,
                func.count(),
                func.sum(IR.simulated_total_cost),
                func.sum(IR.frontier_baseline_cost),
                func.sum(IR.simulated_savings),
                func.count().filter(IR.selected_tier == "fast"),
                func.count().filter(IR.selected_tier == "balanced"),
                func.count().filter(IR.selected_tier == "frontier"),
                func.count().filter(IR.selected_tier == "backup"),
            )
            .where(IR.timestamp >= _since(hours))
            .group_by(b)
            .order_by(b)
        )
        return {
            "bucket_seconds": secs,
            "series": [
                {
                    "bucket": _iso(bk),
                    "requests": n,
                    "actual_cost": _f(c or 0.0),
                    "frontier_baseline_cost": _f(bl or 0.0),
                    "savings": _f(sv or 0.0),
                    "fast": f,
                    "balanced": bal,
                    "frontier": fr,
                    "backup": bk2,
                }
                for bk, n, c, bl, sv, f, bal, fr, bk2 in rows
            ],
        }

    # ------------------------------------------------------------------ request history
    async def requests(
        self,
        *,
        hours: int,
        page: int,
        page_size: int,
        tier: str | None,
        model: str | None,
        success: bool | None,
        fallback: bool | None,
        sort: str,
        descending: bool,
    ) -> dict[str, Any]:
        conds: list[ColumnElement[bool]] = [IR.timestamp >= _since(hours)]
        if tier:
            conds.append(IR.selected_tier == tier)
        if model:
            conds.append(IR.selected_model == model)
        if success is not None:
            conds.append(IR.success.is_(success))
        if fallback is not None:
            conds.append(IR.fallback_triggered.is_(fallback))
        order = REQUEST_SORTS[sort]
        stmt = (
            select(IR, func.count().over().label("total"))
            .where(*conds)
            .order_by(order.desc().nulls_last() if descending else order.asc().nulls_last(), IR.id)
            .limit(page_size)
            .offset((page - 1) * page_size)
        )
        rows = await self._all(stmt)
        total = rows[0][1] if rows else await self._count(conds)
        return {
            "page": page,
            "page_size": page_size,
            "total": total,
            "items": [self._request_item(r[0]) for r in rows],
        }

    async def _count(self, conds: list[ColumnElement[bool]]) -> int:
        (n,) = await self._one(select(func.count()).select_from(IR).where(*conds))
        return int(n)

    @staticmethod
    def _request_item(r: InferenceRequest) -> dict[str, Any]:
        return {
            "request_id": str(r.request_id),
            "timestamp": _iso(r.timestamp),
            "prompt_snippet": r.prompt_snippet,  # NULL unless TELEMETRY_STORE_PROMPT_SNIPPET
            "complexity": r.complexity_score,
            "model": r.selected_model,
            "tier": r.selected_tier,
            "latency_ms": r.latency_ms,
            "ttft_ms": r.time_to_first_token_ms,
            "input_tokens": r.input_tokens,
            "output_tokens": r.output_tokens,
            "cost": r.simulated_total_cost,
            "savings": r.simulated_savings,
            "usage_available": r.input_tokens is not None and r.output_tokens is not None,
            "fallback": r.fallback_triggered,
            "status": r.http_status,
            "success": r.success,
            "streaming": r.streaming,
            "error_type": r.error_type,
        }

    # ------------------------------------------------------------------ providers
    async def provider_metrics(self, hours: int, points: int = 24) -> dict[str, dict[str, Any]]:
        since = _since(hours)
        rows = await self._all(
            select(
                IR.selected_model,
                func.count(),
                func.count().filter(IR.success.is_(False)),
                func.count().filter(IR.http_status == 429),
                func.count().filter(IR.http_status >= 500),
                _p(0.95, IR.latency_ms).filter(IR.success.is_(True)),
                func.max(IR.timestamp).filter(IR.success.is_(True)),
                func.max(IR.timestamp).filter(IR.success.is_(False)),
            )
            .where(IR.timestamp >= since, IR.selected_model.is_not(None))
            .group_by(IR.selected_model)
        )
        out: dict[str, dict[str, Any]] = {}
        for model, n, failed, r429, r5xx, p95, last_ok, last_fail in rows:
            out[model] = {
                "requests": n,
                "failed": failed,
                "http_429": r429,
                "http_5xx": r5xx,
                "error_rate": round(failed / n, 4) if n else None,
                "p95_latency_ms": _f(p95, 2),
                "last_success_at": _iso(last_ok),
                "last_failure_at": _iso(last_fail),
                "sparkline": [],
            }
        secs = bucket_seconds(hours, points)
        b = _bucket(IR.timestamp, secs).label("bucket")
        spark = await self._all(
            select(IR.selected_model, b, func.avg(IR.latency_ms), func.count())
            .where(IR.timestamp >= since, IR.success.is_(True), IR.selected_model.is_not(None))
            .group_by(IR.selected_model, b)
            .order_by(IR.selected_model, b)
        )
        for model, bk, avg, n in spark:
            if model in out:
                out[model]["sparkline"].append({"bucket": _iso(bk), "avg_latency_ms": _f(avg, 1), "requests": n})
        return out

    # ------------------------------------------------------------------ evaluations
    async def evaluations(
        self,
        *,
        page: int,
        page_size: int,
        model: str | None,
        status: str | None,
        min_score: int | None,
        max_score: int | None,
        sort: str,
        descending: bool,
    ) -> dict[str, Any]:
        conds: list[ColumnElement[bool]] = []
        if model:
            conds.append(SE.candidate_model == model)
        if status:
            conds.append(SE.evaluation_status == status)
        if min_score is not None:
            conds.append(SE.overall_score >= min_score)
        if max_score is not None:
            conds.append(SE.overall_score <= max_score)
        order = EVAL_SORTS[sort]
        stmt = (
            select(SE, func.count().over().label("total"))
            .where(*conds)
            .order_by(order.desc().nulls_last() if descending else order.asc().nulls_last(), SE.id.desc())
            .limit(page_size)
            .offset((page - 1) * page_size)
        )
        rows = await self._all(stmt)
        if rows:
            total = rows[0][1]
        else:
            (total,) = await self._one(select(func.count()).select_from(SE).where(*conds))
        return {
            "page": page,
            "page_size": page_size,
            "total": int(total),
            "items": [self._eval_item(r[0], include_text=False) for r in rows],
        }

    async def evaluation(self, request_id: uuid.UUID, *, include_text: bool) -> dict[str, Any] | None:
        rows = await self._all(select(SE).where(SE.request_id == request_id).order_by(SE.id.desc()).limit(1))
        return self._eval_item(rows[0][0], include_text=include_text) if rows else None

    @staticmethod
    def _eval_item(e: ShadowEvaluation, *, include_text: bool) -> dict[str, Any]:
        item: dict[str, Any] = {
            "id": e.id,
            "request_id": str(e.request_id),
            "candidate_model": e.candidate_model,
            "candidate_tier": e.candidate_tier,
            "judge_model": e.judge_model,
            "complexity": e.complexity_score,
            "overall_score": e.overall_score,
            "dimensions": {
                "correctness": e.correctness_score,
                "completeness": e.completeness_score,
                "relevance": e.relevance_score,
                "clarity": e.clarity_score,
                "instruction_following": e.instruction_following_score,
            },
            "reason": e.reason,
            "needs_stronger_model": e.needs_stronger_model,
            "evaluation_latency_ms": e.evaluation_latency_ms,
            "queue_wait_ms": e.queue_wait_ms,
            "status": e.evaluation_status,
            "error_type": e.error_type,
            "attempts": e.attempts,
            # Simulated judge cost (None when the provider reported no usage: unknown, not zero).
            "judge_input_tokens": e.judge_input_tokens,
            "judge_output_tokens": e.judge_output_tokens,
            "judge_cost": e.judge_cost,
            "created_at": _iso(e.created_at),
        }
        if include_text:
            item["prompt_text"] = e.prompt_text
            item["candidate_text"] = e.candidate_text
        return item

    async def evaluation_summary(self, hours: int) -> dict[str, Any]:
        since = _since(hours)
        done = and_(SE.created_at >= since, SE.evaluation_status == "completed")
        row = await self._one(
            select(
                func.count().filter(SE.evaluation_status == "completed"),
                func.count().filter(SE.evaluation_status == "failed"),
                func.avg(cast(SE.overall_score, Float)).filter(SE.evaluation_status == "completed"),
                func.avg(SE.correctness_score),
                func.avg(SE.completeness_score),
                func.avg(SE.relevance_score),
                func.avg(SE.clarity_score),
                func.avg(SE.instruction_following_score),
                func.count().filter(SE.needs_stronger_model.is_(True)),
                func.avg(SE.evaluation_latency_ms),
            ).where(SE.created_at >= since)
        )
        completed, failed, avg, c1, c2, c3, c4, c5, stronger, lat = row
        dist_rows = await self._all(
            select(SE.overall_score, func.count()).where(done).group_by(SE.overall_score).order_by(SE.overall_score)
        )
        distribution = {str(s): 0 for s in range(1, 6)}
        for score, n in dist_rows:
            if score is not None:
                distribution[str(score)] = n
        by_model = await self._all(
            select(
                SE.candidate_model,
                func.count(),
                func.avg(cast(SE.overall_score, Float)),
                func.count().filter(SE.evaluation_status == "failed"),
            )
            .where(SE.created_at >= since)
            .group_by(SE.candidate_model)
            .order_by(func.count().desc())
        )
        secs = bucket_seconds(hours, 48)
        b = _bucket(SE.created_at, secs).label("bucket")
        trend = await self._all(
            select(
                b,
                func.count(),
                func.avg(cast(SE.overall_score, Float)),
                func.avg(SE.correctness_score),
                func.avg(SE.completeness_score),
                func.avg(SE.relevance_score),
                func.avg(SE.clarity_score),
                func.avg(SE.instruction_following_score),
            )
            .where(done)
            .group_by(b)
            .order_by(b)
        )
        return {
            "window_hours": hours,
            "label": "AI judge estimate (not human-verified)",
            "completed": completed,
            "failed": failed,
            "average_score": _f(avg, 3),
            "dimension_averages": {
                "correctness": _f(c1, 3),
                "completeness": _f(c2, 3),
                "relevance": _f(c3, 3),
                "clarity": _f(c4, 3),
                "instruction_following": _f(c5, 3),
            },
            "needs_stronger_model": stronger,
            "avg_evaluation_latency_ms": _f(lat, 1),
            "score_distribution": distribution,
            "by_model": [
                {"model": m, "evaluations": n, "average_score": _f(a, 3), "failed": fl} for m, n, a, fl in by_model
            ],
            "bucket_seconds": secs,
            "trend": [
                {
                    "bucket": _iso(bk),
                    "evaluations": n,
                    "average_score": _f(a, 3),
                    "correctness": _f(d1, 3),
                    "completeness": _f(d2, 3),
                    "relevance": _f(d3, 3),
                    "clarity": _f(d4, 3),
                    "instruction_following": _f(d5, 3),
                }
                for bk, n, a, d1, d2, d3, d4, d5 in trend
            ],
        }

    # ------------------------------------------------------------------ routing history
    async def threshold_history(self, limit: int) -> list[dict[str, Any]]:
        H = RoutingThresholdHistory
        rows = await self._all(select(H).order_by(H.id.desc()).limit(limit))
        return [
            {
                "id": h.id,
                "previous_threshold": h.previous_threshold,
                "new_threshold": h.new_threshold,
                "rolling_quality_score": _f(h.rolling_quality_score, 3),
                "evaluation_count": h.evaluation_count,
                "adjustment_reason": h.adjustment_reason,
                "source": h.source,
                "controller_version": h.controller_version,
                "created_at": _iso(h.created_at),
            }
            for (h,) in reversed(rows)
        ]


def tier_share(tiers: list[dict[str, Any]]) -> dict[str, float]:
    total = sum(t["requests"] for t in tiers) or 0
    return {t["tier"]: round(t["requests"] / total, 4) for t in tiers} if total else {}
