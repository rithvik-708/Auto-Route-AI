"""Application settings.

Environment files are resolved relative to this file, not the current working directory, so
uvicorn, pytest and the scripts in ``scripts/`` all see the same configuration regardless of
where they are launched from. Precedence (highest first): real environment variables,
``gateway/.env``, ``<repo-root>/.env``.
"""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

GATEWAY_DIR = Path(__file__).resolve().parent.parent
REPO_ROOT = GATEWAY_DIR.parent
ENV_FILES = (REPO_ROOT / ".env", GATEWAY_DIR / ".env")
DEFAULT_PROVIDERS_FILE = Path(__file__).resolve().parent / "providers" / "providers.yaml"


class ConfigurationError(RuntimeError):
    """Startup configuration is missing or unsafe."""


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=ENV_FILES,
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
        # Validation errors must never echo input values: they include API keys and tokens.
        hide_input_in_errors=True,
    )

    # --- Application --------------------------------------------------------------------
    # "production" turns on strict startup validation (see production_problems()).
    app_env: Literal["development", "production"] = "development"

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
    # SQLAlchemy pool per process. Keep (pool + overflow) x processes under the database's limit.
    db_pool_size: int = Field(default=5, ge=1, le=100)
    db_max_overflow: int = Field(default=5, ge=0, le=100)
    # Create tables with metadata.create_all at startup. Default: on in development, off in
    # production, where `alembic upgrade head` runs as the deploy step instead.
    database_auto_create: bool | None = None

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

    # --- Shadow-Eval (Day 2) ---------------------------------------------------------------
    shadow_eval_enabled: bool = True
    shadow_eval_sample_rate: float = Field(default=0.10, ge=0.0, le=1.0)
    # Below this many completed evaluations the dashboard flags the quality estimate as thin.
    shadow_eval_min_requests: int = Field(default=20, ge=1)
    shadow_eval_max_concurrency: int = Field(default=2, ge=1, le=16)
    shadow_eval_queue_max_size: int = Field(default=1000, ge=1, le=100_000)
    shadow_eval_tiers: str = "fast"  # comma-separated served tiers eligible for sampling
    shadow_eval_max_attempts: int = Field(default=4, ge=1, le=10)
    shadow_eval_retry_base_delay_seconds: float = Field(default=2.0, ge=0.0)
    shadow_eval_retry_max_delay_seconds: float = Field(default=60.0, ge=0.0)
    shadow_eval_visibility_timeout_seconds: int = Field(default=180, ge=5)
    shadow_eval_judge_model: str = ""  # empty = the registry's frontier model
    shadow_eval_judge_timeout_seconds: float = Field(default=120.0, gt=0)
    shadow_eval_judge_max_tokens: int = Field(default=1024, ge=64, le=8192)
    shadow_eval_malformed_retries: int = Field(default=1, ge=0, le=3)
    shadow_eval_max_prompt_chars: int = Field(default=8000, ge=100, le=100_000)
    shadow_eval_max_response_chars: int = Field(default=8000, ge=100, le=100_000)
    # Raw prompt/answer text is persisted only when explicitly enabled.
    shadow_eval_store_payloads: bool = False
    shadow_eval_retention_days: int = Field(default=30, ge=0)  # 0 = keep forever
    shadow_eval_dispatch_queue_size: int = Field(default=1000, ge=10)
    # Run evaluation consumers in this process (disable for API-only replicas).
    shadow_eval_worker_enabled: bool = True

    # --- Adaptive routing controller (Day 2) ----------------------------------------------
    # ROUTING_THRESHOLD_INITIAL wins over the Day 1 GATEWAY_DEFAULT_THRESHOLD when set.
    routing_threshold_initial: float | None = Field(default=None, ge=0.0, le=1.0)
    routing_threshold_min: float = Field(default=0.25, ge=0.0, le=1.0)
    routing_threshold_max: float = Field(default=0.85, ge=0.0, le=1.0)
    routing_quality_target: float = Field(default=4.0, ge=1.0, le=5.0)
    routing_quality_window: int = Field(default=50, ge=1, le=10_000)
    routing_min_evaluations: int = Field(default=20, ge=1)
    routing_adjustment_step: float = Field(default=0.05, gt=0.0, le=0.5)
    routing_adjustment_cooldown_seconds: int = Field(default=120, ge=0)
    # Hysteresis: raise only when quality clears the target by this margin.
    routing_increase_margin: float = Field(default=0.3, ge=0.0, le=4.0)
    # A quality gap at least this large lowers the threshold by two steps instead of one.
    routing_large_gap: float = Field(default=0.3, gt=0.0, le=4.0)

    # --- Live events (Day 2) ---------------------------------------------------------------
    events_enabled: bool = True
    events_stream_maxlen: int = Field(default=5000, ge=100)
    events_queue_size: int = Field(default=5000, ge=10)
    events_max_connections: int = Field(default=20, ge=1, le=1000)
    events_heartbeat_seconds: float = Field(default=15.0, gt=0)

    # --- Dashboard access (Day 2) ----------------------------------------------------------
    gateway_cors_origins: str = ""  # comma-separated; empty = no cross-origin access
    gateway_admin_rate_limit_per_min: int = Field(default=60, ge=1)

    # --- Request limits ---------------------------------------------------------------
    request_timeout_seconds: float = Field(default=60.0, gt=0, le=600)  # upstream read timeout
    max_request_body_bytes: int = Field(default=1_048_576, ge=1024, le=50 * 1_048_576)
    # Per-client fixed-window limit on /v1 (keyed by API key, else client IP). 0 = off.
    gateway_rate_limit_per_min: int = Field(default=0, ge=0)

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
    def is_production(self) -> bool:
        return self.app_env == "production"

    @property
    def schema_auto_create(self) -> bool:
        if self.database_auto_create is not None:
            return self.database_auto_create
        return not self.is_production

    def production_problems(self) -> list[str]:
        """Configuration that is unsafe for a public deployment (names only, never values)."""
        problems: list[str] = []
        if not self.nvidia_nim_api_key.get_secret_value():
            problems.append("NVIDIA_NIM_API_KEY is empty")
        token = self.gateway_admin_token.get_secret_value()
        if len(token) < 24:
            problems.append("GATEWAY_ADMIN_TOKEN must be set to a random value of at least 24 characters")
        if not self.api_keys:
            problems.append("GATEWAY_API_KEYS is empty: /v1 would be open to anyone and spend your NIM quota")
        for name, url in (("REDIS_URL", self.redis_url), ("DATABASE_URL", self.database_url)):
            host = (urlsplit(url).hostname or "").lower()
            if host in {"", "localhost", "127.0.0.1", "::1"}:
                problems.append(f"{name} points at localhost")
        if "*" in self.cors_origins:
            problems.append("GATEWAY_CORS_ORIGINS must list explicit origins, not '*'")
        return problems

    @property
    def initial_threshold(self) -> float:
        if self.routing_threshold_initial is not None:
            return self.routing_threshold_initial
        return self.gateway_default_threshold

    @property
    def shadow_eval_tier_set(self) -> frozenset[str]:
        return frozenset(t.strip().lower() for t in self.shadow_eval_tiers.split(",") if t.strip())

    @property
    def cors_origins(self) -> list[str]:
        return [o.strip() for o in self.gateway_cors_origins.split(",") if o.strip()]

    @model_validator(mode="after")
    def _check_bounds(self) -> Settings:
        if self.routing_threshold_min > self.routing_threshold_max:
            raise ValueError("ROUTING_THRESHOLD_MIN must not exceed ROUTING_THRESHOLD_MAX")
        if self.shadow_eval_retry_base_delay_seconds > self.shadow_eval_retry_max_delay_seconds:
            raise ValueError("SHADOW_EVAL_RETRY_BASE_DELAY_SECONDS must not exceed the max delay")
        return self

    def check_startup(self) -> None:
        """Refuse to start an unsafe production deployment.

        Deliberately not a pydantic validator: pydantic's error text echoes the input values,
        which would print secrets into the deploy log. This names settings, never values.
        """
        if self.is_production and (problems := self.production_problems()):
            raise ConfigurationError("Unsafe production configuration (APP_ENV=production): " + "; ".join(problems))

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
