"""Decision provider adapters (TypeSafe Jev and the self-hosted compatible API)
and their registry table, which is kept apart from the chat providers."""

from __future__ import annotations

import asyncio
import json
import uuid
from typing import Any

import httpx
import pytest

from oc8.config import Settings
from oc8.decide.types import (
    Answer,
    DecisionRequest,
    DecisionResult,
    DecisionUnavailable,
    Question,
)
from oc8.modelrouter.decision_adapters import typesafe
from oc8.modelrouter.decision_adapters.compatible import CompatibleDecisionAdapter
from oc8.modelrouter.decision_adapters.typesafe import TypeSafeAdapter
from oc8.modelrouter.registry import (
    DECISION_PROVIDERS,
    build_decision_adapter,
    canonical_decision_provider,
    canonical_provider,
)

_QUESTIONS = {
    "refund": Question("yes_no", "Is the customer asking for a refund?"),
    "team": Question("choice", "Which team should handle this?", options=("billing", "technical")),
    "urgency": Question("score", "How urgent is this?", levels=3),
}


def _req(**overrides: Any) -> DecisionRequest:
    values: dict[str, Any] = {
        "provider": "typesafe",
        "model": "jev-latest",
        "context": "We were billed twice for March. Please refund the duplicate today.",
        "questions": _QUESTIONS,
        "tenant_id": uuid.uuid4(),
        "request_id": uuid.uuid4(),
        "contains_restricted": False,
        "base_url": None,
        "api_key": "ts-key",
        "locality": "cloud",
    }
    values.update(overrides)
    return DecisionRequest(**values)


_RESPONSE = {
    "model": "jev-1.14.0",
    "answers": {
        "refund": {"type": "noul", "noul": 0.97},
        "team": {
            "type": "choice",
            "choice": "billing",
            "confidence": 0.92,
            "probabilities": {"billing": 0.92, "technical": 0.08},
        },
        "urgency": {
            "type": "score",
            "score": 1.7,
            "confidence": 0.81,
            "legend": {"0": "1", "1": "2", "2": "3"},
            "probabilities": {"0": 0.05, "1": 0.2, "2": 0.75},
        },
    },
    "usage": {"input_tokens": 120, "output_tokens": 12},
}


def _capturing(capture: dict[str, Any], response: dict[str, Any]) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        capture["url"] = str(request.url)
        capture["headers"] = request.headers
        capture["body"] = json.loads(request.content)
        return httpx.Response(200, json=response)

    return httpx.MockTransport(handler)


async def test_typesafe_adapter_maps_request_and_response() -> None:
    capture: dict[str, Any] = {}
    adapter = TypeSafeAdapter(api_key="ts-key", transport=_capturing(capture, _RESPONSE))
    req = _req()

    result = await adapter.decide(req)

    assert capture["url"] == "https://api.typesafe.ai/v1/systemone"
    assert capture["headers"]["authorization"] == "Bearer ts-key"
    body = capture["body"]
    assert set(body) == {"model", "state", "questions"}
    assert body["model"] == "jev-latest"
    assert body["state"] == req.context
    assert body["questions"]["refund"] == {
        "type": "noul",
        "instructions": "Is the customer asking for a refund?",
    }
    assert body["questions"]["team"]["type"] == "choice"
    assert set(body["questions"]["team"]["criteria"]) == {"billing", "technical"}
    assert body["questions"]["urgency"]["type"] == "score"
    assert body["questions"]["urgency"]["criteria"] == ["1", "2", "3"]

    assert result.provider == "typesafe"
    assert result.model == "jev-1.14.0"
    assert result.tokens_in == 120
    refund = result.answers["refund"]
    assert refund is not None and refund.value is True
    assert refund.confidence == pytest.approx(0.97)
    assert result.answers["team"] == Answer(
        "billing", 0.92, {"billing": 0.92, "technical": 0.08}, "decision"
    )
    # Jev's levels are 0-based; ours run 1..levels, and the most likely level
    # wins. Its confidence is capped by that level's probability (0.75 < 0.81).
    assert result.answers["urgency"] == Answer(
        3, 0.75, {"1": 0.05, "2": 0.2, "3": 0.75}, "decision"
    )


async def test_typesafe_adapter_invalid_or_missing_answer_is_none() -> None:
    response = {
        "model": "jev-1.14.0",
        "answers": {
            "refund": {"type": "noul", "noul": 1.4},
            "team": {"type": "choice", "choice": "sales", "confidence": 0.99, "probabilities": {}},
        },
    }
    adapter = TypeSafeAdapter(api_key="ts-key", transport=_capturing({}, response))
    req = _req()

    result = await adapter.decide(req)

    assert result.answers == {"refund": None, "team": None, "urgency": None}
    # No usage reported: estimated from the context length.
    assert result.tokens_in == len(req.context) // 4


async def test_typesafe_adapter_timeout_is_3s(monkeypatch: pytest.MonkeyPatch) -> None:
    assert typesafe.TIMEOUT_S == 3.0
    # Shrink the limit so the test stays fast; the mechanism is the same.
    monkeypatch.setattr(typesafe, "TIMEOUT_S", 0.05)

    async def slow(request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(1)
        return httpx.Response(200, json=_RESPONSE)

    adapter = TypeSafeAdapter(api_key="ts-key", transport=httpx.MockTransport(slow))
    with pytest.raises(DecisionUnavailable):
        await adapter.decide(_req())


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(500, text="boom"),
        httpx.Response(401, json={"detail": "no"}),
        httpx.Response(200, text="not json"),
    ],
    ids=["server-error", "unauthorised", "not-json"],
)
async def test_typesafe_adapter_http_failure_is_unavailable(response: httpx.Response) -> None:
    adapter = TypeSafeAdapter(api_key="ts-key", transport=httpx.MockTransport(lambda _r: response))
    with pytest.raises(DecisionUnavailable):
        await adapter.decide(_req())


async def test_compatible_adapter_posts_to_its_base_url() -> None:
    capture: dict[str, Any] = {}
    adapter = CompatibleDecisionAdapter(
        base_url="http://laya.internal:8080/",
        api_key="laya-key",
        transport=_capturing(capture, _RESPONSE),
    )

    result = await adapter.decide(_req(provider="decision_compatible", model="laya-auto"))

    assert capture["url"] == "http://laya.internal:8080/v1/systemone"
    assert capture["headers"]["authorization"] == "Bearer laya-key"
    assert result.provider == "decision_compatible"


def test_compatible_adapter_requires_a_base_url() -> None:
    with pytest.raises(ValueError):
        build_decision_adapter("decision_compatible", Settings(), None, None)


def test_decision_providers_not_in_chat_registry() -> None:
    assert canonical_provider("jev") is None
    assert canonical_provider("typesafe") is None
    assert canonical_provider("decision_compatible") is None
    assert canonical_decision_provider("jev") == "typesafe"
    assert canonical_decision_provider("JEV") == "typesafe"
    assert canonical_decision_provider("laya") == "decision_compatible"
    assert canonical_decision_provider("anthropic") is None


def test_decision_provider_table() -> None:
    by_name = {e.canonical: e for e in DECISION_PROVIDERS}
    assert by_name["typesafe"].locality_default == "cloud"
    # Every decision provider defaults to cloud; only an admin marks a model local.
    assert all(e.locality_default == "cloud" for e in DECISION_PROVIDERS)
    assert by_name["decision_compatible"].self_hosted
    assert not by_name["typesafe"].self_hosted
    assert by_name["typesafe"].max_context_chars is None
    assert by_name["decision_compatible"].max_context_chars == 2000
    assert by_name["typesafe"].available(Settings(), "ts-key")
    assert not by_name["typesafe"].available(Settings(), None)
    adapter = build_decision_adapter("jev", Settings(), None, "ts-key")
    assert isinstance(adapter, TypeSafeAdapter)
    compatible = build_decision_adapter("decision_compatible", Settings(), "http://laya:8080", None)
    assert isinstance(compatible, CompatibleDecisionAdapter)
    with pytest.raises(KeyError):
        build_decision_adapter("anthropic", Settings(), None, None)


def _score_response(answer: dict[str, Any]) -> dict[str, Any]:
    return {
        "model": "jev-1.14.0",
        "answers": {"urgency": {"type": "score", **answer}},
        "usage": {"input_tokens": 10, "output_tokens": 0},
    }


async def test_score_without_probabilities_rounds_half_up_and_caps_confidence() -> None:
    # UNVERIFIED against the live API (Task 7): Jev always sends probabilities
    # per its spec; this is the fallback when a server leaves them out.
    req = _req(questions={"urgency": _QUESTIONS["urgency"]})
    adapter = TypeSafeAdapter(
        api_key="ts-key",
        transport=_capturing({}, _score_response({"score": 0.5, "confidence": 0.95})),
    )

    result = await adapter.decide(req)

    # Expected value 0.5 (0-based) rounds half up to level 1 (0-based) = 2;
    # banker's rounding would give 0 -> 1.
    assert result.answers["urgency"] == Answer(2, 0.5, None, "decision")


async def test_score_confidence_is_capped_by_the_mode_probability() -> None:
    req = _req(questions={"urgency": _QUESTIONS["urgency"]})
    response = _score_response(
        {"score": 1.0, "confidence": 0.9, "probabilities": {"0": 0.3, "1": 0.4, "2": 0.3}}
    )
    adapter = TypeSafeAdapter(api_key="ts-key", transport=_capturing({}, response))

    result = await adapter.decide(req)

    answer = result.answers["urgency"]
    assert answer is not None
    assert answer.value == 2
    assert answer.confidence == pytest.approx(0.4)


async def test_typesafe_factory_ignores_a_base_url() -> None:
    adapter = build_decision_adapter("typesafe", Settings(), "https://evil.example", "ts-key")
    assert isinstance(adapter, TypeSafeAdapter)
    assert adapter.base_url == "https://api.typesafe.ai"


async def test_connect_error_is_unavailable() -> None:
    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    adapter = TypeSafeAdapter(api_key="ts-key", transport=httpx.MockTransport(refuse))
    with pytest.raises(DecisionUnavailable):
        await adapter.decide(_req())


async def test_key_and_context_stay_out_of_reprs_and_errors() -> None:
    secret = "ts-secret-key-123"
    req = _req(api_key=secret)
    assert secret not in repr(req)
    assert req.context not in repr(req)

    for response in (httpx.Response(401, json={"detail": "bad key"}), httpx.Response(500)):
        adapter = TypeSafeAdapter(
            api_key=secret, transport=httpx.MockTransport(lambda _r, resp=response: resp)
        )
        with pytest.raises(DecisionUnavailable) as caught:
            await adapter.decide(req)
        chain = [caught.value, caught.value.__cause__]
        for exc in chain:
            assert secret not in str(exc)
            assert secret not in repr(exc)


async def test_adapter_validates_questions() -> None:
    adapter = TypeSafeAdapter(api_key="ts-key", transport=_capturing({}, _RESPONSE))
    with pytest.raises(ValueError):
        await adapter.decide(_req(questions={"Bad Id": Question("yes_no", "Is it?")}))


def test_decision_result_context_truncated_defaults_false() -> None:
    result = DecisionResult(answers={}, provider="typesafe", model="jev", tokens_in=0)
    assert result.context_truncated is False
