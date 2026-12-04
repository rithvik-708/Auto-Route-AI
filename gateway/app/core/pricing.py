"""Simulated cost accounting.

Prices are SIMULATED benchmark values (USD per 1M tokens), not real NVIDIA billing rates.
Costs are computed only from real token usage reported by the provider; if usage is unknown,
every cost field is ``None`` — usage is never estimated or invented.
"""

from __future__ import annotations

from dataclasses import dataclass

TOKENS_PER_UNIT = 1_000_000


@dataclass(frozen=True, slots=True)
class Price:
    input_per_m: float
    output_per_m: float

    def cost(self, input_tokens: int, output_tokens: int) -> tuple[float, float]:
        return (
            input_tokens * self.input_per_m / TOKENS_PER_UNIT,
            output_tokens * self.output_per_m / TOKENS_PER_UNIT,
        )


@dataclass(frozen=True, slots=True)
class CostBreakdown:
    input_tokens: int | None
    output_tokens: int | None
    input_cost: float | None
    output_cost: float | None
    total_cost: float | None
    frontier_baseline_cost: float | None
    savings: float | None


def compute_costs(
    price: Price, frontier_price: Price, input_tokens: int | None, output_tokens: int | None
) -> CostBreakdown:
    if input_tokens is None or output_tokens is None:
        return CostBreakdown(input_tokens, output_tokens, None, None, None, None, None)
    in_cost, out_cost = price.cost(input_tokens, output_tokens)
    total = in_cost + out_cost
    baseline = sum(frontier_price.cost(input_tokens, output_tokens))
    return CostBreakdown(
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        input_cost=round(in_cost, 10),
        output_cost=round(out_cost, 10),
        total_cost=round(total, 10),
        frontier_baseline_cost=round(baseline, 10),
        savings=round(baseline - total, 10),
    )
