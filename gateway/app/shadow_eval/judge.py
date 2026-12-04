"""Frontier-model judge, called through the existing provider abstraction.

The judge reads the frontier breaker's state (it defers while the circuit is OPEN) but never
records successes/failures into it: evaluation load must not trip breakers for user traffic.
Model output is never trusted: JSON is extracted defensively and validated by ``JudgeVerdict``.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from pydantic import ValidationError

from app.core.exceptions import GatewayError
from app.providers.base import InferenceProvider
from app.shadow_eval.rubric import REPAIR_INSTRUCTION, build_messages
from app.shadow_eval.schemas import EvalJob, JudgeVerdict

logger = logging.getLogger("gateway.shadow_eval.judge")

MAX_JUDGE_OUTPUT_CHARS = 50_000
_THINK = re.compile(r"<think>.*?(</think>|$)", re.DOTALL | re.IGNORECASE)
_FENCE = re.compile(r"```(?:json)?", re.IGNORECASE)


class JudgeError(GatewayError):
    http_status = 502
    error_type = "judge_error"
    code = "judge_error"


class JudgeOutputError(JudgeError):
    code = "judge_malformed_output"


class JudgeUnavailableError(JudgeError):
    code = "judge_unavailable"


class JudgeTimeoutError(JudgeError):
    code = "judge_timeout"


def extract_verdict(text: str) -> JudgeVerdict:
    """Return the first JSON object in ``text`` that validates as a ``JudgeVerdict``.

    Reasoning blocks and markdown fences are stripped; every ``{`` is tried as the start of a JSON
    value with ``raw_decode`` (no regex-based brace matching), and only a schema-valid object is
    accepted. Raises ``JudgeOutputError`` otherwise.
    """
    if not text:
        raise JudgeOutputError("Judge returned an empty response")
    cleaned = _FENCE.sub("", _THINK.sub("", text[:MAX_JUDGE_OUTPUT_CHARS]))
    decoder = json.JSONDecoder()
    last_error = "no JSON object found"
    idx = cleaned.find("{")
    while idx != -1:
        try:
            obj, _ = decoder.raw_decode(cleaned, idx)
        except json.JSONDecodeError:
            obj = None
        if isinstance(obj, dict):
            try:
                return JudgeVerdict.model_validate(obj)
            except ValidationError as exc:
                last_error = f"schema validation failed ({exc.error_count()} errors)"
        idx = cleaned.find("{", idx + 1)
    raise JudgeOutputError(f"Judge output rejected: {last_error}")


def response_text(body: dict[str, Any]) -> str:
    try:
        content = body["choices"][0]["message"].get("content")
    except (KeyError, IndexError, TypeError, AttributeError):
        return ""
    return content if isinstance(content, str) else ""


@dataclass(slots=True)
class JudgeResult:
    verdict: JudgeVerdict
    latency_ms: float
    calls: int
    # Summed over every judge call for this evaluation (incl. a repair re-ask). None when any
    # call came back without provider-reported usage: unknown, never guessed.
    input_tokens: int | None = None
    output_tokens: int | None = None
    cost: float | None = None


class Judge:
    def __init__(
        self,
        provider: InferenceProvider,
        *,
        max_tokens: int,
        timeout_seconds: float,
        malformed_retries: int = 1,
        is_available: Callable[[], Awaitable[bool]] | None = None,
        clock: Callable[[], float] = time.perf_counter,
    ) -> None:
        self._provider = provider
        self._max_tokens = max_tokens
        self._timeout = timeout_seconds
        self._malformed_retries = malformed_retries
        self._is_available = is_available
        self._clock = clock

    @property
    def model_id(self) -> str:
        return self._provider.config.model_id

    async def evaluate(self, job: EvalJob) -> JudgeResult:
        if self._is_available is not None and not await self._is_available():
            raise JudgeUnavailableError(f"Judge model '{self.model_id}' circuit is open")
        messages = build_messages(job)
        started = self._clock()
        calls = 0
        tokens_in: int | None = 0
        tokens_out: int | None = 0
        for attempt in range(self._malformed_retries + 1):
            payload = {"messages": messages, "temperature": 0.0, "max_tokens": self._max_tokens, "stream": False}
            calls += 1
            try:
                async with asyncio.timeout(self._timeout):
                    response = await self._provider.chat(payload)
            except TimeoutError as exc:
                raise JudgeTimeoutError(f"Judge did not answer within {self._timeout:.0f}s") from exc
            usage = getattr(response, "usage", None)
            if usage is None or tokens_in is None or tokens_out is None:
                tokens_in = tokens_out = None
            else:
                tokens_in += usage.prompt_tokens
                tokens_out += usage.completion_tokens
            try:
                verdict = extract_verdict(response_text(response.body))
            except JudgeOutputError as exc:
                logger.warning(
                    "judge_output_rejected",
                    extra={"request_id": job.request_id, "attempt": attempt + 1, "detail": exc.message},
                )
                if attempt >= self._malformed_retries:
                    raise
                # Re-ask without echoing the (untrusted, possibly huge) bad output back.
                messages = [*messages, {"role": "user", "content": REPAIR_INSTRUCTION}]
                continue
            cost = None
            if tokens_in is not None and tokens_out is not None:
                cost = round(sum(self._provider.config.price.cost(tokens_in, tokens_out)), 10)
            return JudgeResult(verdict, (self._clock() - started) * 1000, calls, tokens_in, tokens_out, cost)
        raise JudgeOutputError("Judge output rejected")  # pragma: no cover - loop always returns or raises
