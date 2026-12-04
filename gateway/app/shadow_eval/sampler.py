"""Sampling decisions for Shadow-Eval.

Sampling is deterministic per request ID (a hash maps the ID onto [0, 1)), so the same request
always gets the same decision: tests are reproducible, and the streaming path can decide at
stream start whether to buffer text without disagreeing with the final decision.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from enum import StrEnum


class SkipReason(StrEnum):
    DISABLED = "disabled"
    TIER_INELIGIBLE = "tier_ineligible"
    FAILED = "failed"
    INCOMPLETE_STREAM = "incomplete_stream"
    EMPTY_RESPONSE = "empty_response"
    NOT_SELECTED = "not_selected"


@dataclass(frozen=True, slots=True)
class SamplingConfig:
    enabled: bool
    sample_rate: float
    tiers: frozenset[str]


@dataclass(frozen=True, slots=True)
class SampleDecision:
    sampled: bool
    reason: SkipReason | None = None


def sample_fraction(request_id: str) -> float:
    """Uniform value in [0, 1) derived from the request ID."""
    digest = hashlib.sha256(request_id.encode("utf-8")).digest()
    return int.from_bytes(digest[:8], "big") / 2**64


def would_sample(cfg: SamplingConfig, request_id: str, served_tier: str | None) -> bool:
    """Pre-check (before the response exists): is this request a sampling candidate at all?"""
    if not cfg.enabled or cfg.sample_rate <= 0.0:
        return False
    if (served_tier or "").lower() not in cfg.tiers:
        return False
    return sample_fraction(request_id) < cfg.sample_rate


def decide(
    cfg: SamplingConfig,
    *,
    request_id: str,
    served_tier: str | None,
    success: bool,
    response_text: str | None,
    stream_complete: bool = True,
) -> SampleDecision:
    """Final decision, made only after the response has been fully produced."""
    if not cfg.enabled:
        return SampleDecision(False, SkipReason.DISABLED)
    if not success:
        return SampleDecision(False, SkipReason.FAILED)
    if not stream_complete:
        return SampleDecision(False, SkipReason.INCOMPLETE_STREAM)
    if (served_tier or "").lower() not in cfg.tiers:
        return SampleDecision(False, SkipReason.TIER_INELIGIBLE)
    if sample_fraction(request_id) >= cfg.sample_rate:
        return SampleDecision(False, SkipReason.NOT_SELECTED)
    if not response_text or not response_text.strip():
        return SampleDecision(False, SkipReason.EMPTY_RESPONSE)
    return SampleDecision(True)
