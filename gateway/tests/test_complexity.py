"""Complexity classifier: behaviour on representative prompts, bounds, determinism, latency."""

from __future__ import annotations

import pytest

from app.core.complexity import FEATURES, ComplexityWeights, HeuristicComplexityClassifier

THRESHOLD = 0.55  # spec default routing threshold


def user(text: str) -> list[dict[str, str]]:
    return [{"role": "user", "content": text}]


@pytest.fixture
def clf() -> HeuristicComplexityClassifier:
    return HeuristicComplexityClassifier()


ARTICLE = (
    "The city council met on Tuesday to discuss the new park. Residents shared their views about "
    "trees, benches and parking near the north entrance. "
) * 60

PROMPTS = {
    "short_factual": user("What is HTTP?"),
    "long_summary": user("Summarize the following article in three sentences:\n\n" + ARTICLE),
    "complex_code": user(
        "I get this error in my Python FastAPI service:\n```\nTraceback (most recent call last):\n"
        '  File "app.py", line 10, in handler\n    result = await db.fetch(q)\n'
        "RuntimeError: Event loop is closed\n```\n"
        "Debug the race condition and refactor the connection pool so it is safe under concurrency."
    ),
    "math_proof": user("Prove that the square root of 2 is irrational."),
    "multi_instruction": user(
        "1. Write a function that parses CSV.\n2. Add unit tests for edge cases.\n"
        "3. Then document the API.\n4. Finally, compare performance with pandas and explain the trade-offs."
    ),
    "system_design": user(
        "Design a distributed inference gateway with adaptive routing, queue management, and circuit breakers."
    ),
}


def test_short_factual_question_is_simple(clf: HeuristicComplexityClassifier) -> None:
    r = clf.classify(PROMPTS["short_factual"])
    assert r.score < 0.2
    assert r.classification == "simple"


def test_long_summarization_is_not_complex(clf: HeuristicComplexityClassifier) -> None:
    """Length alone must not push a simple transformation task to Frontier."""
    r = clf.classify(PROMPTS["long_summary"])
    assert r.features["prompt_length"] > 0.9  # it *is* long …
    assert r.score < THRESHOLD  # … but stays on the cheap side of the threshold
    assert r.classification == "simple"


def test_complex_coding_problem_is_complex(clf: HeuristicComplexityClassifier) -> None:
    r = clf.classify(PROMPTS["complex_code"])
    assert r.score >= THRESHOLD
    assert r.features["code_signals"] > 0.8
    assert {"code_fence", "stack_trace"} <= set(r.signals["code"])


def test_short_math_proof_is_above_threshold(clf: HeuristicComplexityClassifier) -> None:
    """A short request can still be hard: proof vocabulary lifts it over the threshold."""
    r = clf.classify(PROMPTS["math_proof"])
    assert r.features["prompt_length"] < 0.1
    assert r.features["mathematical_complexity"] > 0.5
    assert r.score >= THRESHOLD


def test_multiple_instructions_raise_structural_complexity(clf: HeuristicComplexityClassifier) -> None:
    r = clf.classify(PROMPTS["multi_instruction"])
    assert r.features["structural_complexity"] > 0.5
    assert r.score >= THRESHOLD


def test_multi_turn_conversation_increases_context_depth(clf: HeuristicComplexityClassifier) -> None:
    single = clf.classify(user("Which option would be better?"))
    history = [{"role": "user", "content": "hi"}, {"role": "assistant", "content": "hello"}] * 6
    multi = clf.classify([*history, {"role": "user", "content": "Which option would be better?"}])
    assert multi.features["context_depth"] == 1.0
    assert single.features["context_depth"] == 0.0
    assert multi.score > single.score


def test_spec_routing_examples(clf: HeuristicComplexityClassifier) -> None:
    assert clf.classify(PROMPTS["short_factual"]).score < THRESHOLD
    assert clf.classify(PROMPTS["system_design"]).score >= THRESHOLD


@pytest.mark.parametrize("name", list(PROMPTS))
def test_scores_and_features_are_bounded(clf: HeuristicComplexityClassifier, name: str) -> None:
    r = clf.classify(PROMPTS[name])
    assert 0.0 <= r.score <= 1.0
    assert set(r.features) == set(FEATURES)
    assert all(0.0 <= v <= 1.0 for v in r.features.values())


def test_deterministic(clf: HeuristicComplexityClassifier) -> None:
    a = clf.classify(PROMPTS["complex_code"])
    b = clf.classify(PROMPTS["complex_code"])
    assert (a.score, a.features, a.classification) == (b.score, b.features, b.classification)


def test_degenerate_inputs() -> None:
    clf = HeuristicComplexityClassifier()
    assert clf.classify([]).score == 0.0
    assert clf.classify(user("")).score == 0.0
    multipart = [{"role": "user", "content": [{"type": "text", "text": "Prove that 17 is a prime number."}]}]
    assert clf.classify(multipart).features["mathematical_complexity"] > 0


def test_weights_are_configurable() -> None:
    prompt = PROMPTS["math_proof"]
    default = HeuristicComplexityClassifier().classify(prompt).score
    no_math = HeuristicComplexityClassifier(
        ComplexityWeights(mathematical_complexity=0.0, reasoning_signals=0.0, alpha=1.0)
    ).classify(prompt)
    assert no_math.score < default


def test_invalid_weights_rejected() -> None:
    with pytest.raises(ValueError):
        ComplexityWeights(code_signals=-1)
    with pytest.raises(ValueError):
        ComplexityWeights(alpha=1.5)


def test_classification_overhead_under_target(clf: HeuristicComplexityClassifier) -> None:
    """Engineering target: < 20 ms per classification (measured, generous bound for CI noise)."""
    worst = max(clf.classify(PROMPTS[name]).processing_time_ms for name in PROMPTS for _ in range(5))
    assert worst < 20.0
