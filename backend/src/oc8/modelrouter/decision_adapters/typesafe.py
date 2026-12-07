"""TypeSafe's Jev decision model ("System One"), over its HTTP API.

Spike, 2026-12-07, against the public docs (docs.typesafe.ai, quick start and
llms.txt index) and the OpenAPI document at https://api.typesafe.ai/openapi.json
(API version 0.2.0). No key was used and the live API was never called, so
the shapes below are VERIFIED AGAINST THE PUBLISHED SPEC ONLY; the live check
is Task 7.

- Endpoint: ``POST https://api.typesafe.ai/v1/systemone``. ``GET /v1/models``
  lists the models; ``jev-latest`` (stable, jev-1.13.0) and ``jev-preview``
  (jev-1.14.0) are aliases.
- Auth: ``Authorization: Bearer <API_KEY>``.
- Request: ``{"model", "state", "questions": {id: question}}``.
  ``state`` is a string (or JSON); the questions are keyed by caller ids:
  - ``{"type": "noul", "instructions"}`` (yes/no);
  - ``{"type": "choice", "instructions", "criteria": {name: description}}``,
    1-255 choices;
  - ``{"type": "score", "instructions", "criteria": [level descriptions]}``,
    1-10 levels, positions 0-based.
  ``box`` questions and image ``assets`` exist but are not used here.
- Response: ``{"model", "answers": {id: answer}, "usage"}``:
  - noul: ``{"type": "noul", "noul": p}``, the probability of yes, and no
    separate confidence;
  - choice: ``{"type": "choice", "choice", "confidence", "probabilities": {name: p}}``;
  - score: ``{"type": "score", "score": expected value (may be fractional),
    "confidence", "legend", "probabilities": {"0".."n-1": p}}``.
  ``model`` is the concrete model that answered, which may differ from the alias.
- Tokens: ``usage.input_tokens`` (billable) and ``usage.output_tokens``
  (free) ARE reported. If a server leaves ``usage`` out, input tokens are
  estimated as ``len(context) // 4``.
- Billing unit: input tokens ($42 per billion on typesafe.ai's pricing);
  output tokens are free, so oc8 meters ``tokens_out=0``.

Mapping onto `oc8.decide.types`:

- yes/no -> noul; ``p = noul``.
- choice -> each option is sent as ``{option: option}`` (a choice without a
  description is read by its name; repeating it stays valid for servers that
  reject a null description).
- score -> ``criteria = ["1", ..., "levels"]`` so level k sits at position
  k-1. The answer is the most likely level (argmax of ``probabilities``) + 1,
  not the rounded expected value: our scores are integers and the mode is
  the level the confidence speaks about. Probabilities are re-keyed to
  ``"1".."levels"``. The confidence is ``min(confidence, p[mode])``.
  Without probabilities the level is ``score`` rounded half up, + 1, and the
  confidence is capped at 0.5 so the cascade asks the LLM. UNVERIFIED: how
  Jev's score confidence relates to the mode; Task 7's live check settles it.
- Every answer goes through `validate_answer`; a missing, mistyped or invalid
  answer is ``None``. A timeout, HTTP error or non-JSON body raises
  `DecisionUnavailable`.

Error messages carry the provider, the status or the exception type only,
never the key or the context.

The context goes in ``state``, a data field apart from every question's
instructions, so text inside it is never sent as an instruction."""

from __future__ import annotations

import asyncio
import logging
import math
from collections.abc import Mapping
from typing import Any

import httpx

from oc8.decide.types import (
    Answer,
    DecisionRequest,
    DecisionResult,
    DecisionUnavailable,
    Question,
    validate_answer,
    validate_questions,
)
from oc8.net.outbound import PinnedTransport, is_blocked_ip

logger = logging.getLogger(__name__)

TYPESAFE_BASE_URL = "https://api.typesafe.ai"
#: Hard limit on one decision call, connect to last byte.
TIMEOUT_S = 3.0
_PATH = "/v1/systemone"


def _question_payload(q: Question) -> dict[str, Any]:
    if q.kind == "yes_no":
        return {"type": "noul", "instructions": q.instructions}
    if q.kind == "choice":
        return {
            "type": "choice",
            "instructions": q.instructions,
            "criteria": {option: option for option in q.options},
        }
    return {
        "type": "score",
        "instructions": q.instructions,
        "criteria": [str(level) for level in range(1, q.levels + 1)],
    }


def build_payload(req: DecisionRequest) -> dict[str, Any]:
    return {
        "model": req.model,
        "state": req.context,
        "questions": {qid: _question_payload(q) for qid, q in req.questions.items()},
    }


#: Confidence ceiling for a score answer without per-level probabilities:
#: below any cascade threshold (>= 0.5), so the question goes to the LLM.
_NO_PROBABILITIES_CONFIDENCE = 0.5


def _capped(confidence: object, cap: float) -> object:
    """``min(confidence, cap)`` for a number; anything else is passed on for
    `validate_answer` to reject."""
    if isinstance(confidence, bool) or not isinstance(confidence, int | float):
        return confidence
    return min(float(confidence), cap)


def _score_raw(answer: Mapping[str, Any], levels: int) -> dict[str, Any] | None:
    """Jev's score answer -> neutral. UNVERIFIED (Task 7 live check): how Jev's
    ``confidence`` relates to the mode level. Until then the confidence is
    ``min(confidence, p[mode])``, and 0.5 at most without probabilities."""
    raw_probs = answer.get("probabilities")
    probs: dict[str, Any] | None = None
    if isinstance(raw_probs, Mapping) and raw_probs:
        try:
            probs = {str(int(k) + 1): v for k, v in raw_probs.items()}
            mode_key, mode_p = max(raw_probs.items(), key=lambda kv: float(kv[1]))
            level = int(mode_key) + 1
            cap = float(mode_p)
        except (TypeError, ValueError):
            return None
        if len(probs) != levels:
            return None
    else:
        score = answer.get("score")
        if isinstance(score, bool) or not isinstance(score, int | float):
            return None
        if not math.isfinite(score):
            return None
        # Round half up (not banker's rounding) from 0-based to 1-based.
        level = math.floor(score + 0.5) + 1
        cap = _NO_PROBABILITIES_CONFIDENCE
    return {
        "score": level,
        "confidence": _capped(answer.get("confidence"), cap),
        "probabilities": probs,
    }


def _neutral_raw(q: Question, answer: object) -> dict[str, Any] | None:
    """Translate one Jev answer into `validate_answer`'s neutral shape."""
    if not isinstance(answer, Mapping):
        return None
    kind = answer.get("type")
    if q.kind == "yes_no" and kind == "noul":
        return {"probability": answer.get("noul")}
    if q.kind == "choice" and kind == "choice":
        return {
            "choice": answer.get("choice"),
            "confidence": answer.get("confidence"),
            "probabilities": answer.get("probabilities"),
        }
    if q.kind == "score" and kind == "score":
        return _score_raw(answer, q.levels)
    return None


def parse_response(req: DecisionRequest, data: object, *, provider: str) -> DecisionResult:
    if not isinstance(data, Mapping):
        raise DecisionUnavailable(f"{provider}: response is not a JSON object")
    raw_answers = data.get("answers")
    if not isinstance(raw_answers, Mapping):
        raw_answers = {}
    answers: dict[str, Answer | None] = {}
    for qid, q in req.questions.items():
        raw = _neutral_raw(q, raw_answers.get(qid))
        answers[qid] = validate_answer(q, raw, path="decision") if raw is not None else None
    usage = data.get("usage")
    tokens_in = usage.get("input_tokens") if isinstance(usage, Mapping) else None
    if isinstance(tokens_in, bool) or not isinstance(tokens_in, int) or tokens_in < 0:
        tokens_in = len(req.context) // 4
    model = data.get("model")
    return DecisionResult(
        answers=answers,
        provider=provider,
        model=model if isinstance(model, str) and model else req.model,
        tokens_in=tokens_in,
    )


def _internal(req: DecisionRequest) -> bool:
    """Whether the call goes to the internal network: a local model, or one
    pinned to a non-public address (an operator-allowlisted host)."""
    return req.locality == "local" or (req.pinned_ip is not None and is_blocked_ip(req.pinned_ip))


class TypeSafeAdapter:
    """Jev's ``/v1/systemone`` API at ``base_url`` (TypeSafe's by default)."""

    provider = "typesafe"

    def __init__(
        self,
        api_key: str = "",
        base_url: str = TYPESAFE_BASE_URL,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        base = base_url.rstrip("/")
        # Accept a base URL given with or without the version segment.
        self._base_url = base.removesuffix("/v1")
        self._api_key = api_key
        self._transport = transport

    @property
    def base_url(self) -> str:
        return self._base_url

    def _headers(self) -> dict[str, str]:
        headers = {"content-type": "application/json"}
        if self._api_key:
            headers["Authorization"] = f"Bearer {self._api_key}"
        return headers

    async def decide(self, req: DecisionRequest) -> DecisionResult:
        # Callers validate already; a broken question must not reach the wire.
        validate_questions(req.questions)
        if not _internal(req):
            return await self._call(req)
        try:
            return await self._call(req)
        except DecisionUnavailable as exc:
            # An endpoint on the internal network: the status, timeout or
            # connect error would let a tenant probe it, so the detail goes
            # to the server log only.
            logger.info("%s: internal decision endpoint failed: %s", self.provider, exc)
            raise DecisionUnavailable("decision model not reachable") from None

    async def _call(self, req: DecisionRequest) -> DecisionResult:
        timeout = TIMEOUT_S
        # The address the router's guard checked, when it set one: a fresh
        # pin per call, around the injected transport if there is one.
        transport: httpx.AsyncBaseTransport | None = self._transport
        if req.pinned_ip:
            transport = PinnedTransport(req.pinned_ip, inner=self._transport)
        try:
            # httpx enforces its timeout per phase; asyncio.timeout bounds the
            # whole call, whatever the transport does.
            async with (
                asyncio.timeout(timeout),
                httpx.AsyncClient(timeout=timeout, transport=transport) as client,
            ):
                resp = await client.post(
                    f"{self._base_url}{_PATH}", json=build_payload(req), headers=self._headers()
                )
                resp.raise_for_status()
                data = resp.json()
        except TimeoutError as exc:
            raise DecisionUnavailable(f"{self.provider}: timed out after {timeout}s") from exc
        except httpx.HTTPStatusError as exc:
            raise DecisionUnavailable(f"{self.provider}: HTTP {exc.response.status_code}") from exc
        except httpx.HTTPError as exc:
            raise DecisionUnavailable(f"{self.provider}: {type(exc).__name__}") from exc
        except ValueError as exc:
            raise DecisionUnavailable(f"{self.provider}: response is not JSON") from exc
        return parse_response(req, data, provider=self.provider)
