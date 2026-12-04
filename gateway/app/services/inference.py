"""Inference orchestration: classify → route → execute with failover → account → record."""

from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from typing import Any

import anyio

from app.config import Settings
from app.core.complexity import ComplexityClassifier, ComplexityResult, message_text
from app.core.exceptions import GatewayError, ProviderError
from app.core.fallback import AllProvidersFailedError, ExecutionMeta, FallbackExecutor, OpenedStream
from app.core.pricing import CostBreakdown, compute_costs
from app.core.router import ProviderHealth, RoutingDecision, route
from app.providers.base import ProviderConfig, Usage
from app.providers.registry import ProviderRegistry
from app.resilience.circuit_breaker import CircuitBreakerRegistry, CircuitState
from app.resilience.redis_store import ThresholdStore
from app.schemas.openai import ChatCompletionRequest
from app.schemas.telemetry import TelemetryRecord
from app.services.event_publisher import EventPublisher, EventType
from app.services.telemetry import TelemetrySink, sanitize_snippet
from app.shadow_eval.dispatcher import ShadowEvalDispatcher
from app.shadow_eval.schemas import Candidate

logger = logging.getLogger("gateway.inference")


def _header_safe(value: str, limit: int = 200) -> str:
    return value.encode("ascii", "replace").decode("ascii").replace("\r", " ").replace("\n", " ")[:limit]


@dataclass(slots=True)
class ChatResult:
    body: dict[str, Any]
    headers: dict[str, str]


@dataclass(slots=True)
class StreamResult:
    headers: dict[str, str]
    body: AsyncIterator[bytes]


@dataclass(slots=True)
class Plan:
    complexity: ComplexityResult
    decision: RoutingDecision
    started: float


class InferenceService:
    def __init__(
        self,
        *,
        settings: Settings,
        registry: ProviderRegistry,
        breakers: CircuitBreakerRegistry,
        thresholds: ThresholdStore,
        classifier: ComplexityClassifier,
        executor: FallbackExecutor,
        telemetry: TelemetrySink,
        clock: Callable[[], float] = time.perf_counter,
        events: EventPublisher | None = None,
        shadow: ShadowEvalDispatcher | None = None,
    ) -> None:
        self._settings = settings
        self._registry = registry
        self._breakers = breakers
        self._thresholds = thresholds
        self._classifier = classifier
        self._executor = executor
        self._telemetry = telemetry
        self._clock = clock
        self._events = events
        self._shadow = shadow

    # ------------------------------------------------------------------ planning
    async def plan(self, request_id: str, req: ChatCompletionRequest, *, allow_explicit_fallback: bool) -> Plan:
        started = self._clock()
        self._publish(
            EventType.INFERENCE_STARTED, request_id=request_id, requested_model=req.model, streaming=req.stream
        )
        messages = req.message_dicts()
        complexity = self._classifier.classify(messages)
        logger.info(
            "complexity_classified",
            extra={
                "score": complexity.score,
                "classification": complexity.classification,
                "features": complexity.features,
                "processing_time_ms": complexity.processing_time_ms,
            },
        )
        threshold = await self._thresholds.get()
        configs = self._registry.configs()
        states = await self._breakers.effective_states([c.model_id for c in configs])
        health = {m: ProviderHealth(accepting=s is not CircuitState.OPEN, state=s.value) for m, s in states.items()}
        decision = route(
            request_id=request_id,
            requested_model=req.model,
            complexity_score=complexity.score,
            threshold=threshold,
            configs=configs,
            health=health,
            allow_explicit_fallback=allow_explicit_fallback or self._settings.gateway_explicit_fallback,
            stream=req.stream,
        )
        logger.info(
            "routing_decision",
            extra={
                "selected_model": decision.selected_model,
                "selected_tier": decision.selected_tier,
                "routing_reason": decision.routing_reason,
                "eligible_models": decision.eligible_models,
                "skipped": decision.skipped,
                "decision_latency_ms": decision.decision_latency_ms,
            },
        )
        self._publish(
            EventType.ROUTING_DECISION,
            request_id=request_id,
            complexity=complexity.score,
            threshold=decision.threshold,
            intent_tier=decision.intent_tier,
            model=decision.selected_model,
            tier=decision.selected_tier,
            reason=decision.routing_reason,
            streaming=req.stream,
        )
        return Plan(complexity, decision, started)

    # ------------------------------------------------------------------ helpers
    def _costs(self, cfg: ProviderConfig, usage: Usage | None) -> CostBreakdown:
        return compute_costs(
            cfg.price,
            self._registry.frontier.price,
            usage.prompt_tokens if usage else None,
            usage.completion_tokens if usage else None,
        )

    @staticmethod
    def _fallback_info(decision: RoutingDecision, meta: ExecutionMeta) -> tuple[bool, str | None]:
        reasons = [r for r in (decision.fallback_reason, meta.fallback_reason()) if r]
        triggered = decision.fallback_attempted or any(a.outcome != "success" for a in meta.attempts)
        return triggered, ("; ".join(reasons) or None)

    def _headers(
        self, plan: Plan, cfg: ProviderConfig, fallback: bool, fallback_reason: str | None, request_id: str
    ) -> dict[str, str]:
        headers = {
            "X-Gateway-Request-ID": request_id,
            "X-Gateway-Model": cfg.model_id,
            "X-Gateway-Tier": cfg.tier.value,
            "X-Gateway-Complexity": f"{plan.complexity.score:.4f}",
            "X-Gateway-Threshold": f"{plan.decision.threshold:.4f}" if plan.decision.threshold is not None else "",
            "X-Gateway-Fallback": "true" if fallback else "false",
            "X-Gateway-Classifier-Ms": f"{plan.complexity.processing_time_ms:.3f}",
            "X-Gateway-Routing-Ms": f"{plan.decision.decision_latency_ms:.3f}",
        }
        if fallback_reason:
            headers["X-Gateway-Fallback-Reason"] = _header_safe(fallback_reason)
        return {k: v for k, v in headers.items() if v}

    def _snippet(self, req: ChatCompletionRequest) -> str | None:
        if not self._settings.telemetry_store_prompt_snippet:
            return None
        users = [m for m in req.message_dicts() if m.get("role") == "user"]
        return sanitize_snippet(message_text(users[-1])) if users else None

    def _record(self, **fields: Any) -> None:
        try:
            self._telemetry.submit(TelemetryRecord(**fields))
        except (ValueError, TypeError) as exc:  # schema bug — surface loudly, never break the response
            logger.error("telemetry_record_invalid", extra={"error_type": type(exc).__name__})
        self._publish_completion(fields)

    def _publish(self, event: EventType, **fields: Any) -> None:
        if self._events is not None:
            self._events.publish(event, **fields)

    def _publish_completion(self, f: dict[str, Any]) -> None:
        if self._events is None:
            return
        request_id = str(f.get("request_id"))
        self._events.publish(
            EventType.INFERENCE_COMPLETED,
            request_id=request_id,
            model=f.get("selected_model"),
            tier=f.get("selected_tier"),
            complexity=f.get("complexity_score"),
            latency_ms=f.get("latency_ms"),
            ttft_ms=f.get("time_to_first_token_ms"),
            input_tokens=f.get("input_tokens"),
            output_tokens=f.get("output_tokens"),
            cost=f.get("simulated_total_cost"),
            baseline_cost=f.get("frontier_baseline_cost"),
            savings=f.get("simulated_savings"),
            usage_available=f.get("input_tokens") is not None and f.get("output_tokens") is not None,
            fallback=bool(f.get("fallback_triggered")),
            status=f.get("http_status"),
            success=bool(f.get("success")),
            streaming=bool(f.get("streaming")),
            error_type=f.get("error_type"),
            # Present only when TELEMETRY_STORE_PROMPT_SNIPPET is on (already sanitised).
            prompt_snippet=f.get("prompt_snippet"),
        )
        if f.get("fallback_triggered"):
            self._events.publish(
                EventType.FALLBACK_TRIGGERED,
                request_id=request_id,
                model=f.get("selected_model"),
                tier=f.get("selected_tier"),
                reason=f.get("fallback_reason"),
                attempts=f.get("attempts"),
            )

    def _offer_shadow(
        self,
        request_id: str,
        req: ChatCompletionRequest,
        plan: Plan | None,
        cfg: ProviderConfig | None,
        *,
        text: str | None,
        success: bool,
        stream_complete: bool = True,
    ) -> None:
        """Hand a finished request to Shadow-Eval. Never blocks: sampling happens in the background."""
        if self._shadow is None:
            return
        self._shadow.offer(
            Candidate(
                request_id=request_id,
                messages=req.message_dicts() if success else [],
                response_text=text,
                served_model=cfg.model_id if cfg else None,
                served_tier=cfg.tier.value if cfg else None,
                complexity_score=plan.complexity.score if plan else None,
                success=success,
                streaming=req.stream,
                stream_complete=stream_complete,
                finished_at=self._clock(),
            )
        )

    def _record_failure(
        self, request_id: str, req: ChatCompletionRequest, plan: Plan | None, exc: GatewayError, started: float
    ) -> None:
        attempts = len(exc.attempts) if isinstance(exc, AllProvidersFailedError) else 0
        self._record(
            request_id=uuid.UUID(request_id),
            requested_model=req.model,
            selected_model=plan.decision.selected_model if plan else None,
            selected_tier=plan.decision.selected_tier if plan else None,
            complexity_score=plan.complexity.score if plan else None,
            routing_reason=plan.decision.routing_reason if plan else None,
            fallback_triggered=attempts > 1,
            fallback_reason=exc.message[:500] if attempts > 1 else None,
            latency_ms=round((self._clock() - started) * 1000, 2),
            http_status=exc.http_status,
            success=False,
            streaming=req.stream,
            error_type=exc.code,
            attempts=attempts,
            prompt_snippet=self._snippet(req),
        )
        self._offer_shadow(request_id, req, plan, None, text=None, success=False)

    # ------------------------------------------------------------------ non-streaming
    async def chat(
        self, request_id: str, req: ChatCompletionRequest, *, allow_explicit_fallback: bool = False
    ) -> ChatResult:
        started = self._clock()
        plan: Plan | None = None
        try:
            plan = await self.plan(request_id, req, allow_explicit_fallback=allow_explicit_fallback)
            response, meta = await self._executor.execute_chat(plan.decision.eligible_models, req.upstream_payload())
        except GatewayError as exc:
            self._record_failure(request_id, req, plan, exc, started)
            raise

        total_ms = (self._clock() - started) * 1000
        upstream_ms = sum(a.latency_ms or 0.0 for a in meta.attempts)
        cfg = meta.config
        costs = self._costs(cfg, response.usage)
        fallback, fallback_reason = self._fallback_info(plan.decision, meta)
        headers = self._headers(plan, cfg, fallback, fallback_reason, request_id)
        if costs.savings is not None:
            headers["X-Gateway-Savings-USD"] = f"{costs.savings:.8f}"
            headers["X-Gateway-Cost-USD"] = f"{costs.total_cost:.8f}"
        overhead_ms = max(total_ms - upstream_ms, 0.0)
        headers["X-Gateway-Overhead-Ms"] = f"{overhead_ms:.2f}"

        self._record(
            request_id=uuid.UUID(request_id),
            requested_model=req.model,
            selected_model=cfg.model_id,
            selected_tier=cfg.tier.value,
            complexity_score=plan.complexity.score,
            routing_reason=plan.decision.routing_reason,
            fallback_triggered=fallback,
            fallback_reason=fallback_reason,
            input_tokens=costs.input_tokens,
            output_tokens=costs.output_tokens,
            latency_ms=round(total_ms, 2),
            time_to_first_token_ms=None,
            simulated_input_cost=costs.input_cost,
            simulated_output_cost=costs.output_cost,
            simulated_total_cost=costs.total_cost,
            frontier_baseline_cost=costs.frontier_baseline_cost,
            simulated_savings=costs.savings,
            http_status=200,
            success=True,
            streaming=False,
            gateway_overhead_ms=round(overhead_ms, 2),
            attempts=meta.upstream_calls,
            prompt_snippet=self._snippet(req),
        )
        logger.info(
            "response_complete",
            extra={
                "model": cfg.model_id,
                "tier": cfg.tier.value,
                "fallback": fallback,
                "total_latency_ms": round(total_ms, 2),
                "upstream_latency_ms": round(upstream_ms, 2),
                "gateway_overhead_ms": round(overhead_ms, 2),
                "input_tokens": costs.input_tokens,
                "output_tokens": costs.output_tokens,
                "savings_usd": costs.savings,
            },
        )
        # Hand off to Shadow-Eval only now that the response is final; offer() never blocks.
        self._offer_shadow(request_id, req, plan, cfg, text=_completion_text(response.body), success=True)
        return ChatResult(body=response.body, headers=headers)

    # ------------------------------------------------------------------ streaming
    async def stream(
        self, request_id: str, req: ChatCompletionRequest, *, allow_explicit_fallback: bool = False
    ) -> StreamResult:
        """Open the upstream stream (with failover until the first event), then relay it.

        Errors before the first upstream event raise here, so the API can return a normal
        JSON error. After that the response is committed to one provider.
        """
        started = self._clock()
        plan: Plan | None = None
        try:
            plan = await self.plan(request_id, req, allow_explicit_fallback=allow_explicit_fallback)
            opened = await self._executor.open_stream(plan.decision.eligible_models, req.upstream_payload())
        except GatewayError as exc:
            self._record_failure(request_id, req, plan, exc, started)
            raise
        fallback, fallback_reason = self._fallback_info(plan.decision, opened.meta)
        headers = self._headers(plan, opened.meta.config, fallback, fallback_reason, request_id)
        # Final usage/savings are unknown until the stream ends: they are sent as an SSE comment
        # before [DONE] and persisted in telemetry, never invented for headers.
        return StreamResult(
            headers=headers, body=self._relay(request_id, req, plan, opened, fallback, fallback_reason, started)
        )

    async def _relay(
        self,
        request_id: str,
        req: ChatCompletionRequest,
        plan: Plan,
        opened: OpenedStream,
        fallback: bool,
        fallback_reason: str | None,
        started: float,
    ) -> AsyncIterator[bytes]:
        cfg, meta = opened.meta.config, opened.meta
        model = cfg.model_id
        usage: Usage | None = None
        status, error_type, success = 200, None, False
        breaker_recorded = False
        ttft_ms = round((opened.first_event_at - started) * 1000, 2)
        wants_usage = req.client_wants_usage
        # Buffer the text only for requests that will be sampled (deterministic pre-check, no I/O).
        capture: list[str] | None = (
            [] if self._shadow is not None and self._shadow.wants_capture(request_id, cfg.tier.value) else None
        )
        captured_chars = 0
        capture_limit = self._settings.shadow_eval_max_response_chars + 1

        async def events() -> AsyncIterator[Any]:
            yield opened.first_event
            async for ev in opened.events:
                yield ev

        try:
            async for ev in events():
                if ev.is_done:
                    break
                try:
                    chunk = json.loads(ev.data)
                except json.JSONDecodeError:
                    chunk = None
                if capture is not None and captured_chars < capture_limit and isinstance(chunk, dict):
                    piece = _delta_text(chunk)
                    if piece:
                        capture.append(piece)
                        captured_chars += len(piece)
                if isinstance(chunk, dict) and chunk.get("usage"):
                    parsed = Usage.from_payload(chunk["usage"])
                    usage = parsed or usage
                    if not wants_usage and not chunk.get("choices"):
                        continue  # usage-only chunk the client did not ask for
                yield ev.encode()

            success = True
            total_ms = (self._clock() - started) * 1000
            await self._breakers.record_success(model, total_ms, is_probe=meta.permit.is_probe)
            breaker_recorded = True
            costs = self._costs(cfg, usage)
            summary = {
                "request_id": request_id,
                "model": model,
                "tier": cfg.tier.value,
                "input_tokens": costs.input_tokens,
                "output_tokens": costs.output_tokens,
                "cost_usd": costs.total_cost,
                "savings_usd": costs.savings,
                "fallback": fallback,
            }
            # SSE comment: ignored by OpenAI SDKs; emitted *before* [DONE] so it is actually delivered.
            yield f": gateway-usage {json.dumps(summary)}\n\n".encode()
            yield b"data: [DONE]\n\n"
        except ProviderError as exc:
            # Mid-stream upstream failure: do NOT switch providers (client has partial output).
            status, error_type = exc.http_status, exc.code
            logger.error("stream_failed_mid_response", extra={"model": model, "error_code": exc.code})
            with anyio.CancelScope(shield=True):
                if exc.counts_toward_breaker:
                    await self._breakers.record_failure(model, exc.breaker_kind, is_probe=meta.permit.is_probe)
                breaker_recorded = True
            err = {"error": {"message": "Upstream stream interrupted", "type": exc.error_type, "code": exc.code}}
            yield f"data: {json.dumps(err)}\n\n".encode()
            yield b"data: [DONE]\n\n"
        except (asyncio.CancelledError, GeneratorExit):
            status, error_type = 499, "client_disconnected"
            logger.info("stream_client_disconnected", extra={"model": model})
            raise
        finally:
            with anyio.CancelScope(shield=True):
                await opened.stream.aclose()
                if not breaker_recorded and meta.permit.is_probe:
                    await self._breakers.release_probe(model)
            costs = self._costs(cfg, usage)
            total_ms = round((self._clock() - started) * 1000, 2)
            self._record(
                request_id=uuid.UUID(request_id),
                requested_model=req.model,
                selected_model=model,
                selected_tier=cfg.tier.value,
                complexity_score=plan.complexity.score,
                routing_reason=plan.decision.routing_reason,
                fallback_triggered=fallback,
                fallback_reason=fallback_reason,
                input_tokens=costs.input_tokens,
                output_tokens=costs.output_tokens,
                latency_ms=total_ms,
                time_to_first_token_ms=ttft_ms,
                simulated_input_cost=costs.input_cost,
                simulated_output_cost=costs.output_cost,
                simulated_total_cost=costs.total_cost,
                frontier_baseline_cost=costs.frontier_baseline_cost,
                simulated_savings=costs.savings,
                http_status=status,
                success=success,
                streaming=True,
                error_type=error_type,
                attempts=meta.upstream_calls,
                prompt_snippet=self._snippet(req),
            )
            logger.info(
                "response_complete",
                extra={
                    "model": model,
                    "tier": cfg.tier.value,
                    "streaming": True,
                    "success": success,
                    "fallback": fallback,
                    "total_latency_ms": total_ms,
                    "ttft_ms": ttft_ms,
                    "input_tokens": costs.input_tokens,
                    "output_tokens": costs.output_tokens,
                    "savings_usd": costs.savings,
                },
            )
            # Only a stream that finished cleanly is a valid evaluation example.
            self._offer_shadow(
                request_id,
                req,
                plan,
                cfg,
                text="".join(capture) if capture is not None else None,
                success=success,
                stream_complete=success,
            )


def _completion_text(body: dict[str, Any]) -> str | None:
    try:
        content = body["choices"][0]["message"].get("content")
    except (KeyError, IndexError, TypeError, AttributeError):
        return None
    return content if isinstance(content, str) else None


def _delta_text(chunk: dict[str, Any]) -> str | None:
    try:
        content = chunk["choices"][0]["delta"].get("content")
    except (KeyError, IndexError, TypeError, AttributeError):
        return None
    return content if isinstance(content, str) else None
