"""End-to-end API tests: the real app (lifespan, middleware, NimProvider adapter, chaos layer,
breakers in Redis) against a mocked NVIDIA NIM endpoint (respx)."""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncIterator, Callable
from typing import Any

import httpx
import pytest
import respx
from asgi_lifespan import LifespanManager
from redis.asyncio import Redis

from app.main import create_app
from app.services.telemetry import MemoryTelemetrySink
from tests.conftest import ADMIN_TOKEN, BACKUP, BALANCED, FAKE_BASE_URL, FAST, FRONTIER, FakeClock, chunk, make_settings

pytestmark = pytest.mark.redis

NIM_URL = f"{FAKE_BASE_URL}/chat/completions"
SIMPLE = [{"role": "user", "content": "What is HTTP?"}]
COMPLEX = [
    {
        "role": "user",
        "content": "Design a distributed inference gateway with adaptive routing, queue management, and circuit breakers.",
    }
]
ADMIN = {"X-Admin-Token": ADMIN_TOKEN}

Handler = Callable[[str, dict[str, Any]], httpx.Response]


def ok_json(model: str, usage: tuple[int, int] | None = (12, 34)) -> httpx.Response:
    body: dict[str, Any] = {
        "id": "chatcmpl-1",
        "object": "chat.completion",
        "created": 1,
        "model": model,
        "choices": [
            {"index": 0, "message": {"role": "assistant", "content": f"hi from {model}"}, "finish_reason": "stop"}
        ],
    }
    if usage:
        body["usage"] = {"prompt_tokens": usage[0], "completion_tokens": usage[1], "total_tokens": sum(usage)}
    return httpx.Response(200, json=body)


def ok_sse(model: str) -> httpx.Response:
    usage = json.dumps(
        {"id": "c", "choices": [], "usage": {"prompt_tokens": 5, "completion_tokens": 2, "total_tokens": 7}}
    )
    text = "".join(f"data: {d}\n\n" for d in (chunk(model, "Hel"), chunk(model, "lo"), usage, "[DONE]"))
    return httpx.Response(200, text=text, headers={"content-type": "text/event-stream"})


class Upstream:
    """Routes mocked NIM calls by the ``model`` in the request body and records every call."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.headers: list[httpx.Headers] = []
        self.overrides: dict[str, Handler] = {}

    def __call__(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        self.calls.append(body)
        self.headers.append(request.headers)
        model = body["model"]
        if model in self.overrides:
            return self.overrides[model](model, body)
        return ok_sse(model) if body.get("stream") else ok_json(model)

    def models(self) -> list[str]:
        return [c["model"] for c in self.calls]


@pytest.fixture
def upstream() -> AsyncIterator[Upstream]:
    up = Upstream()
    with respx.mock(assert_all_called=False, assert_all_mocked=True) as mock:
        mock.post(NIM_URL).mock(side_effect=up)
        yield up


@pytest.fixture
def sink() -> MemoryTelemetrySink:
    return MemoryTelemetrySink()


@pytest.fixture
def settings_overrides() -> dict[str, Any]:
    return {}


@pytest.fixture
async def client(
    redis: Redis, upstream: Upstream, sink: MemoryTelemetrySink, clock: FakeClock, settings_overrides: dict[str, Any]
) -> AsyncIterator[httpx.AsyncClient]:
    settings = make_settings(gateway_circuit_failure_threshold=3, **settings_overrides)
    app = create_app(settings, telemetry_sink=sink, clock=clock)
    async with (
        LifespanManager(app) as manager,
        httpx.AsyncClient(transport=httpx.ASGITransport(app=manager.app), base_url="http://gw") as c,
    ):
        yield c


def chat_body(messages: list[dict[str, str]] = SIMPLE, **kw: Any) -> dict[str, Any]:
    return {"model": "auto", "messages": messages, **kw}


# ----------------------------------------------------------------------------- happy paths
async def test_valid_request_non_streaming(client: httpx.AsyncClient, upstream: Upstream, sink: MemoryTelemetrySink):
    r = await client.post(
        "/v1/chat/completions",
        json=chat_body(temperature=0.7, max_completion_tokens=64, top_p=0.9, stop=["\n\n"], user="u-1"),
    )
    assert r.status_code == 200
    data = r.json()
    assert data["object"] == "chat.completion"
    assert data["choices"][0]["message"]["content"] == f"hi from {FAST}"
    assert data["usage"]["prompt_tokens"] == 12

    sent = upstream.calls[0]
    assert sent["model"] == FAST and sent["stream"] is False
    assert sent["max_tokens"] == 64 and "max_completion_tokens" not in sent  # translated for NIM
    assert sent["temperature"] == 0.7 and sent["top_p"] == 0.9 and sent["stop"] == ["\n\n"]
    assert "user" not in sent
    assert upstream.headers[0]["authorization"] == "Bearer nvapi-test-key-should-never-leak"

    rec = sink.records[-1]
    assert rec.success and rec.selected_tier == "fast" and rec.input_tokens == 12 and not rec.streaming
    assert str(rec.request_id) == r.headers["x-gateway-request-id"]


async def test_response_headers(client: httpx.AsyncClient):
    r = await client.post("/v1/chat/completions", json=chat_body())
    h = r.headers
    assert h["x-gateway-model"] == FAST
    assert h["x-gateway-tier"] == "fast"
    assert 0.0 <= float(h["x-gateway-complexity"]) < 0.55
    assert h["x-gateway-fallback"] == "false"
    uuid.UUID(h["x-gateway-request-id"])
    # (3.00*12 + 12.00*34) - (0.15*12 + 0.45*34) per 1M tokens
    expected = (3.0 * 12 + 12.0 * 34 - 0.15 * 12 - 0.45 * 34) / 1_000_000
    assert float(h["x-gateway-savings-usd"]) == pytest.approx(expected)


async def test_complex_prompt_routes_to_frontier(client: httpx.AsyncClient, upstream: Upstream):
    r = await client.post("/v1/chat/completions", json=chat_body(COMPLEX))
    assert r.headers["x-gateway-tier"] == "frontier"
    assert float(r.headers["x-gateway-savings-usd"]) == 0.0
    assert upstream.models() == [FRONTIER]


async def test_explicit_model(client: httpx.AsyncClient, upstream: Upstream):
    r = await client.post("/v1/chat/completions", json={"model": BALANCED, "messages": SIMPLE})
    assert r.status_code == 200 and r.headers["x-gateway-model"] == BALANCED
    assert upstream.models() == [BALANCED]


async def test_caller_request_id_is_propagated(client: httpx.AsyncClient):
    rid = str(uuid.uuid4())
    r = await client.post("/v1/chat/completions", json=chat_body(), headers={"X-Request-ID": rid})
    assert r.headers["x-gateway-request-id"] == rid


async def test_streaming_response(client: httpx.AsyncClient, upstream: Upstream, sink: MemoryTelemetrySink):
    async with client.stream("POST", "/v1/chat/completions", json=chat_body(stream=True)) as r:
        assert r.status_code == 200
        assert r.headers["content-type"].startswith("text/event-stream")
        assert r.headers["x-gateway-model"] == FAST
        assert "x-gateway-savings-usd" not in r.headers  # unknowable at stream start; never invented
        lines = [line async for line in r.aiter_lines() if line]
    data = [line[6:] for line in lines if line.startswith("data: ")]
    assert data[-1] == "[DONE]"
    contents = [json.loads(d)["choices"][0]["delta"]["content"] for d in data[:-1]]
    assert contents == ["Hel", "lo"]
    assert any(line.startswith(": gateway-usage") for line in lines)
    assert upstream.calls[0]["stream_options"] == {"include_usage": True}
    rec = sink.records[-1]
    assert rec.streaming and rec.success and (rec.input_tokens, rec.output_tokens) == (5, 2)


async def test_streaming_usage_chunk_forwarded_when_requested(client: httpx.AsyncClient):
    body = chat_body(stream=True, stream_options={"include_usage": True})
    async with client.stream("POST", "/v1/chat/completions", json=body) as r:
        text = "".join([part async for part in r.aiter_text()])
    assert '"prompt_tokens": 5' in text or '"prompt_tokens":5' in text


async def test_list_models(client: httpx.AsyncClient):
    r = await client.get("/v1/models")
    ids = [m["id"] for m in r.json()["data"]]
    assert ids == ["auto", FAST, BALANCED, FRONTIER, BACKUP]


# ----------------------------------------------------------------------------- validation & auth
@pytest.mark.parametrize(
    "body",
    [
        {"model": "auto"},
        {"model": "auto", "messages": []},
        {"model": "auto", "messages": [{"role": "wizard", "content": "x"}]},
        {"model": "auto", "messages": SIMPLE, "temperature": 5},
        {"model": "auto", "messages": SIMPLE, "stop": ["a", "b", "c", "d", "e"]},
    ],
)
async def test_invalid_request_validation(client: httpx.AsyncClient, upstream: Upstream, body: dict[str, Any]):
    r = await client.post("/v1/chat/completions", json=body)
    assert r.status_code == 400
    assert r.json()["error"]["type"] == "invalid_request_error"
    assert upstream.calls == []


async def test_unknown_model_404(client: httpx.AsyncClient):
    r = await client.post("/v1/chat/completions", json={"model": "nope/x", "messages": SIMPLE})
    assert r.status_code == 404 and r.json()["error"]["code"] == "model_not_found"


@pytest.mark.parametrize("settings_overrides", [{"gateway_api_keys": "client-key-1,client-key-2"}])
async def test_client_authentication(client: httpx.AsyncClient, upstream: Upstream):
    r = await client.post("/v1/chat/completions", json=chat_body())
    assert r.status_code == 401 and r.json()["error"]["code"] == "invalid_api_key"
    r = await client.post("/v1/chat/completions", json=chat_body(), headers={"Authorization": "Bearer wrong"})
    assert r.status_code == 401
    r = await client.post("/v1/chat/completions", json=chat_body(), headers={"Authorization": "Bearer client-key-2"})
    assert r.status_code == 200
    # The client's key is never forwarded upstream; the gateway's own NIM key is.
    assert upstream.headers[-1]["authorization"] == "Bearer nvapi-test-key-should-never-leak"


async def test_upstream_auth_failure_not_leaked(client: httpx.AsyncClient, upstream: Upstream):
    upstream.overrides[FAST] = lambda m, b: httpx.Response(401, json={"error": {"message": "bad key nvapi-abc123"}})
    r = await client.post("/v1/chat/completions", json=chat_body())
    assert r.status_code == 502
    err = r.json()["error"]
    assert err["code"] == "upstream_authentication_failed"
    assert "nvapi" not in r.text and "Traceback" not in r.text
    assert upstream.models() == [FAST]  # same credential for every model: no pointless failover


async def test_admin_requires_token(client: httpx.AsyncClient):
    assert (await client.get("/admin/providers")).status_code == 401
    assert (await client.get("/admin/providers", headers={"X-Admin-Token": "wrong"})).status_code == 401
    assert (await client.get("/admin/providers", headers=ADMIN)).status_code == 200


@pytest.mark.parametrize("settings_overrides", [{"gateway_admin_token": ""}])
async def test_admin_disabled_without_configured_token(client: httpx.AsyncClient):
    r = await client.get("/admin/chaos", headers={"X-Admin-Token": ""})
    assert r.status_code == 503 and r.json()["error"]["code"] == "admin_disabled"


# ----------------------------------------------------------------------------- provider errors & failover
async def test_provider_400_passthrough_no_retry(client: httpx.AsyncClient, upstream: Upstream):
    upstream.overrides[FAST] = lambda m, b: httpx.Response(400, json={"error": {"message": "max_tokens too large"}})
    r = await client.post("/v1/chat/completions", json=chat_body())
    assert r.status_code == 400
    assert "max_tokens too large" in r.json()["error"]["message"]
    assert upstream.models() == [FAST]


async def test_upstream_429_falls_back(client: httpx.AsyncClient, upstream: Upstream, sink: MemoryTelemetrySink):
    upstream.overrides[FAST] = lambda m, b: httpx.Response(429, json={"error": "slow down"})
    r = await client.post("/v1/chat/completions", json=chat_body())
    assert r.status_code == 200
    assert r.headers["x-gateway-model"] == BALANCED
    assert r.headers["x-gateway-fallback"] == "true"
    assert "upstream_rate_limited" in r.headers["x-gateway-fallback-reason"]
    assert upstream.models() == [FAST, BALANCED]
    rec = sink.records[-1]
    assert rec.fallback_triggered and rec.selected_model == BALANCED and rec.attempts == 2


async def test_upstream_malformed_response_falls_back(client: httpx.AsyncClient, upstream: Upstream):
    upstream.overrides[FAST] = lambda m, b: httpx.Response(200, text="<html>oops</html>")
    r = await client.post("/v1/chat/completions", json=chat_body())
    assert r.status_code == 200 and r.headers["x-gateway-model"] == BALANCED


async def test_upstream_timeout_falls_back(client: httpx.AsyncClient, upstream: Upstream):
    def timeout(m: str, b: dict[str, Any]) -> httpx.Response:
        raise httpx.ReadTimeout("timed out")

    upstream.overrides[FAST] = timeout
    r = await client.post("/v1/chat/completions", json=chat_body())
    assert r.status_code == 200 and r.headers["x-gateway-model"] == BALANCED
    assert upstream.models() == [FAST, FAST, BALANCED]  # one bounded retry, then failover


async def test_all_providers_fail_openai_error(client: httpx.AsyncClient, upstream: Upstream, sink):
    for m in (FAST, BALANCED, BACKUP):
        upstream.overrides[m] = lambda m, b: httpx.Response(503, text="unavailable")
    r = await client.post("/v1/chat/completions", json=chat_body())
    assert r.status_code == 503
    err = r.json()["error"]
    assert err["code"] == "all_providers_failed" and err["type"] == "service_unavailable"
    assert FRONTIER not in upstream.models()  # simple intent never escalates to Frontier
    assert not sink.records[-1].success


async def test_streaming_falls_back_before_first_chunk(client: httpx.AsyncClient, upstream: Upstream):
    upstream.overrides[FAST] = lambda m, b: httpx.Response(429, json={})
    async with client.stream("POST", "/v1/chat/completions", json=chat_body(stream=True)) as r:
        assert r.status_code == 200
        assert r.headers["x-gateway-model"] == BALANCED and r.headers["x-gateway-fallback"] == "true"
        text = "".join([p async for p in r.aiter_text()])
    assert text.rstrip().endswith("data: [DONE]")


async def test_circuit_opens_and_routing_skips_provider(client: httpx.AsyncClient, upstream: Upstream):
    upstream.overrides[FAST] = lambda m, b: httpx.Response(429, json={})
    for _ in range(3):
        await client.post("/v1/chat/completions", json=chat_body())
    breakers = (await client.get("/admin/circuit-breakers", headers=ADMIN)).json()["breakers"]
    fast = next(b for b in breakers if b["model"] == FAST)
    assert fast["state"] == "OPEN" and fast["rate_limit_count"] == 3
    upstream.calls.clear()
    r = await client.post("/v1/chat/completions", json=chat_body())
    assert r.headers["x-gateway-model"] == BALANCED
    assert upstream.models() == [BALANCED]  # router excluded the OPEN provider up front
    assert "circuit_open" in r.headers["x-gateway-fallback-reason"]


async def test_circuit_recovers_via_half_open_probe(client: httpx.AsyncClient, upstream: Upstream, clock: FakeClock):
    upstream.overrides[FAST] = lambda m, b: httpx.Response(503, json={})
    for _ in range(2):
        await client.post("/v1/chat/completions", json=chat_body())
    upstream.overrides.clear()
    clock.advance(31)
    r = await client.post("/v1/chat/completions", json=chat_body())
    assert r.headers["x-gateway-model"] == FAST
    providers = (await client.get("/health/providers")).json()["providers"]
    assert next(p for p in providers if p["model"] == FAST)["state"] == "CLOSED"


# ----------------------------------------------------------------------------- dynamic threshold
async def test_redis_threshold_controls_routing(client: httpx.AsyncClient):
    moderate = [{"role": "user", "content": "Compare TCP and UDP."}]
    preview = await client.post("/admin/routing/preview", json={"messages": moderate}, headers=ADMIN)
    score = preview.json()["complexity"]["score"]
    assert 0.05 < score < 0.95

    await client.put("/admin/routing", json={"threshold": min(score + 0.05, 1.0)}, headers=ADMIN)
    assert (await client.post("/v1/chat/completions", json=chat_body(moderate))).headers["x-gateway-tier"] == "fast"
    await client.put("/admin/routing", json={"threshold": max(score - 0.05, 0.0)}, headers=ADMIN)
    r = await client.post("/v1/chat/completions", json=chat_body(moderate))
    assert r.headers["x-gateway-tier"] == "frontier"

    routing = (await client.get("/admin/routing", headers=ADMIN)).json()
    assert routing["threshold"] == pytest.approx(max(score - 0.05, 0.0))
    assert (await client.put("/admin/routing", json={"threshold": 1.5}, headers=ADMIN)).status_code == 400


# ----------------------------------------------------------------------------- chaos
@pytest.mark.parametrize(("failure", "count_field"), [("429", "rate_limit_count"), ("503", "server_error_count")])
async def test_chaos_enters_failure_pipeline(
    client: httpx.AsyncClient, upstream: Upstream, failure: str, count_field: str
):
    r = await client.post(
        "/admin/chaos", json={"model": FAST, "failure_type": failure, "duration_seconds": 60}, headers=ADMIN
    )
    assert r.status_code == 200 and r.json()["failure_type"] == failure

    r = await client.post("/v1/chat/completions", json=chat_body())
    assert r.status_code == 200
    assert r.headers["x-gateway-model"] == BALANCED and r.headers["x-gateway-fallback"] == "true"
    assert FAST not in upstream.models()  # the injected failure happened before any upstream call

    providers = (await client.get("/health/providers")).json()["providers"]
    fast = next(p for p in providers if p["model"] == FAST)
    assert fast[count_field] >= 1
    assert fast["chaos"]["failure_type"] == failure


async def test_chaos_timeout_falls_back(client: httpx.AsyncClient):
    await client.post("/admin/chaos", json={"model": FAST, "failure_type": "timeout"}, headers=ADMIN)
    r = await client.post("/v1/chat/completions", json=chat_body())
    assert r.headers["x-gateway-model"] == BALANCED
    assert "upstream_timeout" in r.headers["x-gateway-fallback-reason"]


async def test_chaos_lifecycle(client: httpx.AsyncClient, redis: Redis):
    await client.post(
        "/admin/chaos", json={"model": FAST, "failure_type": "503", "duration_seconds": 45}, headers=ADMIN
    )
    active = (await client.get("/admin/chaos", headers=ADMIN)).json()["active"]
    assert [a["model"] for a in active] == [FAST]
    assert 0 < await redis.ttl(f"gateway:chaos:{FAST}") <= 45  # auto-expires
    r = await client.delete(f"/admin/chaos/{FAST}", headers=ADMIN)
    assert r.json()["cleared"] is True
    assert (await client.get("/admin/chaos", headers=ADMIN)).json()["active"] == []


async def test_chaos_validation(client: httpx.AsyncClient):
    bad_type = await client.post("/admin/chaos", json={"model": FAST, "failure_type": "418"}, headers=ADMIN)
    assert bad_type.status_code == 400
    unknown = await client.post("/admin/chaos", json={"model": "x/y", "failure_type": "429"}, headers=ADMIN)
    assert unknown.status_code == 404
    too_long = await client.post(
        "/admin/chaos", json={"model": FAST, "failure_type": "429", "duration_seconds": 99999}, headers=ADMIN
    )
    assert too_long.status_code == 400


@pytest.mark.parametrize("settings_overrides", [{"gateway_chaos_enabled": False}])
async def test_chaos_disabled_by_config(client: httpx.AsyncClient):
    r = await client.post("/admin/chaos", json={"model": FAST, "failure_type": "429"}, headers=ADMIN)
    assert r.status_code == 403 and r.json()["error"]["code"] == "chaos_disabled"


# ----------------------------------------------------------------------------- health & observability
async def test_health_endpoints(client: httpx.AsyncClient):
    assert (await client.get("/health")).json() == {"status": "ok"}
    ready = await client.get("/health/ready")
    assert ready.status_code == 200
    checks = ready.json()["checks"]
    assert checks["redis"]["status"] == "ok" and checks["providers_registered"] == 4
    providers = (await client.get("/health/providers")).json()
    assert providers["routing_threshold"] == 0.55
    assert {p["model"] for p in providers["providers"]} == {FAST, BALANCED, FRONTIER, BACKUP}
    first = providers["providers"][0]
    for key in ("tier", "state", "error_rate", "p95_latency_ms", "sample_count"):
        assert key in first


async def test_admin_providers_and_routing(client: httpx.AsyncClient):
    p = (await client.get("/admin/providers", headers=ADMIN)).json()["providers"]
    assert all("timeout_seconds" in x for x in p)
    reset = await client.post(f"/admin/circuit-breakers/{FAST}/reset", headers=ADMIN)
    assert reset.status_code == 200 and reset.json()["state"] == "CLOSED"
    routing = (await client.get("/admin/routing", headers=ADMIN)).json()
    assert routing["intent_chains"]["fast"] == ["fast", "balanced", "backup"]


async def test_logs_are_json_and_secret_free(client: httpx.AsyncClient, capsys: pytest.CaptureFixture[str]):
    from app.logging_config import configure_logging

    configure_logging("INFO")  # re-bind the JSON handler to capsys's stdout
    secret_prompt = "My password is hunter2, what is HTTP?"
    await client.post(
        "/v1/chat/completions",
        json=chat_body([{"role": "user", "content": secret_prompt}]),
        headers={"Authorization": "Bearer some-client-token"},
    )
    out = capsys.readouterr().out
    lines = [json.loads(line) for line in out.splitlines() if line.startswith("{")]
    events = {line["event"] for line in lines}
    assert {"request_received", "complexity_classified", "routing_decision", "provider_invocation"} <= events
    assert {"response_complete", "request_completed"} <= events
    assert all("request_id" in line for line in lines if line["event"] == "routing_decision")
    assert "nvapi-test-key" not in out and "hunter2" not in out and "some-client-token" not in out
