"""Dead connections, skill scope, and one resource body."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from tests.guardrails.runtime_helpers import guardrails_for

from oc8.agent.control_tools import _execute_find_tools
from oc8.agent.harness.caps import ModelCaps, caps_for_active_skills
from oc8.agent.harness.stages.b_authorize import authorize
from oc8.agent.harness.state import HarnessState
from oc8.agent.mcp_client import McpSession
from oc8.agent.offering import (
    notice_for_find,
    pin_skill_tools,
    resource_sentence,
    unavailable_sentence,
)
from oc8.authz.pdp import Effect, ToolPolicy
from oc8.modelrouter import ToolCall


def test_unavailable_sentence_names_the_connection_and_drops_the_stack() -> None:
    sentence = unavailable_sentence("jira", "connection refused\n  at socket")
    assert sentence.startswith("Connection jira is connected but offered no tools:")
    assert "connection refused at socket" in sentence
    assert "Do not reach it through the shell." in sentence


def test_a_connection_without_a_usable_login_does_not_claim_the_task_needs_it() -> None:
    """E2E F11: an inherited connection nobody had signed in to told the model
    "this task needs <it>", and the model gave up on sending a mail it could
    have sent with another connection's tools."""
    sentence = unavailable_sentence(
        "suite",
        "connection_required: this task needs a Suite account, which is not connected. Connect it.",
    )
    assert "connected but offered no tools" not in sentence
    assert "this task needs" not in sentence
    assert sentence.startswith("Connection suite is not available in this run")
    assert "not connected" in sentence
    assert "use your other tools" in sentence


def test_find_tools_repeats_the_dead_connection_when_the_query_names_it() -> None:
    state = HarnessState(
        unavailable_connections=[{"name": "jira", "reason": "connection refused"}]
    )
    outcome = _execute_find_tools(
        ToolCall(id="1", name="find_tools", arguments={"query": "jira issues"}),
        state,
    )
    assert "Connection jira is connected but offered no tools" in outcome.output
    assert "connection refused" in outcome.output
    assert "No deferred tools" not in outcome.output


def test_find_tools_stays_quiet_about_a_connection_the_query_does_not_name() -> None:
    notice = notice_for_find(
        [{"name": "jira", "reason": "connection refused"}],
        "odoo quotations",
        None,
    )
    assert notice is None


def test_resource_sentence_lists_names_and_not_a_body() -> None:
    sentence = resource_sentence(
        [
            {
                "connection": "odoo",
                "name": "chart-of-accounts",
                "uri": "odoo://chart",
                "description": "The chart",
            }
        ]
    )
    assert "chart-of-accounts" in sentence
    assert "read_resource" in sentence
    assert "body of the chart" not in sentence


def test_pin_skill_tools_keeps_existing_pins() -> None:
    assert pin_skill_tools(["search_archive"], ["create_quotation", "search_archive"]) == [
        "search_archive",
        "create_quotation",
    ]


def test_code_mode_follows_the_active_skill_only() -> None:
    on = SimpleNamespace(definition=SimpleNamespace(code_mode=True))
    off = SimpleNamespace(definition=SimpleNamespace(code_mode=False))
    assert caps_for_active_skills(ModelCaps(), [off]).code_mode is False
    assert caps_for_active_skills(ModelCaps(), [on]).code_mode is True
    assert caps_for_active_skills(ModelCaps(code_mode=True), [off]).code_mode is True


@pytest.mark.asyncio
async def test_read_resource_returns_that_one_body() -> None:
    class _Server:
        async def read_resource(self, uri: str) -> SimpleNamespace:
            assert uri == "odoo://chart"
            return SimpleNamespace(contents=[SimpleNamespace(text="the chart itself")])

    session = McpSession("python3", ["-c", "pass"])
    session._session = _Server()  # type: ignore[assignment]
    assert await session.read_resource("odoo://chart") == "the chart itself"


_PLAIN_AGENT = SimpleNamespace(is_tenant_assistant=False)


def test_read_resource_needs_a_uri_and_the_connections_read_right() -> None:
    missing = authorize(
        _PLAIN_AGENT,  # type: ignore[arg-type]
        ToolCall(id="1", name="read_resource", arguments={"connection": "odoo"}),
        frame={},
        guardrails=guardrails_for({}),
        tier="write",
        input_schema=None,
        connection_key=None,
        tool_scopes=None,
        narrowing={},
        is_team_lead=False,
    )
    assert missing.effect is Effect.DENY

    allowed = authorize(
        _PLAIN_AGENT,  # type: ignore[arg-type]
        ToolCall(
            id="2",
            name="read_resource",
            arguments={"connection": "odoo", "uri": "odoo://chart"},
        ),
        frame={},
        guardrails=guardrails_for({"odoo": ToolPolicy(enabled=True, read=True)}),
        tier="write",
        input_schema=None,
        connection_key=None,
        tool_scopes=None,
        narrowing={},
        is_team_lead=False,
    )
    assert allowed.effect is Effect.ALLOW


def test_a_connection_that_must_be_reconnected_keeps_its_remedy() -> None:
    """Review of F11: only "not connected" is rewritten. A reason that names
    what someone must do (reconnect, complete the login, confirm a schedule)
    is the one thing that tells the model what to tell the user."""
    reason = (
        "connection_required: the person's Suite account must be connected again. "
        "Tell the user to reconnect it under Connections."
    )
    sentence = unavailable_sentence("suite", reason)
    assert "must be connected again" in sentence
    assert "reconnect it under Connections" in sentence
    assert "is not available in this run: it is not connected" not in sentence
