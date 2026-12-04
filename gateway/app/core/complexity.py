"""Deterministic, local complexity classifier.

Produces a score in [0, 1] from six transparent features, each normalised to [0, 1]:

    prompt_length            log-scaled size of the latest user turn
    code_signals             code fences, stack traces, SQL, language names, debugging, architecture
    reasoning_signals        analyse / prove / derive / compare / evaluate / optimise / design …
    structural_complexity    multiple questions, enumerated instructions, constraints, distinct tasks
    mathematical_complexity  equations, notation, proof vocabulary, algorithmic complexity
    context_depth            number of turns and approximate conversation size

Score = alpha * weighted_mean(all features) + (1 - alpha) * noisy_or(intent features)

where the *intent* features are code, reasoning, structural and mathematical complexity and
noisy_or(x) = 1 - prod(1 - x_i) (at least the strongest signal; corroborating signals add). Length
and context depth only contribute through the weighted mean: a long but simple request (e.g.
"summarise this article") stays cheap, while a short but hard one (e.g. "prove √2 is irrational")
is lifted by its dominant intent signal.

Keyword-based intent signals are measured on the *instruction region* of the latest user turn
(its first ``HEAD_CHARS`` and last ``TAIL_CHARS`` characters) so that the body of a pasted
document does not masquerade as the user's intent. Structural code evidence (fences, stack
traces) is measured on the full text.

The ``ComplexityClassifier`` protocol allows a learned model to replace this implementation.
"""

from __future__ import annotations

import math
import re
import time
from collections.abc import Sequence
from dataclasses import asdict, dataclass, field
from typing import Any, Protocol

HEAD_CHARS = 1200
TAIL_CHARS = 400
CHARS_PER_TOKEN = 4.0

FEATURES = (
    "prompt_length",
    "code_signals",
    "reasoning_signals",
    "structural_complexity",
    "mathematical_complexity",
    "context_depth",
)
INTENT_FEATURES = ("code_signals", "reasoning_signals", "structural_complexity", "mathematical_complexity")


@dataclass(frozen=True, slots=True)
class ComplexityWeights:
    prompt_length: float = 0.10
    code_signals: float = 0.25
    reasoning_signals: float = 0.25
    structural_complexity: float = 0.15
    mathematical_complexity: float = 0.15
    context_depth: float = 0.10
    # Blend between the weighted mean (alpha) and the strongest intent signal (1 - alpha).
    alpha: float = 0.4
    simple_below: float = 0.35
    complex_from: float = 0.65

    def __post_init__(self) -> None:
        if any(getattr(self, f) < 0 for f in FEATURES):
            raise ValueError("Feature weights must be non-negative")
        if sum(getattr(self, f) for f in FEATURES) <= 0:
            raise ValueError("At least one feature weight must be positive")
        if not 0.0 <= self.alpha <= 1.0:
            raise ValueError("alpha must be within [0, 1]")


@dataclass(frozen=True, slots=True)
class ComplexityResult:
    score: float
    features: dict[str, float]
    classification: str
    processing_time_ms: float
    approx_tokens: int = 0
    signals: dict[str, list[str]] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class ComplexityClassifier(Protocol):
    def classify(self, messages: Sequence[dict[str, Any]]) -> ComplexityResult: ...


# --------------------------------------------------------------------------------------------
# Signal vocabularies. Each entry: (label, compiled pattern, weight). A feature's raw value is
# the sum of weights of *distinct* labels that matched; it is squashed with 1 - exp(-x).
# --------------------------------------------------------------------------------------------


def _w(pattern: str) -> re.Pattern[str]:
    return re.compile(pattern, re.IGNORECASE)


_CODE_STRUCTURAL = (
    ("code_fence", re.compile(r"```"), 1.2),
    (
        "stack_trace",
        re.compile(
            r"Traceback \(most recent call last\)|^\s+at [\w.$<>]+\(.*\)$|Exception in thread|panicked at|Segmentation fault",
            re.MULTILINE,
        ),
        1.2,
    ),
    (
        "code_syntax",
        re.compile(
            r"\bdef \w+\(|\bclass \w+[(:]|\bfunction\s+\w+\s*\(|=>|#include\s*<|\bpublic static void\b|\bfn \w+\(|\bconst \w+ = |;\s*$",
            re.MULTILINE,
        ),
        0.8,
    ),
    (
        "sql",
        _w(r"\bselect\b[\s\S]{1,200}?\bfrom\b|\binsert\s+into\b|\bcreate\s+table\b|\bjoin\b[\s\S]{1,80}?\bon\b"),
        0.8,
    ),
)
_CODE_KEYWORDS = (
    (
        "language",
        _w(
            r"\b(python|javascript|typescript|java|golang|rust|c\+\+|c#|kotlin|swift|ruby|php|scala|haskell|sql|bash|react|fastapi|django|kubernetes|docker|terraform)\b"
        ),
        0.5,
    ),
    (
        "debugging",
        _w(
            r"\b(debug|bug|stack ?trace|exception|segfault|race condition|deadlock|memory leak|null pointer|traceback|fix (this|the|my) (code|error|bug)|doesn'?t compile|throws)\b"
        ),
        0.7,
    ),
    (
        "implementation",
        _w(
            r"\b(implement|refactor|write (a|an|the) (function|class|program|script|api|service|test)|unit tests?|algorithm|data structure|time complexity|api endpoint)\b"
        ),
        0.6,
    ),
    (
        "architecture",
        _w(
            r"\b(architecture|system design|distributed|microservices?|scalab(le|ility)|fault[- ]toleran(t|ce)|load balanc\w*|circuit breakers?|queue management|sharding|replication|consensus|high availability|gateway|caching layer|rate limit\w*)\b"
        ),
        0.6,
    ),
    (
        "design_system",
        _w(
            r"\bdesign (a|an|the)\b[^.?!\n]{0,80}\b(system|service|gateway|platform|pipeline|architecture|database|protocol|api)\b"
        ),
        0.9,
    ),
)
_REASONING = (
    ("analyze", _w(r"\banaly[sz](e|is|ing)\b"), 0.6),
    ("prove", _w(r"\bprove\b|\bproof\b"), 0.8),
    ("derive", _w(r"\bderiv(e|ation)\b"), 0.7),
    ("compare", _w(r"\bcompar(e|ison)\b|\bcontrast\b|\bversus\b|\bvs\.?\b"), 0.5),
    ("evaluate", _w(r"\bevaluat(e|ion)\b|\bassess\b|\bcritique\b"), 0.5),
    ("optimize", _w(r"\boptimi[sz](e|ation)\b"), 0.6),
    ("design", _w(r"\bdesign\b|\barchitect\b"), 0.6),
    (
        "explain_detail",
        _w(
            r"\bexplain\b[^.?!\n]{0,40}\b(in detail|in depth|thoroughly|rigorously)\b|\bstep[- ]by[- ]step\b|\bdeep dive\b"
        ),
        0.6,
    ),
    ("tradeoffs", _w(r"\btrade[- ]?offs?\b|\bpros and cons\b|\bjustify\b|\bwhy (does|do|is|would)\b"), 0.5),
    ("plan", _w(r"\b(strategy|roadmap|plan for|propose)\b"), 0.3),
)
_MATH = (
    (
        "proof_terms",
        _w(r"\b(theorem|lemma|corollary|prove that|by induction|contradiction|q\.?e\.?d|irrational|axiom)\b"),
        0.9,
    ),
    (
        "calculus_algebra",
        _w(
            r"\b(integral|derivative|differential equation|eigen\w*|matrix|matrices|polynomial|logarithm|limit of|converge\w*|series|vector space|determinant|square root|prime numbers?)\b"
        ),
        0.6,
    ),
    (
        "probability_stats",
        _w(r"\b(probability|expected value|variance|bayes\w*|distribution|stochastic|markov)\b"),
        0.5,
    ),
    (
        "algorithmic",
        _w(
            r"\b(big[- ]?o|asymptotic|np[- ]hard|np[- ]complete|recurrence|dynamic programming|complexity class)\b|\bO\([^)]{1,15}\)"
        ),
        0.6,
    ),
    (
        "notation",
        re.compile(
            r"\$[^$]{1,200}\$|\\(frac|sum|int|sqrt|alpha|beta|theta|lambda|mathbb)\b|[∑∫∂√∞≤≥≠∀∃∈πθλ]|\b[a-z]\s*\^\s*\d|\bsqrt\(",
            re.IGNORECASE,
        ),
        0.6,
    ),
    (
        "equation",
        re.compile(r"\b\w+\s*\(\s*[a-z]\s*\)\s*=|\b[a-z]\s*[+\-*/]\s*[a-z0-9]+\s*=\s*\w+", re.IGNORECASE),
        0.5,
    ),
)
_SIMPLE_TASK = _w(
    r"^\s*(please\s+)?(summari[sz]e|tl;?dr|translate|paraphrase|rewrite|reword|proofread|fix the grammar|extract|list the|what is|what are|who is|define)\b"
)
_ENUMERATED = re.compile(r"^\s*(\d+[.)]|[-*•]|[a-z][.)])\s+\S", re.MULTILINE)
_NESTED = re.compile(r"^(\s{2,}|\t+)(\d+[.)]|[-*•])\s+\S", re.MULTILINE)
_CONSTRAINT = _w(
    r"\b(must|must not|should|shouldn'?t|ensure|without using|at most|at least|constraint|requirement|edge cases?)\b"
)
_TASK_JOINERS = _w(r"\b(additionally|also|then|after that|finally|furthermore|as well as|and then|next,)\b")
_IMPERATIVE_START = _w(
    r"(?:^|[.!?]\s+|\n\s*)(write|implement|explain|create|build|design|add|list|describe|compare|analy[sz]e|optimi[sz]e|refactor|test|document|generate|provide|show|give|calculate|prove|derive|evaluate|summari[sz]e)\b"
)


def _squash(x: float) -> float:
    return 1.0 - math.exp(-x)


def _match(text: str, vocab: tuple[tuple[str, re.Pattern[str], float], ...]) -> tuple[float, list[str]]:
    total, hits = 0.0, []
    for label, pattern, weight in vocab:
        if pattern.search(text):
            total += weight
            hits.append(label)
    return total, hits


def message_text(message: dict[str, Any]) -> str:
    """Extract plain text from an OpenAI message (string or multi-part content)."""
    content = message.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = [p.get("text", "") for p in content if isinstance(p, dict) and p.get("type") == "text"]
        return "\n".join(t for t in parts if isinstance(t, str))
    return ""


def _instruction_region(text: str) -> str:
    if len(text) <= HEAD_CHARS + TAIL_CHARS:
        return text
    return text[:HEAD_CHARS] + "\n" + text[-TAIL_CHARS:]


def _log_scale(value: float, low: float, high: float) -> float:
    if value <= low:
        return 0.0
    return min(1.0, math.log(value / low) / math.log(high / low))


class HeuristicComplexityClassifier:
    def __init__(self, weights: ComplexityWeights | None = None) -> None:
        self.weights = weights or ComplexityWeights()

    def classify(self, messages: Sequence[dict[str, Any]]) -> ComplexityResult:
        start = time.perf_counter()
        w = self.weights

        texts = [message_text(m) for m in messages]
        user_idx = [i for i, m in enumerate(messages) if m.get("role") == "user"]
        latest = texts[user_idx[-1]] if user_idx else (texts[-1] if texts else "")
        region = _instruction_region(latest)
        total_chars = sum(len(t) for t in texts)
        latest_tokens = len(latest) / CHARS_PER_TOKEN
        total_tokens = total_chars / CHARS_PER_TOKEN
        signals: dict[str, list[str]] = {}

        # A. Prompt length: ~10 tokens → 0, ~2000 tokens → 1.
        prompt_length = _log_scale(latest_tokens, 10, 2000)

        # B. Code signals.
        struct_raw, struct_hits = _match(latest, _CODE_STRUCTURAL)
        kw_raw, kw_hits = _match(region, _CODE_KEYWORDS)
        code = _squash(struct_raw + kw_raw)
        signals["code"] = struct_hits + kw_hits

        # C. Reasoning signals.
        reason_raw, reason_hits = _match(region, _REASONING)
        reasoning = _squash(reason_raw)
        signals["reasoning"] = reason_hits

        # D. Structural complexity.
        questions = min(region.count("?"), 6)
        enumerated = min(len(_ENUMERATED.findall(region)), 8)
        nested = min(len(_NESTED.findall(region)), 4)
        constraints = min(len(_CONSTRAINT.findall(region)), 6)
        joiners = min(len(_TASK_JOINERS.findall(region)), 5)
        imperatives = min(len(_IMPERATIVE_START.findall(region)), 6)
        structural_raw = (
            0.25 * max(questions - 1, 0)
            + 0.18 * max(enumerated - 1, 0)
            + 0.25 * nested
            + 0.12 * constraints
            + 0.12 * joiners
            + 0.22 * max(imperatives - 1, 0)
        )
        structural = _squash(structural_raw)
        signals["structural"] = [
            f"{k}={v}"
            for k, v in (
                ("questions", questions),
                ("enumerated", enumerated),
                ("nested", nested),
                ("constraints", constraints),
                ("joiners", joiners),
                ("imperatives", imperatives),
            )
            if v
        ]

        # E. Mathematical complexity.
        math_raw, math_hits = _match(region, _MATH)
        mathematical = _squash(math_raw)
        signals["math"] = math_hits

        # F. Context depth: turns and conversation size.
        turns = len(messages)
        depth_turns = min(max(turns - 1, 0) / 9.0, 1.0)  # 1 msg → 0, 10+ msgs → 1
        depth_tokens = _log_scale(total_tokens, 200, 8000)
        context_depth = max(depth_turns, 0.6 * depth_tokens + 0.4 * depth_turns)

        features = {
            "prompt_length": prompt_length,
            "code_signals": code,
            "reasoning_signals": reasoning,
            "structural_complexity": structural,
            "mathematical_complexity": mathematical,
            "context_depth": context_depth,
        }

        # Simple-task dampener: a request that *opens* with a transformation verb
        # (summarise, translate, define, …) gets its intent signals halved.
        intent_scale = 0.5 if _SIMPLE_TASK.search(latest[:200]) else 1.0
        if intent_scale < 1.0:
            signals["dampener"] = ["simple_task_verb"]

        weight_sum = sum(getattr(w, f) for f in FEATURES)
        weighted_mean = (
            sum(getattr(w, f) * features[f] * (intent_scale if f in INTENT_FEATURES else 1.0) for f in FEATURES)
            / weight_sum
        )
        # Noisy-OR of the intent signals: ≥ the strongest one, and corroborating signals
        # (e.g. "prove" + proof vocabulary) reinforce each other.
        intent_miss = 1.0
        for f in INTENT_FEATURES:
            intent_miss *= 1.0 - features[f]
        intent = (1.0 - intent_miss) * intent_scale
        score = min(1.0, max(0.0, w.alpha * weighted_mean + (1.0 - w.alpha) * intent))

        if score < w.simple_below:
            classification = "simple"
        elif score < w.complex_from:
            classification = "moderate"
        else:
            classification = "complex"

        elapsed_ms = (time.perf_counter() - start) * 1000
        return ComplexityResult(
            score=round(score, 4),
            features={k: round(v, 4) for k, v in features.items()},
            classification=classification,
            processing_time_ms=round(elapsed_ms, 4),
            approx_tokens=int(total_tokens),
            signals={k: v for k, v in signals.items() if v},
        )
