"""Application settings.

Environment files are resolved relative to this file, not the current working directory, so
uvicorn, pytest and the scripts in ``scripts/`` all see the same configuration regardless of
where they are launched from. Precedence (highest first): real environment variables,
``gateway/.env``, ``<repo-root>/.env``.
"""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

GATEWAY_DIR = Path(__file__).resolve().parent.parent
REPO_ROOT = GATEWAY_DIR.parent
ENV_FILES = (REPO_ROOT / ".env", GATEWAY_DIR / ".env")
DEFAULT_PROVIDERS_FILE = Path(__file__).resolve().parent / "providers" / "providers.yaml"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=ENV_FILES,
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    # --- NVIDIA NIM ---------------------------------------------------------------------
    nvidia_nim_api_key: SecretStr = SecretStr("")
    nvidia_nim_base_url: str = "https://integrate.api.nvidia.com/v1"
    providers_file: Path = DEFAULT_PROVIDERS_FILE

    # Optional per-tier model-ID overrides (empty = use providers.yaml).
    gateway_model_fast: str = ""
    gateway_model_balanced: str = ""
    gateway_model_frontier: str = ""
    gateway_model_backup: str = ""
    # Simulated pricing for the backup model (the spec leaves it configurable).
    gateway_backup_input_price: float = 0.60
    gateway_backup_output_price: float = 0.60

    # --- Infrastructure -----------------------------------------------------------------
    redis_url: str = "redis://localhost:6379/0"
    database_url: str = "postgresql+asyncpg://postgres:postgres@localhost:5433/gateway"

    # --- Routing ------------------------------------------------------------------------
    gateway_default_threshold: float = Field(default=0.55, ge=0.0, le=1.0)
    gateway_explicit_fallback: bool = False
    gateway_max_fallback_attempts: int = Field(default=3, ge=1, le=10)

    # --- Circuit breaker ----------------------------------------------------------------
    gateway_error_window_seconds: int = Field(default=60, ge=1)
    gateway_circuit_failure_threshold: int = Field(default=5, ge=1)
    gateway_circuit_recovery_seconds: int = Field(default=30, ge=1)
    gateway_circuit_half_open_max_probes: int = Field(default=1, ge=1)
    gateway_circuit_half_open_success_threshold: int = Field(default=1, ge=1)
    gateway_latency_sample_size: int = Field(default=200, ge=10)
    gateway_p95_min_samples: int = Field(default=20, ge=1)

    # --- Retry --------------------------------------------------------------------------
    gateway_retry_base_delay_seconds: float = 0.2
    gateway_retry_max_delay_seconds: float = 2.0

    # --- Chaos --------------------------------------------------------------------------
    gateway_chaos_enabled: bool = False
    gateway_chaos_timeout_delay: float = Field(default=2.0, ge=0.0)
    gateway_chaos_max_duration_seconds: int = 3600

    # --- Security -----------------------------------------------------------------------
    gateway_admin_token: SecretStr = SecretStr("")
    # Comma-separated client API keys. Empty = client auth disabled (local dev).
    gateway_api_keys: SecretStr = SecretStr("")

    # --- Telemetry ----------------------------------------------------------------------
    telemetry_enabled: bool = True
    telemetry_queue_size: int = Field(default=10_000, ge=10)
    telemetry_batch_size: int = Field(default=100, ge=1)
    telemetry_flush_interval_seconds: float = 0.5
    telemetry_store_prompt_snippet: bool = False

    # --- HTTP client --------------------------------------------------------------------
    http_max_connections: int = 100
    http_max_keepalive_connections: int = 20

    # --- Misc ---------------------------------------------------------------------------
    log_level: str = "INFO"
    gateway_require_dependencies: bool = True

    @field_validator("log_level")
    @classmethod
    def _upper(cls, v: str) -> str:
        return v.upper()

    @property
    def api_keys(self) -> frozenset[str]:
        raw = self.gateway_api_keys.get_secret_value()
        return frozenset(k.strip() for k in raw.split(",") if k.strip())

    @property
    def model_overrides(self) -> dict[str, str]:
        overrides = {
            "fast": self.gateway_model_fast,
            "balanced": self.gateway_model_balanced,
            "frontier": self.gateway_model_frontier,
            "backup": self.gateway_model_backup,
        }
        return {tier: model for tier, model in overrides.items() if model}


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
