"""Shadow-Eval sampling decisions (pure, no services)."""

from __future__ import annotations

import uuid

import pytest

from app.shadow_eval.rubric import render_conversation, truncate_answer
from app.shadow_eval.sampler import SamplingConfig, SkipReason, decide, sample_fraction, would_sample

CFG = SamplingConfig(enabled=True, sample_rate=0.10, tiers=frozenset({"fast"}))


def _decide(cfg: SamplingConfig = CFG, **kw: object):
    base: dict[str, object] = {
        "request_id": str(uuid.uuid4()),
        "served_tier": "fast",
        "success": True,
        "response_text": "an answer",
    }
    base.update(kw)
    return decide(cfg, **base)  # type: ignore[arg-type]


def test_sample_rate_is_about_ten_percent_over_large_workload() -> None:
    ids = [str(uuid.UUID(int=i)) for i in range(20_000)]
    sampled = sum(_decide(request_id=i).sampled for i in ids)
    assert 0.09 * len(ids) < sampled < 0.11 * len(ids)


def test_sampling_is_deterministic_per_request_id() -> None:
    rid = str(uuid.uuid4())
    assert sample_fraction(rid) == sample_fraction(rid)
    assert 0.0 <= sample_fraction(rid) < 1.0
    first = _decide(request_id=rid).sampled
    assert all(_decide(request_id=rid).sampled == first for _ in range(5))


def test_rate_extremes() -> None:
    always = SamplingConfig(True, 1.0, frozenset({"fast"}))
    never = SamplingConfig(True, 0.0, frozenset({"fast"}))
    assert all(_decide(always).sampled for _ in range(200))
    assert not any(_decide(never).sampled for _ in range(200))


@pytest.mark.parametrize(
    ("kw", "reason"),
    [
        ({"served_tier": "frontier"}, SkipReason.TIER_INELIGIBLE),
        ({"served_tier": "balanced"}, SkipReason.TIER_INELIGIBLE),
        ({"served_tier": None}, SkipReason.TIER_INELIGIBLE),
        ({"success": False}, SkipReason.FAILED),
        ({"stream_complete": False}, SkipReason.INCOMPLETE_STREAM),
    ],
)
def test_ineligible_requests_are_skipped(kw: dict[str, object], reason: SkipReason) -> None:
    always = SamplingConfig(True, 1.0, frozenset({"fast"}))
    d = _decide(always, **kw)
    assert not d.sampled and d.reason is reason


@pytest.mark.parametrize("text", [None, "", "   \n"])
def test_empty_responses_are_skipped(text: str | None) -> None:
    d = _decide(SamplingConfig(True, 1.0, frozenset({"fast"})), response_text=text)
    assert not d.sampled and d.reason is SkipReason.EMPTY_RESPONSE


def test_disabled_and_not_selected() -> None:
    off = SamplingConfig(False, 1.0, frozenset({"fast"}))
    assert _decide(off).reason is SkipReason.DISABLED
    rid = next(str(uuid.UUID(int=i)) for i in range(1000) if sample_fraction(str(uuid.UUID(int=i))) >= 0.10)
    assert _decide(request_id=rid).reason is SkipReason.NOT_SELECTED


def test_precheck_agrees_with_final_decision() -> None:
    for i in range(2000):
        rid = str(uuid.UUID(int=i))
        assert would_sample(CFG, rid, "fast") == _decide(request_id=rid).sampled
    assert not would_sample(CFG, str(uuid.uuid4()), "frontier")


def test_payload_limits() -> None:
    msgs = [{"role": "system", "content": "s" * 50}, {"role": "user", "content": "u" * 500}]
    text, cut = render_conversation(msgs, 200)
    assert cut and len(text) <= 200 and text.endswith("u")
    text, cut = render_conversation(msgs[:1], 200)
    assert not cut and "[system]" in text
    answer, cut = truncate_answer("a" * 1000, 300)
    assert cut and len(answer) == 300
