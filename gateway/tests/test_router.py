"""Adaptive router: pure, deterministic routing over (complexity, threshold, health, registry)."""

from __future__ import annotations

from typing import Any

import pytest

from app.core.exceptions import ModelNotRegisteredError, NoHealthyProviderError
from app.core.router import ProviderHealth, route
from app.providers.base import Tier
from tests.conftest import BACKUP, BALANCED, FAST, FRONTIER, cfg, standard_configs

DOWN = ProviderHealth(accepting=False, state="OPEN")


def decide(score: float | None, *, model: str = "auto", health: dict[str, ProviderHealth] | None = None, **kw: Any):
    return route(
        request_id="00000000-0000-0000-0000-000000000001",
        requested_model=model,
        complexity_score=score,
        threshold=kw.pop("threshold", 0.55),
        configs=kw.pop("configs", standard_configs()),
        health=health or {},
        **kw,
    )


def test_low_complexity_selects_fast() -> None:
    d = decide(0.2)
    assert d.selected_model == FAST
    assert d.selected_tier == "fast"
    assert d.candidate_chain == [FAST, BALANCED, BACKUP]  # Frontier never used for simple intent
    assert not d.fallback_attempted


def test_high_complexity_selects_frontier() -> None:
    d = decide(0.8)
    assert d.selected_model == FRONTIER
    assert d.candidate_chain == [FRONTIER, BALANCED, BACKUP]
    assert d.intent_tier == "frontier"


def test_threshold_boundary_is_frontier() -> None:
    assert decide(0.55).selected_tier == "frontier"
    assert decide(0.5499).selected_tier == "fast"


def test_dynamic_threshold_changes_routing() -> None:
    assert decide(0.5, threshold=0.55).selected_tier == "fast"
    assert decide(0.5, threshold=0.40).selected_tier == "frontier"


def test_fast_unavailable_selects_balanced() -> None:
    d = decide(0.2, health={FAST: DOWN})
    assert d.selected_model == BALANCED
    assert d.fallback_attempted
    assert d.skipped == {FAST: "circuit_open"}
    assert "fast" not in d.eligible_models


def test_frontier_unavailable_selects_balanced() -> None:
    d = decide(0.9, health={FRONTIER: DOWN})
    assert d.selected_model == BALANCED
    assert d.fallback_attempted
    assert FRONTIER in d.fallback_reason


def test_balanced_unavailable_selects_backup() -> None:
    d = decide(0.2, health={FAST: DOWN, BALANCED: DOWN})
    assert d.selected_model == BACKUP


def test_balanced_does_not_replace_healthy_fast() -> None:
    d = decide(0.1)
    assert d.selected_model == FAST
    assert d.eligible_models[0] == FAST


def test_explicit_model_selection_is_respected() -> None:
    d = decide(0.0, model=FRONTIER)
    assert d.selected_model == FRONTIER
    assert d.candidate_chain == [FRONTIER]  # no silent rerouting by default
    assert d.routing_reason == "explicit_model"


def test_explicit_model_unhealthy_without_policy_errors() -> None:
    with pytest.raises(NoHealthyProviderError):
        decide(0.0, model=FAST, health={FAST: DOWN})


def test_explicit_model_with_fallback_policy() -> None:
    d = decide(0.0, model=FAST, health={FAST: DOWN}, allow_explicit_fallback=True)
    assert d.selected_model == BALANCED
    assert d.candidate_chain == [FAST, BALANCED, BACKUP]


def test_unknown_explicit_model() -> None:
    with pytest.raises(ModelNotRegisteredError):
        decide(0.1, model="nope/unknown")


def test_all_providers_unavailable_controlled_error() -> None:
    health = {c.model_id: DOWN for c in standard_configs()}
    with pytest.raises(NoHealthyProviderError) as ei:
        decide(0.2, health=health)
    assert ei.value.http_status == 503
    assert ei.value.to_openai()["error"]["code"] == "no_healthy_provider"


def test_disabled_provider_skipped() -> None:
    configs = [*standard_configs()[1:], cfg(FAST, Tier.FAST, priority=10, enabled=False)]
    d = decide(0.1, configs=configs)
    assert d.selected_model == BALANCED
    assert d.skipped[FAST] == "disabled"


def test_streaming_skips_non_streaming_models() -> None:
    configs = [*standard_configs()[1:], cfg(FAST, Tier.FAST, priority=10, supports_streaming=False)]
    assert decide(0.1, configs=configs, stream=True).selected_model == BALANCED
    assert decide(0.1, configs=configs, stream=False).selected_model == FAST


def test_priority_orders_within_tier() -> None:
    configs = [*standard_configs(), cfg("test/fast-2", Tier.FAST, priority=5)]
    d = decide(0.1, configs=configs)
    assert d.candidate_chain[:2] == ["test/fast-2", FAST]


def test_deterministic_for_identical_inputs() -> None:
    a, b = decide(0.3, health={FAST: DOWN}), decide(0.3, health={FAST: DOWN})
    assert (a.selected_model, a.candidate_chain, a.eligible_models) == (
        b.selected_model,
        b.candidate_chain,
        b.eligible_models,
    )


def test_decision_has_required_fields_and_is_fast() -> None:
    d = decide(0.3).to_dict()
    for key in (
        "request_id",
        "selected_model",
        "selected_tier",
        "complexity_score",
        "routing_reason",
        "fallback_attempted",
        "fallback_reason",
        "eligible_models",
        "decision_latency_ms",
    ):
        assert key in d
    assert d["decision_latency_ms"] < 10.0
