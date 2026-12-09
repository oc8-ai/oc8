"""`interpret_rule_text`: one `set_rule` call, validated strictly against
the rule model and the catalog, never accepted, worded from the rule."""

from __future__ import annotations

import asyncio
import uuid
from typing import Any
from unittest.mock import patch

import pytest

from oc8 import models as m
from oc8.copilot import guardrail_interpret as gi
from oc8.copilot.guardrail_interpret import (
    GuardrailNotUnderstood,
    InterpreterUnavailable,
    interpret_rule_text,
)
from oc8.guardrails.model import RuleScope
from oc8.modelrouter.types import CompletionResult, ToolCall, Usage
from tests.conftest import AppSessionFactory
from tests.guardrails.test_instant import _catalog

pytestmark = pytest.mark.asyncio

TO = {"source": "arg", "path": "to"}


def _result(arguments: dict[str, Any] | None, name: str = "set_rule") -> CompletionResult:
    calls = [] if arguments is None else [ToolCall(id="c1", name=name, arguments=arguments)]
    return CompletionResult(
        text="",
        tool_calls=calls,
        usage=Usage(tokens_in=50, tokens_out=20),
        stop_reason="tool_use",
        provider="anthropic",
        model="claude-haiku",
    )


class FakeRouter:
    """Stands in for `complete_with_fallback`: records what it was asked
    and answers with `answer` (or raises it)."""

    def __init__(self, answer: Any) -> None:
        self.answer = answer
        self.calls: list[dict[str, Any]] = []

    async def __call__(self, db: Any, router: Any, **kwargs: Any) -> CompletionResult:
        self.calls.append(kwargs)
        if isinstance(self.answer, BaseException):
            raise self.answer
        if callable(self.answer):
            return await self.answer()  # type: ignore[no-any-return]
        return self.answer  # type: ignore[no-any-return]


def _deny(value: str = "@konkurrenz.de", **over: Any) -> dict[str, Any]:
    return {
        "scope": {"connection": "email", "tool": "mail_send"},
        "state": "inherit",
        "conditions": [
            {"field": TO, "type": "text", "op": "ends_with", "value": value, "then": "never"}
        ],
        "understood_as_de": "Nie an die Konkurrenz",
        "understood_as_en": "Never to the competitor",
        **over,
    }


async def _interpret(
    app_session: AppSessionFactory, fake: FakeRouter, text: str = "keine Post an die Konkurrenz"
) -> Any:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        with patch.object(gi, "complete_with_fallback", fake):
            return await interpret_rule_text(
                db,
                tenant_id=tenant,
                model_agent=None,
                text=text,
                catalog=_catalog("mail"),
                scope_hint=RuleScope(connection="email", tool="mail_send"),
            )


@pytest.fixture
def fake_router() -> FakeRouter:
    return FakeRouter(_result(_deny()))


async def test_interpret_rule_text_returns_a_validated_draft(
    app_session: AppSessionFactory, fake_router: FakeRouter
) -> None:
    draft = await _interpret(app_session, fake_router)
    assert draft.via == "model"
    assert draft.rule.scope == RuleScope(connection="email", tool="mail_send")
    assert draft.rule.state is None
    [cond] = draft.rule.conditions
    assert (cond.op, cond.value, cond.then) == ("ends_with", "@konkurrenz.de", "never")
    assert draft.rule.text == "keine Post an die Konkurrenz"
    # Worded from the rule, never from the model's prose.
    assert (
        draft.understood_as_de
        == "Mail senden (E-Mail): wenn Empfänger endet auf @konkurrenz.de: nie"
    )
    assert draft.rule.understood_as == draft.understood_as_de
    [call] = fake_router.calls
    assert call["params"].max_tokens == 512
    assert call["contains_restricted"] is False
    [tool] = call["tools"]
    assert tool.name == "set_rule"
    props = tool.parameters["properties"]
    assert props["scope"]["properties"]["connection"]["enum"] == ["email"]
    assert "mail_send" in props["scope"]["properties"]["tool"]["enum"]
    assert {"understood_as_de", "understood_as_en"} <= set(props)
    # The text is fenced as data.
    assert "<person_message" in call["messages"][0].content


async def test_interpret_rule_text_never_accepted(
    app_session: AppSessionFactory,
) -> None:
    draft = await _interpret(app_session, FakeRouter(_result(_deny(accepted=True))))
    assert draft.rule.accepted is False
    assert draft.rule.origin == "user"


async def test_interpret_rule_text_validates_against_catalog(
    app_session: AppSessionFactory,
) -> None:
    invented = _deny()
    invented["conditions"][0]["field"] = {"source": "arg", "path": "bcc_secret"}
    with pytest.raises(GuardrailNotUnderstood):
        await _interpret(app_session, FakeRouter(_result(invented)))


@pytest.mark.parametrize(
    "arguments",
    [
        pytest.param(None, id="no-tool-call"),
        pytest.param({**_deny(), "state": "maybe"}, id="unknown-state"),
        pytest.param(_deny(value=5), id="value-does-not-fit"),
        pytest.param({**_deny(), "scope": {"connection": "odoo"}}, id="connection-not-in-catalog"),
        pytest.param(
            {
                "scope": {},
                "state": "inherit",
                "limit": {"max": 3, "per": "day"},
                "understood_as_de": "x",
                "understood_as_en": "x",
            },
            id="limit-on-every-action-is-uncheckable",
        ),
        pytest.param(
            {"scope": {}, "state": "inherit", "understood_as_de": "", "understood_as_en": ""},
            id="says-nothing",
        ),
        pytest.param(
            {
                **_deny(),
                "conditions": [
                    {
                        "field": {"source": "record", "key": "x"},
                        "type": "text",
                        "op": "eq",
                        "value": "x",
                        "then": "never",
                    }
                ],
            },
            id="stage-2-record-field",
        ),
    ],
)
async def test_anything_that_does_not_parse_is_dropped(
    app_session: AppSessionFactory, arguments: dict[str, Any] | None
) -> None:
    with pytest.raises(GuardrailNotUnderstood) as raised:
        await _interpret(app_session, FakeRouter(_result(arguments)))
    assert not isinstance(raised.value, InterpreterUnavailable)


async def test_a_failed_call_is_unavailable(app_session: AppSessionFactory) -> None:
    with pytest.raises(InterpreterUnavailable):
        await _interpret(app_session, FakeRouter(RuntimeError("provider down")))


async def test_a_slow_call_times_out_as_unavailable(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(gi, "INTERPRET_TIMEOUT_S", 0.05)

    async def _slow() -> CompletionResult:
        await asyncio.sleep(5)
        return _result(_deny())

    with pytest.raises(InterpreterUnavailable):
        await _interpret(app_session, FakeRouter(_slow))


async def test_the_call_is_metered(app_session: AppSessionFactory) -> None:
    from sqlalchemy import select

    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        with patch.object(gi, "complete_with_fallback", FakeRouter(_result(_deny()))):
            await interpret_rule_text(
                db,
                tenant_id=tenant,
                model_agent=None,
                text="keine Post an die Konkurrenz",
                catalog=_catalog("mail"),
                scope_hint=None,
            )
    async with app_session(tenant) as db:
        rows = (await db.execute(select(m.TokenUsageRecord))).scalars().all()
    assert [(r.provider, r.tokens_in, r.tokens_out) for r in rows] == [("anthropic", 50, 20)]
