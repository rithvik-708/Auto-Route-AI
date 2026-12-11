"""Day 2 integration: real app + Redis + mocked NIM. The judge is the mocked frontier model.

Covers: responses never wait for the judge, streams are evaluated only after completion,
failed/partial streams are never evaluated, routing modes/history endpoints, shadow-eval config
validation, events published for inference, and admin protection of the new endpoints.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest
import respx
from asgi_lifespan import LifespanManager
from redis.asyncio import Redis

from app.core.exceptions import ProviderNetworkError
from app.main import create_app
from app.providers.base import SSEEvent
from app.services.event_publisher import EVENTS_KEY
from app.services.inference import InferenceService
from app.services.telemetry import MemoryTelemetrySink
from app.shadow_eval.repository import MemoryEvaluationRepository
from app.shadow_eval.schemas import Candidate, EvaluationStatus
from tests.conftest import ADMIN_TOKEN, FAKE_BASE_URL, FAST, FRONTIER, FakeClock, FakeStream, chunk, make_settings
from tests.test_fallback import Env, make_service, req
from tests.test_judge import VALID

pytestmark = pytest.mark.redis

NIM_URL = f"{FAKE_BASE_URL}/chat/completions"
ADMIN = {"X-Admin-Token": ADMIN_TOKEN}
SIMPLE = [{"role": "user", "content": "What is HTTP?"}]


def is_judge_call(body: dict[str, Any]) -> bool:
    msgs = body.get("messages") or []
    return bool(msgs) and "impartial evaluator" in str(msgs[0].get("content", ""))


class Upstream:
    """Async mock of NIM: user traffic answers immediately; judge calls can be held on a gate."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.judge_calls: list[dict[str, Any]] = []
        self.judge_gate = asyncio.Event()
        self.judge_gate.set()
        self.judge_reply: dict[str, Any] = VALID

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        if is_judge_call(body):
            self.judge_calls.append(body)
            await self.judge_gate.wait()
            content = json.dumps(self.judge_reply)
            return httpx.Response(
                200, json={"choices": [{"index": 0, "message": {"role": "assistant", "content": content}}]}
            )
        self.calls.append(body)
        model = body["model"]
        if body.get("stream"):
            usage = json.dumps({"id": "c", "choices": [], "usage": {"prompt_tokens": 5, "completion_tokens": 2}})
            text = "".join(f"data: {d}\n\n" for d in (chunk(model, "Hel"), chunk(model, "lo"), usage, "[DONE]"))
            return httpx.Response(200, text=text, headers={"content-type": "text/event-stream"})
        return httpx.Response(
            200,
            json={
                "id": "x",
                "object": "chat.completion",
                "created": 1,
                "model": model,
                "choices": [{"index": 0, "message": {"role": "assistant", "content": "HTTP is a protocol."}}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
            },
        )


@pytest.fixture
def upstream() -> AsyncIterator[Upstream]:
    up = Upstream()
    with respx.mock(assert_all_called=False, assert_all_mocked=True) as mock:
        mock.post(NIM_URL).mock(side_effect=up)
        yield up


@pytest.fixture
def repo() -> MemoryEvaluationRepository:
    return MemoryEvaluationRepository()


@pytest.fixture
async def client(
    redis: Redis, upstream: Upstream, repo: MemoryEvaluationRepository, clock: FakeClock
) -> AsyncIterator[httpx.AsyncClient]:
    settings = make_settings(
        shadow_eval_enabled=True,
        shadow_eval_worker_enabled=True,
        shadow_eval_sample_rate=1.0,
        shadow_eval_retry_base_delay_seconds=0.0,
        shadow_eval_retry_max_delay_seconds=0.0,
        routing_min_evaluations=2,
        routing_adjustment_cooldown_seconds=0,
    )
    app = create_app(settings, telemetry_sink=MemoryTelemetrySink(), clock=clock, eval_repository=repo)
    async with (
        LifespanManager(app) as manager,
        httpx.AsyncClient(transport=httpx.ASGITransport(app=manager.app), base_url="http://gw") as c,
    ):
        c.app_state = app.state  # type: ignore[attr-defined]
        yield c


async def wait_for(predicate: Any, limit_s: float = 5.0) -> None:
    """Poll a condition owned by background tasks we cannot hook into (bounded)."""
    async with asyncio.timeout(limit_s):
        while not predicate():  # noqa: ASYNC110 - polling state of independent background workers
            await asyncio.sleep(0.02)


# ----------------------------------------------------------------------------- shadow eval
async def test_response_is_returned_without_waiting_for_judge(
    client: httpx.AsyncClient, upstream: Upstream, repo: MemoryEvaluationRepository
) -> None:
    upstream.judge_gate.clear()  # the judge hangs until released
    r = await asyncio.wait_for(client.post("/v1/chat/completions", json={"model": "auto", "messages": SIMPLE}), 3)
    assert r.status_code == 200 and r.headers["x-gateway-tier"] == "fast"
    await wait_for(lambda: len(upstream.judge_calls) == 1)
    assert repo.evaluations == []  # judge still pending; user already has the answer

    upstream.judge_gate.set()
    await wait_for(lambda: len(repo.evaluations) == 1)
    rec = repo.evaluations[0][1]
    assert rec.request_id == r.headers["x-gateway-request-id"]
    assert rec.candidate_model == FAST and rec.judge_model == FRONTIER and rec.overall_score == 4
    judged = json.dumps(upstream.judge_calls[0]["messages"])
    assert "HTTP is a protocol." in judged and "What is HTTP?" in judged


async def test_shadow_eval_failures_never_reach_the_client(
    client: httpx.AsyncClient, upstream: Upstream, repo: MemoryEvaluationRepository
) -> None:
    """Enqueue failures (Redis down, unexpected bugs) are counted; requests succeed and the
    dispatcher keeps running for later candidates."""
    from redis.exceptions import ConnectionError as RedisConnectionError

    container = client.app_state.container  # type: ignore[attr-defined]
    queue = container.eval_queue
    real_enqueue = queue.enqueue
    failures: list[Exception] = [RedisConnectionError("redis down"), ValueError("unexpected bug")]

    async def flaky_enqueue(job: Any) -> Any:
        if failures:
            raise failures.pop(0)
        return await real_enqueue(job)

    queue.enqueue = flaky_enqueue
    try:
        for _ in range(3):
            r = await client.post("/v1/chat/completions", json={"model": "auto", "messages": SIMPLE})
            assert r.status_code == 200 and r.headers["x-gateway-tier"] == "fast"
            await container.dispatcher.drain()
    finally:
        queue.enqueue = real_enqueue
    assert container.dispatcher.errors == 2
    await wait_for(lambda: len(repo.evaluations) == 1)  # the third request was still evaluated


async def test_stream_is_evaluated_only_after_completion(
    client: httpx.AsyncClient, upstream: Upstream, repo: MemoryEvaluationRepository
) -> None:
    async with client.stream(
        "POST", "/v1/chat/completions", json={"model": "auto", "messages": SIMPLE, "stream": True}
    ) as r:
        body = b"".join([part async for part in r.aiter_bytes()]).decode()
    assert "[DONE]" in body
    await wait_for(lambda: len(repo.evaluations) == 1)
    # The judged answer is the complete streamed text, not a partial prefix.
    assert "Hello" in json.dumps(upstream.judge_calls[0]["messages"])


async def test_frontier_responses_are_not_sampled(client: httpx.AsyncClient, upstream: Upstream) -> None:
    complex_msg = [
        {
            "role": "user",
            "content": "Design a distributed inference gateway with adaptive routing, queue management, "
            "circuit breakers, and prove the algorithm's complexity step by step.",
        }
    ]
    r = await client.post("/v1/chat/completions", json={"model": "auto", "messages": complex_msg})
    assert r.headers["x-gateway-tier"] == "frontier"
    await asyncio.sleep(0.3)
    assert upstream.judge_calls == []
    q = (await client.get("/admin/evaluations/queue", headers=ADMIN)).json()
    assert q["counters"].get("skipped_tier_ineligible", 0) >= 1


async def test_duplicate_offers_produce_one_job(client: httpx.AsyncClient, upstream: Upstream) -> None:
    dispatcher = client.app_state.container.dispatcher  # type: ignore[attr-defined]
    upstream.judge_gate.clear()
    rid = str(uuid.uuid4())
    for _ in range(3):
        await dispatcher.handle(
            Candidate(
                request_id=rid,
                messages=SIMPLE,
                response_text="answer",
                served_model=FAST,
                served_tier="fast",
                complexity_score=0.1,
                success=True,
                streaming=False,
                finished_at=0.0,
            )
        )
    q = (await client.get("/admin/evaluations/queue", headers=ADMIN)).json()
    assert q["counters"]["enqueue_queued"] == 1 and q["counters"]["enqueue_duplicate"] == 2
    upstream.judge_gate.set()


async def test_low_judge_scores_lower_threshold_end_to_end(
    client: httpx.AsyncClient, upstream: Upstream, repo: MemoryEvaluationRepository
) -> None:
    upstream.judge_reply = dict(VALID, score=2)
    before = (await client.get("/admin/routing", headers=ADMIN)).json()
    assert before["mode"] == "adaptive" and before["current_threshold"] == pytest.approx(0.55)
    for _ in range(2):
        await client.post("/v1/chat/completions", json={"model": "auto", "messages": SIMPLE})
    await wait_for(lambda: len(repo.evaluations) == 2)
    await wait_for(lambda: len(repo.changes) == 1)
    after = (await client.get("/admin/routing", headers=ADMIN)).json()
    assert after["current_threshold"] == pytest.approx(0.45)
    assert after["previous_threshold"] == pytest.approx(0.55)
    assert "below target" in after["last_adjustment_reason"]
    assert after["explanation"]["effect"].startswith("More requests are routed to the Frontier")


# ----------------------------------------------------------------------------- service-level stream checks
class RecordingDispatcher:
    def __init__(self) -> None:
        self.offers: list[Candidate] = []

    def wants_capture(self, request_id: str, served_tier: str | None) -> bool:
        return True

    def offer(self, candidate: Candidate) -> None:
        self.offers.append(candidate)


async def _service(env: Env, redis: Redis) -> tuple[InferenceService, RecordingDispatcher]:
    service = make_service(env, redis, MemoryTelemetrySink())
    rec = RecordingDispatcher()
    service._shadow = rec  # type: ignore[assignment]
    return service, rec


async def test_partial_stream_is_never_offered_as_complete(redis: Redis, clock: FakeClock) -> None:
    env = Env(redis, clock)
    events = [SSEEvent(chunk(FAST, "partial")), SSEEvent(chunk(FAST, "more")), SSEEvent("[DONE]")]
    env.script(FAST, FakeStream(events, fail_after=1, error=ProviderNetworkError("reset", model=FAST)))
    service, rec = await _service(env, redis)
    result = await service.stream(str(uuid.uuid4()), req())
    _ = [p async for p in result.body]
    [offer] = rec.offers
    assert offer.success is False and offer.stream_complete is False


async def test_disconnected_stream_is_not_complete(redis: Redis, clock: FakeClock) -> None:
    env = Env(redis, clock)
    env.script(FAST, FakeStream([SSEEvent(chunk(FAST, str(i))) for i in range(5)] + [SSEEvent("[DONE]")]))
    service, rec = await _service(env, redis)
    result = await service.stream(str(uuid.uuid4()), req())
    await result.body.__anext__()
    await result.body.aclose()  # type: ignore[attr-defined]
    [offer] = rec.offers
    assert offer.stream_complete is False


async def test_completed_stream_offers_full_text(redis: Redis, clock: FakeClock) -> None:
    env = Env(redis, clock)
    env.script(FAST, FakeStream([SSEEvent(chunk(FAST, "one ")), SSEEvent(chunk(FAST, "two")), SSEEvent("[DONE]")]))
    service, rec = await _service(env, redis)
    result = await service.stream(str(uuid.uuid4()), req())
    _ = [p async for p in result.body]
    [offer] = rec.offers
    assert offer.success and offer.stream_complete and offer.response_text == "one two"


# ----------------------------------------------------------------------------- routing controls
async def test_manual_mode_and_resume_adaptive(client: httpx.AsyncClient, repo: MemoryEvaluationRepository) -> None:
    r = await client.patch("/admin/routing/threshold", json={"threshold": 0.7, "reason": "demo"}, headers=ADMIN)
    assert r.status_code == 200 and r.json()["mode"] == "manual" and r.json()["previous_threshold"] == 0.55
    state = (await client.get("/admin/routing", headers=ADMIN)).json()
    assert state["mode"] == "manual" and state["current_threshold"] == 0.7
    assert repo.changes[-1].source == "manual" and repo.changes[-1].new_threshold == 0.7

    bad = await client.patch("/admin/routing/threshold", json={"threshold": 1.2}, headers=ADMIN)
    assert bad.status_code == 400
    extra = await client.patch("/admin/routing/threshold", json={"threshold": 0.5, "x": 1}, headers=ADMIN)
    assert extra.status_code == 400

    r = await client.post("/admin/routing/adaptive-mode", json={"enabled": True}, headers=ADMIN)
    assert r.status_code == 200 and r.json()["mode"] == "adaptive" and r.json()["current_threshold"] == 0.7


async def test_day1_put_routing_is_a_manual_override(client: httpx.AsyncClient) -> None:
    r = await client.put("/admin/routing", json={"threshold": 0.3}, headers=ADMIN)
    assert r.status_code == 200 and r.json()["mode"] == "manual"


# ----------------------------------------------------------------------------- shadow-eval config
async def test_shadow_eval_config_roundtrip_and_validation(client: httpx.AsyncClient) -> None:
    cfg = (await client.get("/admin/shadow-eval/config", headers=ADMIN)).json()
    assert cfg["enabled"] is True and cfg["eligible_tiers"] == ["fast"] and cfg["worker_running"] is True
    r = await client.patch("/admin/shadow-eval/config", json={"sample_rate": 0.25, "paused": True}, headers=ADMIN)
    assert r.status_code == 200 and r.json()["sample_rate"] == 0.25 and r.json()["paused"] is True
    assert r.json()["source"] == "redis"
    for bad in ({"sample_rate": 1.5}, {"sample_rate": -0.1}, {"worker_concurrency": 99}):
        assert (await client.patch("/admin/shadow-eval/config", json=bad, headers=ADMIN)).status_code == 400


async def test_disabling_shadow_eval_stops_sampling(client: httpx.AsyncClient, upstream: Upstream) -> None:
    await client.patch("/admin/shadow-eval/config", json={"enabled": False}, headers=ADMIN)
    await client.post("/v1/chat/completions", json={"model": "auto", "messages": SIMPLE})
    await asyncio.sleep(0.3)
    assert upstream.judge_calls == []


# ----------------------------------------------------------------------------- events + security
async def test_inference_events_are_published_without_user_content(client: httpx.AsyncClient, redis: Redis) -> None:
    secret = "my private medical question"
    await client.post("/v1/chat/completions", json={"model": "auto", "messages": [{"role": "user", "content": secret}]})
    container = client.app_state.container  # type: ignore[attr-defined]
    await container.events.flush()
    entries = await redis.xrange(EVENTS_KEY)
    kinds = [json.loads(f["e"])["event"] for _, f in entries]
    for expected in ("inference_started", "routing_decision", "inference_completed"):
        assert expected in kinds
    assert secret not in json.dumps(entries)
    completed = next(json.loads(f["e"]) for _, f in entries if json.loads(f["e"])["event"] == "inference_completed")
    assert completed["usage_available"] is True and completed["cost"] > 0 and completed["tier"] == "fast"


async def test_chaos_and_breaker_transitions_emit_events(client: httpx.AsyncClient, redis: Redis) -> None:
    await client.post(
        "/admin/chaos", json={"model": FAST, "failure_type": "503", "duration_seconds": 30}, headers=ADMIN
    )
    for _ in range(6):
        await client.post("/v1/chat/completions", json={"model": "auto", "messages": SIMPLE})
    container = client.app_state.container  # type: ignore[attr-defined]
    await container.events.flush()
    kinds = [json.loads(f["e"])["event"] for _, f in await redis.xrange(EVENTS_KEY)]
    assert "chaos_injected" in kinds and "fallback_triggered" in kinds
    assert "circuit_breaker_opened" in kinds and "provider_health_changed" in kinds


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", "/admin/events/stream"),
        ("GET", "/admin/evaluations/queue"),
        ("GET", "/admin/shadow-eval/config"),
        ("PATCH", "/admin/routing/threshold"),
        ("GET", "/admin/providers/metrics"),
        ("GET", "/admin/analytics/overview"),
    ],
)
async def test_new_admin_endpoints_require_token(client: httpx.AsyncClient, method: str, path: str) -> None:
    r = await client.request(method, path, json={"threshold": 0.5}, headers={"X-Admin-Token": "wrong"})
    assert r.status_code == 401


async def test_analytics_without_postgres_is_explicit(client: httpx.AsyncClient) -> None:
    r = await client.get("/admin/analytics/overview", headers=ADMIN)
    assert r.status_code == 503 and r.json()["error"]["code"] == "analytics_unavailable"


async def test_sse_connection_limit(client: httpx.AsyncClient) -> None:
    slots = client.app_state.container.sse_slots  # type: ignore[attr-defined]
    slots.active = slots.limit
    r = await client.get("/admin/events/stream", headers=ADMIN)
    assert r.status_code == 429 and r.json()["error"]["code"] == "too_many_event_streams"
    slots.active = 0


async def test_provider_metrics_reflect_live_state(client: httpx.AsyncClient) -> None:
    await client.post(
        "/admin/chaos", json={"model": FAST, "failure_type": "429", "duration_seconds": 30}, headers=ADMIN
    )
    for _ in range(6):
        await client.post("/v1/chat/completions", json={"model": "auto", "messages": SIMPLE})
    data = (await client.get("/admin/providers/metrics", headers=ADMIN)).json()
    fast = next(p for p in data["providers"] if p["model"] == FAST)
    assert fast["status"] == "OPEN" and fast["window"]["http_429"] >= 3 and fast["chaos"] is not None
    assert data["history_available"] is False
    frontier = next(p for p in data["providers"] if p["model"] == FRONTIER)
    assert frontier["status"] == "HEALTHY"


async def test_admin_mutations_are_rate_limited(client: httpx.AsyncClient) -> None:
    container = client.app_state.container  # type: ignore[attr-defined]
    container.settings.gateway_admin_rate_limit_per_min = 3  # type: ignore[misc]
    codes = [
        (await client.patch("/admin/shadow-eval/config", json={"sample_rate": 0.5}, headers=ADMIN)).status_code
        for _ in range(5)
    ]
    assert codes[:3] == [200, 200, 200] and codes[3:] == [429, 429]


def test_evaluation_status_values() -> None:
    assert {s.value for s in EvaluationStatus} == {"completed", "failed"}
