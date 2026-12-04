"""Normalised error hierarchy.

Every upstream failure is converted into a ``ProviderError`` subclass so the retry policy, the
circuit breaker, the fallback manager and the API layer can reason about it uniformly.

Flags:
  * ``retryable``          – the same provider may be retried (bounded, with backoff).
  * ``fallbackable``       – another provider may be tried.
  * ``counts_toward_breaker`` – the failure indicates provider ill-health.
"""

from __future__ import annotations

from typing import ClassVar


class GatewayError(Exception):
    """Base class for errors that map to an OpenAI-compatible error response."""

    http_status: ClassVar[int] = 500
    error_type: ClassVar[str] = "gateway_error"
    code: ClassVar[str] = "internal_error"

    def __init__(self, message: str, *, model: str | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.model = model

    def to_openai(self) -> dict[str, object]:
        return {"error": {"message": self.message, "type": self.error_type, "code": self.code, "param": None}}


class ProviderError(GatewayError):
    retryable: ClassVar[bool] = False
    fallbackable: ClassVar[bool] = True
    counts_toward_breaker: ClassVar[bool] = True
    breaker_kind: ClassVar[str] = "other"
    http_status = 502
    error_type = "upstream_error"
    code = "provider_error"

    def __init__(self, message: str, *, model: str | None = None, upstream_status: int | None = None) -> None:
        super().__init__(message, model=model)
        self.upstream_status = upstream_status


class InvalidRequestError(ProviderError):
    """HTTP 400 from the provider: the request itself is bad. Never retried, never failed over."""

    retryable = False
    fallbackable = False
    counts_toward_breaker = False
    http_status = 400
    error_type = "invalid_request_error"
    code = "invalid_request"


class ProviderAuthError(ProviderError):
    """HTTP 401/403. All NIM models share one credential, so failover cannot help."""

    retryable = False
    fallbackable = False
    counts_toward_breaker = False
    http_status = 502
    error_type = "upstream_auth_error"
    code = "upstream_authentication_failed"


class ModelNotFoundError(ProviderError):
    """HTTP 404 for a model: this model is unavailable, others may work."""

    retryable = False
    fallbackable = True
    counts_toward_breaker = True
    breaker_kind = "other"
    http_status = 502
    code = "upstream_model_not_found"


class RateLimitedError(ProviderError):
    # Not retried on the same provider: a rate-limited free tier is better served by failover.
    retryable = False
    fallbackable = True
    breaker_kind = "429"
    http_status = 429
    error_type = "rate_limit_error"
    code = "upstream_rate_limited"


class ProviderUnavailableError(ProviderError):
    retryable = True
    fallbackable = True
    breaker_kind = "5xx"
    http_status = 503
    code = "upstream_unavailable"


class ProviderTimeoutError(ProviderError):
    retryable = True
    fallbackable = True
    breaker_kind = "timeout"
    http_status = 504
    code = "upstream_timeout"


class ProviderNetworkError(ProviderError):
    retryable = True
    fallbackable = True
    breaker_kind = "other"
    http_status = 502
    code = "upstream_network_error"


class MalformedResponseError(ProviderError):
    retryable = False
    fallbackable = True
    breaker_kind = "other"
    http_status = 502
    code = "upstream_malformed_response"


class NoHealthyProviderError(GatewayError):
    http_status = 503
    error_type = "service_unavailable"
    code = "no_healthy_provider"


class ModelNotRegisteredError(GatewayError):
    http_status = 404
    error_type = "invalid_request_error"
    code = "model_not_found"


class AuthenticationError(GatewayError):
    http_status = 401
    error_type = "invalid_request_error"
    code = "invalid_api_key"


def error_from_status(status: int, *, model: str, detail: str = "") -> ProviderError:
    """Map an upstream HTTP status to a normalised error. ``detail`` must already be sanitised."""
    suffix = f": {detail}" if detail else ""
    if status == 400 or status == 422:
        return InvalidRequestError(f"Upstream rejected the request{suffix}", model=model, upstream_status=status)
    if status in (401, 403):
        return ProviderAuthError("Upstream authentication or permission failure", model=model, upstream_status=status)
    if status in (404, 410):  # NIM returns 410 Gone for retired models
        return ModelNotFoundError(f"Model '{model}' not available upstream", model=model, upstream_status=status)
    if status == 429:
        return RateLimitedError(f"Upstream rate limit for '{model}'", model=model, upstream_status=status)
    if status in (408,):
        return ProviderTimeoutError(f"Upstream timeout for '{model}'", model=model, upstream_status=status)
    if status >= 500:
        return ProviderUnavailableError(
            f"Upstream failure for '{model}' (HTTP {status})", model=model, upstream_status=status
        )
    return ProviderError(f"Unexpected upstream status {status} for '{model}'", model=model, upstream_status=status)
