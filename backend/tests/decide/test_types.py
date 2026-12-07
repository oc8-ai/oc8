"""Decision question types: the limits on questions and the validation of answers."""

from __future__ import annotations

import pytest

from oc8.decide.types import Answer, Question, validate_answer, validate_questions


def _yes_no() -> Question:
    return Question("yes_no", "Is this about billing?")


@pytest.mark.parametrize(
    "questions",
    [
        {"q": Question("choice", "Pick one", options=tuple(f"o{i}" for i in range(256)))},
        {"q": Question("score", "How urgent?", levels=1)},
        {"q": Question("score", "How urgent?", levels=11)},
        {f"q{i}": Question("yes_no", "Is it?") for i in range(17)},
        {"q": Question("yes_no", "x" * 2001)},
    ],
    ids=["256-options", "levels-1", "levels-11", "17-questions", "2001-char-instructions"],
)
def test_validate_questions_rejects_limits(questions: dict[str, Question]) -> None:
    with pytest.raises(ValueError):
        validate_questions(questions)


def test_validate_questions_accepts_the_limits() -> None:
    validate_questions({f"q{i}": _yes_no() for i in range(16)})
    validate_questions({"q" * 64: _yes_no()})
    validate_questions({"choice": Question("choice", "Pick one", options=("a" * 200, "b"))})
    validate_questions(
        {
            "choice": Question("choice", "x" * 2000, options=tuple(f"o{i}" for i in range(255))),
            "low": Question("score", "How urgent?", levels=2),
            "high": Question("score", "How urgent?", levels=10),
        }
    )


@pytest.mark.parametrize(
    "questions",
    [
        {},
        {"q": Question("maybe", "Is it?")},  # type: ignore[arg-type]
        {"q": Question("yes_no", "   ")},
        {"q": Question("choice", "Pick one", options=("a",))},
        {"q": Question("choice", "Pick one", options=("a", "a"))},
        {"": _yes_no()},
        {"Upper": _yes_no()},
        {"has space": _yes_no()},
        {"q" * 65: _yes_no()},
        {"q": Question("choice", "Pick one", options=("a", 2))},  # type: ignore[arg-type]
        {"q": Question("yes_no", 42)},  # type: ignore[arg-type]
        {"q": Question("choice", "Pick one", options=("a", "b" * 201))},
    ],
    ids=[
        "empty",
        "unknown-kind",
        "blank-instructions",
        "one-option",
        "duplicate-option",
        "no-id",
        "upper-case-id",
        "id-with-space",
        "65-char-id",
        "non-str-option",
        "non-str-instructions",
        "201-char-option",
    ],
)
def test_validate_questions_rejects_malformed(questions: dict[str, Question]) -> None:
    with pytest.raises(ValueError):
        validate_questions(questions)


def test_validate_answer_choice_outside_options_is_none() -> None:
    q = Question("choice", "Which team?", options=("billing", "technical"))
    assert validate_answer(q, {"choice": "sales", "confidence": 0.9}) is None


def test_validate_answer_choice_inside_options() -> None:
    q = Question("choice", "Which team?", options=("billing", "technical"))
    answer = validate_answer(
        q,
        {
            "choice": "billing",
            "confidence": 0.9,
            "probabilities": {"billing": 0.9, "technical": 0.1},
        },
    )
    assert answer == Answer("billing", 0.9, {"billing": 0.9, "technical": 0.1}, "decision")


def test_validate_answer_yes_no_probability_bounds() -> None:
    q = _yes_no()
    assert validate_answer(q, {"probability": 1.2}) is None
    assert validate_answer(q, {"probability": -0.1}) is None
    answer = validate_answer(q, {"probability": 0.3})
    assert answer is not None
    assert answer.value is False
    assert answer.confidence == pytest.approx(0.7)
    assert answer.path == "decision"


def test_validate_answer_score_must_be_inside_its_scale() -> None:
    q = Question("score", "How urgent?", levels=5)
    assert validate_answer(q, {"score": 0, "confidence": 0.9}) is None
    assert validate_answer(q, {"score": 6, "confidence": 0.9}) is None
    assert validate_answer(q, {"score": 2.5, "confidence": 0.9}) is None
    assert validate_answer(q, {"score": True, "confidence": 0.9}) is None
    answer = validate_answer(q, {"score": 5, "confidence": 0.8}, path="llm")
    assert answer == Answer(5, 0.8, None, "llm")


@pytest.mark.parametrize(
    "raw", [None, "yes", {"choice": "billing"}, {"choice": "billing", "confidence": 1.5}]
)
def test_validate_answer_malformed_is_none(raw: object) -> None:
    q = Question("choice", "Which team?", options=("billing", "technical"))
    assert validate_answer(q, raw) is None
