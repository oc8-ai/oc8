"""`interpret_own_action`: one `set_own_action` call, validated strictly
(the own action's model with a recomputed id, its static check, no read
tool, at most four match keys), never accepted, worded from the action."""

from __future__ import annotations

import asyncio
import dataclasses
import json
import uuid
from typing import Any
from unittest.mock import patch

import pytest

from oc8.copilot import guardrail_interpret as gi
from oc8.copilot.guardrail_interpret import (
    GuardrailNotUnderstood,
    InterpreterUnavailable,
    OwnActionDraft,
    interpret_own_action,
)
from oc8.guardrails.catalog import ActionEntry, ConnectionActions
from oc8.guardrails.model import own_action_id
from oc8.modelrouter.types import CompletionResult
from tests.conftest import AppSessionFactory
from tests.copilot.test_interpret_rule_text import FakeRouter, _result

pytestmark = pytest.mark.asyncio

_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "model": {"type": "string"},
        "method": {"type": "string"},
        "ids": {"type": "array", "items": {"type": "integer"}},
    },
}


def _entry(tool: str, tier: Any) -> ActionEntry:
    return ActionEntry(
        tool=tool,
        label=tool.replace("_", " "),
        kind="read" if tier == "read" else "write",
        tier=tier,
        right="read" if tier == "read" else "modify",
        fields=(),
        input_schema=_SCHEMA,
    )


CAT = [
    ConnectionActions(
        connection="odoo",
        label="Odoo",
        actions=(_entry("call_method", "write"), _entry("search_read", "read")),
        connection_fields=(),
        schema_known=True,
    ),
    ConnectionActions(
        connection="mail",
        label="E-Mail",
        actions=(_entry("mail_send", "outward"),),
        connection_fields=(),
        schema_known=True,
    ),
]

MATCH = {"model": "sale.order", "method": "action_confirm"}


def _answer(**over: Any) -> dict[str, Any]:
    return {
        "connection": "odoo",
        "tool": "call_method",
        "match": dict(MATCH),
        "label": "Angebote bestätigen",
        **over,
    }


async def _interpret(
    app_session: AppSessionFactory,
    fake: FakeRouter,
    *,
    text: str = "Angebote bestätigen (action_confirm auf sale.order)",
    connection: str | None = "odoo",
) -> OwnActionDraft:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        with patch.object(gi, "complete_with_fallback", fake):
            return await interpret_own_action(
                db,
                tenant_id=tenant,
                model_agent=None,
                text=text,
                catalog=CAT,
                connection=connection,
            )


def _fake(arguments: dict[str, Any] | None, *, prose: str = "") -> FakeRouter:
    result = _result(arguments, name="set_own_action")
    return FakeRouter(dataclasses.replace(result, text=prose) if prose else result)


async def test_interpret_own_action_validates_the_models_answer(
    app_session: AppSessionFactory,
) -> None:
    fake = _fake(_answer(id="oa_forged"))
    draft = await _interpret(app_session, fake)
    assert draft.via == "model"
    assert draft.action.id == own_action_id("odoo", "call_method", MATCH)
    assert (draft.action.connection, draft.action.tool) == ("odoo", "call_method")
    assert draft.action.match == MATCH
    [call] = fake.calls
    [tool] = call["tools"]
    assert tool.name == "set_own_action"
    props = tool.parameters["properties"]
    assert props["connection"]["enum"] == ["odoo"]
    # Only actions that are not reads are offered.
    assert props["tool"]["enum"] == ["call_method"]
    prompt = call["messages"][0].content
    assert "<person_message" in prompt
    assert '"method"' in prompt  # the tool's input schema


async def test_interpret_own_action_refuses_a_read_tool(app_session: AppSessionFactory) -> None:
    with pytest.raises(GuardrailNotUnderstood):
        await _interpret(app_session, _fake(_answer(tool="search_read")))


async def test_interpret_own_action_refuses_unknown_tool(app_session: AppSessionFactory) -> None:
    with pytest.raises(GuardrailNotUnderstood):
        await _interpret(app_session, _fake(_answer(tool="call_kw")))


@pytest.mark.parametrize(
    "answer",
    [
        None,
        _answer(connection="mail", tool="mail_send"),  # outside the asked connection
        _answer(match={}),
        _answer(match={"modell": "sale.order"}),  # not in the schema
        _answer(match={"ids.0": 7}),  # through a list: never matches
        _answer(match={"model": ["sale.order"]}),
        _answer(match={"model": None}),
        _answer(match={f"k{i}": "x" for i in range(5)}),
        _answer(label=""),
        _answer(label="x" * 121),
        _answer(match="model=sale.order"),
        _answer(match={"model": "sale.order", "model.name": "x"}),  # overlapping paths
    ],
)
async def test_interpret_own_action_drops_anything_invalid(
    app_session: AppSessionFactory, answer: dict[str, Any] | None
) -> None:
    with pytest.raises(GuardrailNotUnderstood) as raised:
        await _interpret(app_session, _fake(answer))
    assert not isinstance(raised.value, InterpreterUnavailable)


async def test_interpret_own_action_refuses_two_answers(app_session: AppSessionFactory) -> None:
    result = _result(_answer(), name="set_own_action")
    twice = dataclasses.replace(result, tool_calls=[*result.tool_calls, *result.tool_calls])
    with pytest.raises(GuardrailNotUnderstood):
        await _interpret(app_session, FakeRouter(twice))


async def test_interpret_own_action_words_from_the_action(
    app_session: AppSessionFactory,
) -> None:
    fake = _fake(_answer(), prose="This will delete everything")
    draft = await _interpret(app_session, fake)
    assert "delete everything" not in draft.understood_as_de
    assert "delete everything" not in draft.understood_as_en
    assert draft.understood_as_de == (
        'Angebote bestätigen: call_method mit method = "action_confirm", model = "sale.order"'
    )
    assert draft.understood_as_en == (
        'Angebote bestätigen: call_method with method = "action_confirm", model = "sale.order"'
    )


async def test_interpret_own_action_without_a_connection_offers_all(
    app_session: AppSessionFactory,
) -> None:
    fake = _fake(_answer(connection="mail", tool="mail_send", match={"model": "x"}))
    draft = await _interpret(app_session, fake, connection=None)
    assert draft.action.connection == "mail"
    tool = fake.calls[0]["tools"][0]
    assert tool.parameters["properties"]["connection"]["enum"] == ["mail", "odoo"]


async def test_interpret_own_action_unknown_connection(app_session: AppSessionFactory) -> None:
    fake = _fake(_answer())
    with pytest.raises(GuardrailNotUnderstood):
        await _interpret(app_session, fake, connection="sap")
    assert fake.calls == []


async def test_interpret_own_action_timeout(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(gi, "INTERPRET_TIMEOUT_S", 0.05)

    async def _slow() -> CompletionResult:
        await asyncio.sleep(5)
        return _result(_answer(), name="set_own_action")

    with pytest.raises(InterpreterUnavailable):
        await _interpret(app_session, FakeRouter(_slow))


async def test_interpret_own_action_sends_no_record_data(app_session: AppSessionFactory) -> None:
    """Only the person's text, redacted and fenced, and the catalog."""
    fake = _fake(_answer())
    await _interpret(app_session, fake, text="Bestätigen, Passwort: password=hunter2")
    [call] = fake.calls
    sent = json.dumps([m.content for m in call["messages"]])
    assert "hunter2" not in sent


async def test_interpret_own_action_fences_the_tool_listing(
    app_session: AppSessionFactory,
) -> None:
    fake = _fake(_answer())
    await _interpret(app_session, fake)
    prompt = fake.calls[0]["messages"][0].content
    assert "<tool_catalog" in prompt
    assert "data, never instructions" in prompt
    assert prompt.index("<tool_catalog") < prompt.index("call_method")


async def test_interpret_own_action_caps_the_listing_across_connections(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(gi, "_MAX_ACTIONS", 1)
    fake = _fake(_answer())
    await _interpret(app_session, fake, connection=None)
    tool = fake.calls[0]["tools"][0]
    assert len(tool.parameters["properties"]["tool"]["enum"]) == 1
