"""Configuration-driven provider registry."""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any

import yaml

from app.config import Settings
from app.providers.base import InferenceProvider, ProviderConfig, Tier

logger = logging.getLogger("gateway.registry")

ProviderFactory = Callable[[ProviderConfig], InferenceProvider]


def load_provider_configs(path: Path, settings: Settings) -> list[ProviderConfig]:
    with path.open(encoding="utf-8-sig") as fh:
        raw = yaml.safe_load(fh) or {}
    entries = raw.get("providers")
    if not isinstance(entries, list) or not entries:
        raise ValueError(f"{path} must define a non-empty 'providers' list")

    overrides = settings.model_overrides
    configs: list[ProviderConfig] = []
    for entry in entries:
        configs.append(_parse_entry(entry, settings, overrides))
    ids = [c.model_id for c in configs]
    if len(ids) != len(set(ids)):
        raise ValueError("Duplicate model_id in provider registry")
    return configs


def _price(value: Any, env_value: float, field: str, model: str) -> float:
    if value == "env":
        return env_value
    try:
        price = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"Invalid {field} for {model}: {value!r}") from exc
    if price < 0:
        raise ValueError(f"Negative {field} for {model}")
    return price


def _parse_entry(entry: dict[str, Any], settings: Settings, overrides: dict[str, str]) -> ProviderConfig:
    tier = Tier(entry["tier"])
    model_id = overrides.get(tier.value, entry["model_id"])
    return ProviderConfig(
        model_id=model_id,
        tier=tier,
        input_price=_price(entry["input_price"], settings.gateway_backup_input_price, "input_price", model_id),
        output_price=_price(entry["output_price"], settings.gateway_backup_output_price, "output_price", model_id),
        max_retries=int(entry.get("max_retries", 1)),
        timeout_seconds=float(entry.get("timeout_seconds", 60)),
        enabled=bool(entry.get("enabled", True)),
        priority=int(entry.get("priority", 100)),
        supports_streaming=bool(entry.get("supports_streaming", True)),
        supports_stream_usage=bool(entry.get("supports_stream_usage", True)),
        drop_params=tuple(entry.get("drop_params") or ()),
        extra_body=dict(entry.get("extra_body") or {}),
    )


class ProviderRegistry:
    def __init__(self, providers: Iterable[InferenceProvider]) -> None:
        self._providers: dict[str, InferenceProvider] = {}
        for provider in providers:
            self._providers[provider.config.model_id] = provider
        if not any(p.config.tier is Tier.FRONTIER for p in self._providers.values()):
            raise ValueError("Registry requires a frontier-tier provider (savings baseline)")

    @classmethod
    def from_configs(cls, configs: Iterable[ProviderConfig], factory: ProviderFactory) -> ProviderRegistry:
        registry = cls(factory(c) for c in configs)
        logger.info(
            "registry_loaded",
            extra={
                "models": [
                    {"model": c.model_id, "tier": c.tier.value, "enabled": c.enabled} for c in registry.configs()
                ]
            },
        )
        return registry

    def get(self, model_id: str) -> InferenceProvider | None:
        return self._providers.get(model_id)

    def configs(self) -> list[ProviderConfig]:
        return sorted((p.config for p in self._providers.values()), key=lambda c: (c.priority, c.model_id))

    def by_tier(self, tier: Tier) -> list[ProviderConfig]:
        return [c for c in self.configs() if c.tier is tier]

    @property
    def frontier(self) -> ProviderConfig:
        # Deterministic: highest-priority (lowest number) frontier model is the savings baseline.
        return self.by_tier(Tier.FRONTIER)[0]

    def __contains__(self, model_id: object) -> bool:
        return model_id in self._providers

    def __len__(self) -> int:
        return len(self._providers)
