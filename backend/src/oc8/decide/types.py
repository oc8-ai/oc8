"""Decision questions, answers and the provider-neutral request and result.

A decision model does not write text. It reads a piece of context and answers
typed questions with a fixed value and a confidence:

- ``yes_no``: the probability of yes;
- ``choice``: one of the given options;
- ``score``: an integer level on a scale of ``1..levels``.

Every answer, from a decision model or from an LLM, goes through
`validate_answer`. Anything that breaks the question's shape becomes ``None``,
"no answer", never a guess.

This module imports nothing from the model router, so the router can import it."""

from __future__ import annotations

import math
import re
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Literal, Protocol, get_args

QuestionKind = Literal["yes_no", "choice", "score"]
AnswerPath = Literal["decision", "llm"]

MAX_QUESTIONS = 16
MAX_OPTIONS = 255
MIN_OPTIONS = 2
MIN_LEVELS = 2
MAX_LEVELS = 10
MAX_INSTRUCTIONS_CHARS = 2000
MAX_OPTION_CHARS = 200
#: The longest context a decision call takes. `decide()` trims longer text in
#: the middle, with a marker, before any call.
MAX_CONTEXT_CHARS = 32_000
#: Question ids: lower-case letters, digits and underscores, 1-64 characters.
QUESTION_ID_RE = re.compile(r"^[a-z0-9_]{1,64}$")

_KINDS: frozenset[str] = frozenset(get_args(QuestionKind))


class DecisionUnavailable(RuntimeError):
    """The decision provider could not answer at all: a timeout, a transport
    or HTTP error, or a response that is not the expected JSON. Single
    unusable answers are not this; they come back as ``None``."""


@dataclass(frozen=True)
class Question:
    kind: QuestionKind
    instructions: str
    #: The choices of a ``choice`` question.
    options: tuple[str, ...] = ()
    #: The scale of a ``score`` question: answers are ``1..levels``.
    levels: int = 0


@dataclass(frozen=True)
class Answer:
    #: ``bool`` for yes/no, one of the options for choice, ``1..levels`` for score.
    value: bool | str | int
    #: In ``[0, 1]``. For yes/no it is ``max(p, 1 - p)``.
    confidence: float
    #: Per-option (choice), per-level (score, keyed ``"1".."levels"``) or
    #: ``{"yes", "no"}`` probabilities, when the source gives them.
    probabilities: dict[str, float] | None
    path: AnswerPath


@dataclass(frozen=True)
class DecisionRequest:
    """One call to a decision provider. Pass it through
    `ModelRouter.guard_decision` before every dispatch."""

    provider: str
    model: str
    #: Kept out of repr: it may hold restricted content.
    context: str = field(repr=False)
    questions: dict[str, Question]
    tenant_id: uuid.UUID
    request_id: uuid.UUID
    contains_restricted: bool = False
    base_url: str | None = None
    api_key: str | None = field(default=None, repr=False)
    locality: str = "cloud"
    #: Set by `ModelRouter.guard_decision`: the address it checked. The
    #: adapter connects to it (`PinnedTransport`, keeping Host and SNI) on
    #: every call, so DNS cannot move the call elsewhere after the check.
    pinned_ip: str | None = None


@dataclass(frozen=True)
class DecisionResult:
    answers: dict[str, Answer | None]
    provider: str
    model: str
    #: Billable input tokens. Decision providers bill input only.
    tokens_in: int
    #: Set by `decide()` when the context was cut to the provider's cap.
    context_truncated: bool = False


class DecisionAdapter(Protocol):
    provider: str

    async def decide(self, req: DecisionRequest) -> DecisionResult: ...


def validate_questions(questions: Mapping[str, Question]) -> None:
    """Raise `ValueError` if the questions break any limit or are malformed."""
    if not questions:
        raise ValueError("at least one question is required")
    if len(questions) > MAX_QUESTIONS:
        raise ValueError(f"at most {MAX_QUESTIONS} questions per call, got {len(questions)}")
    for qid, q in questions.items():
        if not isinstance(qid, str) or not QUESTION_ID_RE.match(qid):
            raise ValueError(f"question id {qid!r} must match {QUESTION_ID_RE.pattern}")
        if q.kind not in _KINDS:
            raise ValueError(f"question {qid!r}: unknown kind {q.kind!r}")
        if not isinstance(q.instructions, str) or not q.instructions.strip():
            raise ValueError(f"question {qid!r}: instructions are required")
        if len(q.instructions) > MAX_INSTRUCTIONS_CHARS:
            raise ValueError(
                f"question {qid!r}: instructions exceed {MAX_INSTRUCTIONS_CHARS} characters"
            )
        if q.kind == "choice":
            if not MIN_OPTIONS <= len(q.options) <= MAX_OPTIONS:
                raise ValueError(
                    f"question {qid!r}: a choice needs {MIN_OPTIONS}-{MAX_OPTIONS} options"
                )
            if any(not isinstance(o, str) or not o.strip() for o in q.options):
                raise ValueError(f"question {qid!r}: options must be non-empty strings")
            if any(len(o) > MAX_OPTION_CHARS for o in q.options):
                raise ValueError(
                    f"question {qid!r}: an option exceeds {MAX_OPTION_CHARS} characters"
                )
            if len(set(q.options)) != len(q.options):
                raise ValueError(f"question {qid!r}: options must be distinct")
        if q.kind == "score" and not MIN_LEVELS <= q.levels <= MAX_LEVELS:
            raise ValueError(f"question {qid!r}: a score needs {MIN_LEVELS}-{MAX_LEVELS} levels")


def _unit(value: object) -> float | None:
    """A real number in ``[0, 1]``, else None. Booleans are not numbers here."""
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    f = float(value)
    if not math.isfinite(f) or not 0.0 <= f <= 1.0:
        return None
    return f


def _probabilities(raw: object, keys: set[str]) -> tuple[bool, dict[str, float] | None]:
    """(ok, probabilities). Absent is fine; present must be well formed."""
    if raw is None:
        return True, None
    if not isinstance(raw, Mapping) or not raw:
        return False, None
    out: dict[str, float] = {}
    for key, value in raw.items():
        p = _unit(value)
        if key not in keys or p is None:
            return False, None
        out[key] = p
    return True, out


def validate_answer(q: Question, raw: object, *, path: AnswerPath = "decision") -> Answer | None:
    """Check one raw answer against its question; ``None`` if it is invalid.

    The raw shape is provider-neutral (adapters translate into it):

    - yes/no: ``{"probability": p}``
    - choice: ``{"choice": option, "confidence": c, "probabilities"?: {option: p}}``
    - score: ``{"score": level, "confidence": c, "probabilities"?: {"1".."levels": p}}``

    On the ``"llm"`` path ``probabilities`` is ignored: an LLM's own numbers
    for the other options are not a distribution oc8 can rely on.
    """
    if not isinstance(raw, Mapping):
        return None
    if q.kind == "yes_no":
        p = _unit(raw.get("probability"))
        if p is None:
            return None
        return Answer(p >= 0.5, max(p, 1.0 - p), {"yes": p, "no": 1.0 - p}, path)

    confidence = _unit(raw.get("confidence"))
    if confidence is None:
        return None
    if q.kind == "choice":
        choice = raw.get("choice")
        if not isinstance(choice, str) or choice not in q.options:
            return None
        if path == "llm":
            return Answer(choice, confidence, None, path)
        ok, probs = _probabilities(raw.get("probabilities"), set(q.options))
        return Answer(choice, confidence, probs, path) if ok else None
    if q.kind == "score":
        score = raw.get("score")
        if isinstance(score, bool) or not isinstance(score, int | float):
            return None
        if isinstance(score, float) and not score.is_integer():
            return None
        level = int(score)
        if not 1 <= level <= q.levels:
            return None
        if path == "llm":
            return Answer(level, confidence, None, path)
        ok, probs = _probabilities(
            raw.get("probabilities"), {str(i) for i in range(1, q.levels + 1)}
        )
        return Answer(level, confidence, probs, path) if ok else None
    return None
