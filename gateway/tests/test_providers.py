"""NIM adapter (mocked HTTP), error normalisation, retry policy, registry and pricing."""

from __future__ import annotations

import httpx
import pytest
import respx

from app.core import exceptions as exc
from app.core.pricing import Price, compute_costs
from app.providers.base import Tier
from app.providers.nvidia import NimProvider, build_upstream_payload
from app.providers.registry import load_provider_configs
from app.resilience.retry import RetryPolicy, call_with_retry
from tests.conftest import FAKE_BASE_URL, FAST, TEST_PROVIDERS_FILE, cfg, make_settings

URL = f"{FAKE_BASE_URL}/chat/completions"


@pytest.fixture
async def provider() -> NimProvider:
    async with httpx.AsyncClient() as client:
        yield NimProvider(cfg(FAST, Tier.FAST, timeout_seconds=2), client, FAKE_BASE_URL, "nvapi-secret")


@pytest.mark.parametrize(
    ("status", "error_cls", "retryable", "fallbackable"),
    [
        (400, exc.InvalidRequestError, False, False),
        (401, exc.ProviderAuthError, False, False),
        (403, exc.ProviderAuthError, False, False),
        (404, exc.ModelNotFoundError, False, True),
        (410, exc.ModelNotFoundError, False, True),
        (429, exc.RateLimitedError, False, True),
        (500, exc.ProviderUnavailableError, True, True),
        (502, exc.ProviderUnavailableError, True, True),
        (503, exc.ProviderUnavailableError, True, True),
        (504, exc.ProviderUnavailableError, True, True),
    ],
)
@respx.mock
async def test_http_error_normalisation(provider, status, error_cls, retryable, fallbackable) -> None:
    respx.post(URL).mock(return_value=httpx.Response(status, json={"error": {"message": "detail nvapi-leaky"}}))
    with pytest.raises(error_cls) as ei:
        await provider.chat({"messages": []})
    e = ei.value
    assert (e.retryable, e.fallbackable, e.upstream_status) == (retryable, fallbackable, status)
    assert "nvapi-leaky" not in e.message


@respx.mock
async def test_timeout_and_network_errors(provider) -> None:
    respx.post(URL).mock(side_effect=httpx.ConnectTimeout("t"))
    with pytest.raises(exc.ProviderTimeoutError):
        await provider.chat({"messages": []})
    respx.post(URL).mock(side_effect=httpx.ConnectError("refused"))
    with pytest.raises(exc.ProviderNetworkError):
        await provider.chat({"messages": []})


@pytest.mark.parametrize("body", ["not json", '{"choices": []}', '{"foo": 1}', "[1,2]"])
@respx.mock
async def test_malformed_responses(provider, body) -> None:
    respx.post(URL).mock(return_value=httpx.Response(200, text=body))
    with pytest.raises(exc.MalformedResponseError):
        await provider.chat({"messages": []})


@respx.mock
async def test_stream_parsing_and_sse_semantics(provider) -> None:
    text = ': keep-alive\n\ndata: {"a": 1}\n\nevent: custom\ndata: line1\ndata: line2\n\ndata: [DONE]\n\n'
    respx.post(URL).mock(return_value=httpx.Response(200, text=text, headers={"content-type": "text/event-stream"}))
    stream = await provider.open_stream({"messages": []})
    events = [e async for e in stream.events()]
    await stream.aclose()
    assert [e.data for e in events] == ['{"a": 1}', "line1\nline2", "[DONE]"]
    assert events[1].event == "custom" and events[2].is_done
    assert events[1].encode() == b"event: custom\ndata: line1\nline2\n\n"


@respx.mock
async def test_stream_open_errors(provider) -> None:
    respx.post(URL).mock(return_value=httpx.Response(429, json={}))
    with pytest.raises(exc.RateLimitedError):
        await provider.open_stream({"messages": []})
    respx.post(URL).mock(return_value=httpx.Response(200, json={"choices": [{}]}))
    with pytest.raises(exc.MalformedResponseError):
        await provider.open_stream({"messages": []})


def test_upstream_payload_respects_provider_capabilities() -> None:
    c = cfg(FAST, Tier.FAST, drop_params=("frequency_penalty",), extra_body={"top_k": 5}, supports_stream_usage=False)
    body = build_upstream_payload(
        c, {"messages": [], "frequency_penalty": 0.5, "stream_options": {"x": 1}}, stream=True
    )
    assert body["model"] == FAST and body["stream"] is True
    assert "frequency_penalty" not in body and "stream_options" not in body and body["top_k"] == 5


async def test_retry_is_bounded_and_skips_permanent_errors() -> None:
    calls = 0

    async def flaky() -> str:
        nonlocal calls
        calls += 1
        raise exc.ProviderUnavailableError("down", model=FAST)

    async def no_sleep(_: float) -> None:
        return None

    with pytest.raises(exc.ProviderUnavailableError):
        await call_with_retry(flaky, RetryPolicy(max_retries=2), model=FAST, sleep=no_sleep)
    assert calls == 3

    calls = 0

    async def bad_request() -> str:
        nonlocal calls
        calls += 1
        raise exc.InvalidRequestError("bad", model=FAST)

    with pytest.raises(exc.InvalidRequestError):
        await call_with_retry(bad_request, RetryPolicy(max_retries=5), model=FAST, sleep=no_sleep)
    assert calls == 1


def test_backoff_has_jitter_and_cap() -> None:
    import random

    policy = RetryPolicy(base_delay=0.2, max_delay=1.0)
    rng = random.Random(0)
    delays = [policy.delay(attempt, rng) for attempt in range(1, 10) for _ in range(20)]
    assert all(0 <= d <= 1.0 for d in delays)
    assert len(set(delays)) > 50


def test_registry_loads_config_and_overrides() -> None:
    settings = make_settings(gateway_model_balanced="override/balanced", gateway_backup_input_price=0.7)
    configs = load_provider_configs(TEST_PROVIDERS_FILE, settings)
    by_tier = {c.tier: c for c in configs}
    assert by_tier[Tier.BALANCED].model_id == "override/balanced"
    assert by_tier[Tier.BACKUP].input_price == 0.7
    assert by_tier[Tier.FRONTIER].output_price == 12.0


def test_production_registry_is_valid() -> None:
    from app.config import DEFAULT_PROVIDERS_FILE

    configs = load_provider_configs(DEFAULT_PROVIDERS_FILE, make_settings(providers_file=DEFAULT_PROVIDERS_FILE))
    assert {c.tier for c in configs} == set(Tier)


def test_pricing() -> None:
    costs = compute_costs(Price(0.15, 0.45), Price(3.0, 12.0), 1_000_000, 1_000_000)
    assert costs.total_cost == pytest.approx(0.60)
    assert costs.frontier_baseline_cost == pytest.approx(15.0)
    assert costs.savings == pytest.approx(14.40)
    unknown = compute_costs(Price(0.15, 0.45), Price(3.0, 12.0), None, 5)
    assert unknown.total_cost is None and unknown.savings is None
