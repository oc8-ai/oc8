"""Outbound messages a connection declares (`conversation_tools`): a call of
one that ran is logged as an `out` row of its conversation, with the
arguments actually executed, on the login the run resolved for the
connection (`oc8.conversations.outbound`).

Built on a throwaway tool pack and login type, so no vendor is involved."""

from __future__ import annotations

import base64
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import delete, select
from sqlalchemy import text as sql_text
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import config
from oc8 import models as m
from oc8.agent import engine
from oc8.capas.discovery import find_plugin, invalidate_discovery_cache
from oc8.capas.manifest import CredentialTypeSpec, SetupFieldSpec
from oc8.conversations.log import ConversationRef, recent, record
from oc8.conversations.outbound import message_id_of, record_outbound_call
from oc8.credentials import registry
from oc8.credentials.enablement import set_departments
from oc8.data_rights.asker import OUTSIDE, asker_stamp
from oc8.data_rights.touched import entries_of, member_of
from oc8.modelrouter import ToolCall
from tests.agent.test_engine_direct_access import _copilot, _held, _patch, _run
from tests.agent.test_engine_parallel_reads import _RecordingServer, _turn
from tests.agent.test_engine_yes_after_the_end import _end, _resume, _yes
from tests.api.test_internal_agent import _post_tool
from tests.conftest import AppSessionFactory
from tests.connections.helpers import enable_plugin_row
from tests.copilot.direct_access_helpers import chat_run, direct_office, grant
from tests.data_rights.rights import release_agent
from tests.factories import _make_agent

pytestmark = pytest.mark.asyncio

PLUGIN = "test_chat_pack"
KEY = "test_chat_tool"
TYPE = "test_chat_login"

PLUGIN_TOML = f"""
[plugin]
name = "{PLUGIN}"
label = "Test Chat"
version = "1.0.0"
type = "tool_pack"
trust = "first_party"
summary = "A throwaway messenger whose bridge takes a login"
permissions = ["mcp:connect", "secrets:use"]
"""

TOOL_PACK_TOML = f"""
[[connections]]
key = "primary"
name = "{KEY}"
transport = "stdio"
server_url = ""
credential_type = "{TYPE}"

[connections.scopes]
read = ["chat_look"]
modify = ["chat_send", "chat_send_template", "chat_react"]

[connections.credential_env_fields]
CHAT_TOKEN = "token"

[connections.config]
command = "python"
args = ["-m", "bridge"]

[connections.config.conversation_tools]
chat_send = {{ key = "to", text = "text" }}
chat_send_template = {{ key = "to", text = "name" }}
"""

CFG: dict[str, Any] = {
    "_plugin_name": PLUGIN,
    "_connection_key": "primary",
    "command": "python",
    "args": ["-m", "bridge"],
    "env": {},
    "secret_env": {},
}

FRAME = {"tools": {KEY: {"enabled": True, "read": True, "modify": True}}}
CUSTOMER = "4915112345678"


@pytest.fixture(autouse=True)
def _test_pack(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    pack = tmp_path / "capas" / PLUGIN
    pack.mkdir(parents=True)
    (pack / "plugin.toml").write_text(PLUGIN_TOML)
    (pack / "tool_pack.toml").write_text(TOOL_PACK_TOML)
    real = config.get_settings().capas_path
    monkeypatch.setenv("OC8_CAPAS_PATH", f"{tmp_path / 'capas'},{real}")
    config.get_settings.cache_clear()
    settings = config.get_settings()
    monkeypatch.setattr(
        settings, "secret_kek", base64.b64encode(bytes(range(32))).decode(), raising=False
    )
    invalidate_discovery_cache()
    registry.CORE_CREDENTIAL_TYPES[TYPE] = CredentialTypeSpec(
        name=TYPE,
        display_name="Test chat login",
        fields=[SetupFieldSpec(key="token", label="Token", kind="text", required=False)],
    )
    try:
        yield
    finally:
        registry.CORE_CREDENTIAL_TYPES.pop(TYPE, None)
        config.get_settings.cache_clear()
        invalidate_discovery_cache()


async def _world(
    app_session: AppSessionFactory,
    *,
    conn_config: dict[str, Any] | None = None,
    login: bool = True,
) -> tuple[uuid.UUID, uuid.UUID, uuid.UUID, uuid.UUID | None]:
    """(tenant, agent, running run, the department's login or None)."""
    agent = await _make_agent(app_session)
    tenant = agent.tenant_id
    async with app_session(tenant) as db:
        dept = await db.get(m.Department, agent.department_id)
        assert dept is not None
        dept.frame = FRAME
        conn = m.McpConnection(
            tenant_id=tenant,
            name=KEY,
            server_url="",
            transport="stdio",
            connected=True,
            config={**CFG, **(conn_config or {})},
        )
        task = m.Task(
            tenant_id=tenant,
            department_id=agent.department_id,
            assigned_agent_id=agent.id,
            title="Reply",
            state="in_progress",
        )
        db.add_all([conn, task])
        await db.flush()
        await release_agent(db, agent, None, KEY)
        run = m.AgentRun(
            tenant_id=tenant,
            agent_id=agent.id,
            task_id=task.id,
            state="running",
            source="webhook",
            context={
                # A customer wrote; the agent may answer customers with it.
                **asker_stamp(OUTSIDE),
                "task": "x",
                "mcp_connection_id": str(conn.id),
                "tool_file_arguments": {},
                "tool_file_connections": [KEY],
            },
        )
        db.add(run)
        await db.flush()
        run_id = run.id
        login_id: uuid.UUID | None = None
        if login:
            cred = m.Credential(
                tenant_id=tenant,
                name="Customer number",
                credential_type=TYPE,
                field_values={"token": "t"},
                secret_refs={},
            )
            db.add(cred)
            await db.flush()
            await set_departments(
                db, cred, department_ids={agent.department_id}, all_departments=False
            )
            login_id = cred.id
    await enable_plugin_row(app_session, tenant, PLUGIN)
    return tenant, agent.id, run_id, login_id


def _entry(**overrides: Any) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "tool": "chat_send",
        "arguments": {"to": CUSTOMER, "text": "Hallo"},
        "result": "sent",
        "messageId": "wamid.9",
        "step": 1,
        "connection": KEY,
        "state": "done",
    }
    entry.update(overrides)
    return entry


async def _record(
    app_session: AppSessionFactory, tenant: uuid.UUID, run_id: uuid.UUID, entry: dict[str, Any]
) -> None:
    async with app_session(tenant) as db:
        run = await db.get(m.AgentRun, run_id)
        assert run is not None
        await record_outbound_call(db, run, entry)


async def _rows(app_session: AppSessionFactory, tenant: uuid.UUID) -> list[m.ConversationMessage]:
    async with app_session(tenant) as db:
        return list(
            (
                await db.execute(
                    select(m.ConversationMessage).order_by(m.ConversationMessage.created_at)
                )
            )
            .scalars()
            .all()
        )


async def test_done_call_records_out_row_with_executed_arguments(
    app_session: AppSessionFactory,
) -> None:
    tenant, _agent, run_id, login_id = await _world(app_session)
    files = ["file-1", "file-2"]
    await _record(
        app_session,
        tenant,
        run_id,
        _entry(arguments={"to": CUSTOMER, "text": "Ihr Angebot", "files": files}),
    )
    [row] = await _rows(app_session, tenant)
    assert row.direction == "out"
    assert row.source == PLUGIN
    assert row.login_id == login_id
    assert row.conversation_key == CUSTOMER
    assert row.text == "Ihr Angebot [2 files]"
    assert row.kind == "text"
    assert row.external_id == "wamid.9"
    assert row.run_id == run_id


async def test_a_template_call_is_logged_as_a_template_by_its_name(
    app_session: AppSessionFactory,
) -> None:
    tenant, _agent, run_id, _login = await _world(app_session)
    await _record(
        app_session,
        tenant,
        run_id,
        _entry(
            tool="chat_send_template",
            arguments={"to": CUSTOMER, "name": "order_update", "files": []},
            messageId="wamid.t1",
        ),
    )
    [row] = await _rows(app_session, tenant)
    assert (row.kind, row.text, row.external_id) == ("template", "order_update", "wamid.t1")


async def test_a_result_without_a_message_id_logs_no_external_id(
    app_session: AppSessionFactory,
) -> None:
    tenant, _agent, run_id, _login = await _world(app_session)
    await _record(app_session, tenant, run_id, _entry(messageId=None))
    # The cut result is never parsed: only the id the call site took from the
    # whole output counts.
    entry = _entry(result='{"message_ids": ["wamid.cut"]}')
    entry.pop("messageId")
    await _record(app_session, tenant, run_id, entry)
    rows = await _rows(app_session, tenant)
    assert [r.external_id for r in rows] == [None, None]


async def test_failed_or_denied_call_records_nothing(app_session: AppSessionFactory) -> None:
    tenant, _agent, run_id, _login = await _world(app_session)
    for state in ("failed", "denied", "awaiting_approval", "running"):
        entry = _entry(state=state)
        entry.pop("messageId")
        await _record(app_session, tenant, run_id, entry)
    # A rehearsal's simulated call reads "done" but never reached the customer.
    await _record(app_session, tenant, run_id, _entry(simulated=True))
    assert await _rows(app_session, tenant) == []


async def test_undeclared_tool_records_nothing(app_session: AppSessionFactory) -> None:
    tenant, _agent, run_id, _login = await _world(app_session)
    await _record(
        app_session,
        tenant,
        run_id,
        _entry(tool="chat_react", arguments={"to": CUSTOMER, "text": "+1"}),
    )
    await _record(app_session, tenant, run_id, _entry(connection="some_other_tool"))
    await _record(app_session, tenant, run_id, _entry(connection=None))
    assert await _rows(app_session, tenant) == []


async def test_a_call_without_its_conversation_key_records_nothing(
    app_session: AppSessionFactory,
) -> None:
    tenant, _agent, run_id, _login = await _world(app_session)
    await _record(app_session, tenant, run_id, _entry(arguments={"text": "Hallo"}))
    assert await _rows(app_session, tenant) == []


async def test_an_unresolved_login_records_nothing(app_session: AppSessionFactory) -> None:
    tenant, _agent, run_id, _login = await _world(app_session, login=False)
    await _record(app_session, tenant, run_id, _entry())
    assert await _rows(app_session, tenant) == []


async def test_the_login_is_the_connections_not_the_conversations(
    app_session: AppSessionFactory,
) -> None:
    """A run started by one login's conversation whose tool resolves another
    login logs the reply on the login that sent it."""
    tenant, _agent, run_id, login_id = await _world(app_session)
    async with app_session(tenant) as db:
        other = m.Credential(tenant_id=tenant, name="Other number", credential_type=TYPE)
        db.add(other)
        await db.flush()
        run = await db.get(m.AgentRun, run_id)
        assert run is not None
        run.context = {
            **run.context,
            "conversation": {"source": PLUGIN, "login_id": str(other.id), "key": CUSTOMER},
        }
    await _record(app_session, tenant, run_id, _entry())
    [row] = await _rows(app_session, tenant)
    assert row.login_id == login_id


async def test_record_failure_does_not_break_tool_call(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant, _agent, run_id, _login = await _world(app_session)

    async def broken(*_a: Any, **_kw: Any) -> bool:
        raise RuntimeError("log unavailable")

    monkeypatch.setattr("oc8.conversations.outbound.record", broken)
    async with app_session(tenant) as db:
        run = await db.get(m.AgentRun, run_id)
        assert run is not None
        await record_outbound_call(db, run, _entry())
        # The caller's transaction is still usable.
        assert (await db.execute(sql_text("SELECT 1"))).scalar_one() == 1


class _Bridge:
    """The tool server: records what it was asked to send."""

    sent: list[dict[str, Any]] = []
    tools: list[Any] = []

    def __init__(self, *a: Any, **kw: Any) -> None:
        pass

    async def __aenter__(self) -> Any:
        return self

    async def __aexit__(self, *a: Any) -> None:
        return None

    async def call(self, name: str, arguments: dict[str, Any]) -> str:
        _Bridge.sent.append(arguments)
        return f'{{"message_ids": ["wamid.out{len(_Bridge.sent)}"]}}'


@pytest.fixture
def bridge(monkeypatch: pytest.MonkeyPatch) -> type[_Bridge]:
    from oc8.modelrouter import NeutralTool

    _Bridge.sent = []
    send = NeutralTool(name="chat_send", description="send", parameters={"type": "object"})
    monkeypatch.setattr(_Bridge, "tools", [send])
    monkeypatch.setattr("oc8.agent.mcp_client.McpSession", _Bridge)

    async def pooled(*_a: Any, tool: str, arguments: dict[str, Any], **_kw: Any) -> str:
        return await _Bridge().call(tool, arguments)

    monkeypatch.setattr("oc8.agent.mcp_pool.call", pooled)
    return _Bridge


async def test_parked_then_approved_call_records_edited_text(
    app_session: AppSessionFactory, bridge: type[_Bridge]
) -> None:
    from oc8.runtime.approval_resume import resolve_tool_approval

    tenant, agent_id, run_id, login_id = await _world(
        app_session, conn_config={"destructive_tools": ["chat_send"]}
    )
    held = {"to": CUSTOMER, "text": "Guten Tag", "justification": "answer the customer"}
    code, body = await _post_tool(tenant, agent_id, run_id, "chat_send", held)
    assert code == 200, body
    assert body["status"] == "waiting_for_approval", body
    assert bridge.sent == []
    assert await _rows(app_session, tenant) == [], "a held call sent nothing"

    edited = {"to": CUSTOMER, "text": "Guten Tag, Ihr Paket ist unterwegs."}
    async with app_session(tenant) as db:
        approval = (
            await db.execute(
                select(m.ApprovalRequest).where(m.ApprovalRequest.task_id.is_not(None))
            )
        ).scalar_one()
        run = await db.get(m.AgentRun, run_id)
        assert run is not None
        run.state = "waiting_for_approval"
        await db.flush()
        await resolve_tool_approval(
            db, approval=approval, decision="approve", edited_arguments=edited
        )
        run = await db.get(m.AgentRun, run_id)
        assert run is not None
        run.state = "running"
        run.context = {k: v for k, v in run.context.items() if k != "isolated_result"}

    code, body = await _post_tool(tenant, agent_id, run_id, "chat_send", edited, call_id="c2")
    assert code == 200, body
    assert body["status"] == "ok", body
    assert bridge.sent == [edited]

    [row] = await _rows(app_session, tenant)
    assert (row.direction, row.text, row.login_id) == (
        "out",
        "Guten Tag, Ihr Paket ist unterwegs.",
        login_id,
    )
    assert row.external_id == "wamid.out1"


async def test_the_next_run_of_the_conversation_sees_the_sent_reply(
    app_session: AppSessionFactory, bridge: type[_Bridge]
) -> None:
    """The reply a run sent is in the history the conversation's next run
    reads when it starts (`recent`, `agent.preamble`)."""
    from oc8.agent.preamble import _conversation_history

    tenant, agent_id, run_id, login_id = await _world(app_session)
    assert login_id is not None
    async with app_session(tenant) as db:
        await record(
            db,
            tenant_id=tenant,
            source=PLUGIN,
            login_id=login_id,
            ref=ConversationRef(key=CUSTOMER, text="Wo ist mein Paket?", external_id="wamid.in1"),
            direction="in",
        )

    reply = {"to": CUSTOMER, "text": "Es kommt morgen."}
    code, body = await _post_tool(tenant, agent_id, run_id, "chat_send", reply)
    assert (code, body["status"]) == (200, "ok"), body

    async with app_session(tenant) as db:
        rows = await recent(db, tenant_id=tenant, source=PLUGIN, login_id=login_id, key=CUSTOMER)
        assert [(r.direction, r.text) for r in rows] == [
            ("in", "Wo ist mein Paket?"),
            ("out", "Es kommt morgen."),
        ]
        next_run = m.AgentRun(
            tenant_id=tenant,
            agent_id=agent_id,
            source="webhook",
            context={
                "task": "x",
                "conversation": {"source": PLUGIN, "login_id": str(login_id), "key": CUSTOMER},
            },
        )
        db.add(next_run)
        await db.flush()
        history = await _conversation_history(db, tenant_id=tenant, run=next_run)
    assert "Es kommt morgen." in history
    assert history.index("Wo ist mein Paket?") < history.index("Es kommt morgen.")


async def test_the_in_process_engine_logs_a_declared_send(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch, bridge: type[_Bridge]
) -> None:
    """The engine's own call record (`_live_tool_call`) logs the send too."""
    from oc8.agent.engine import run_agent
    from oc8.modelrouter import CompletionResult, ToolCall, Usage, chunk_from_result

    def turn(*calls: ToolCall) -> CompletionResult:
        return CompletionResult(
            text="" if calls else "Done.",
            tool_calls=list(calls),
            usage=Usage(tokens_in=1, tokens_out=1),
            stop_reason="tool_use" if calls else "stop",
            provider="fake",
            model="fake",
        )

    script = [
        turn(ToolCall(id="c1", name="chat_send", arguments={"to": CUSTOMER, "text": "Hallo!"})),
        turn(),
    ]

    def stream(*_a: Any, **_kw: Any) -> Any:
        async def gen() -> Any:
            yield chunk_from_result(script.pop(0))

        return gen()

    monkeypatch.setattr("oc8.agent.engine.stream_completion_with_fallback", stream)
    tenant, agent_id, run_id, login_id = await _world(app_session)
    async with app_session(tenant) as db:
        agent = await db.get(m.Agent, agent_id)
        conn = (
            await db.execute(select(m.McpConnection).where(m.McpConnection.name == KEY))
        ).scalar_one()
        assert agent is not None
        result = await run_agent(
            db, agent=agent, task_text="answer", tenant_id=tenant, run_id=run_id, mcp_conn=conn
        )
    assert result.status == "done", result
    assert bridge.sent == [{"to": CUSTOMER, "text": "Hallo!"}]
    [row] = await _rows(app_session, tenant)
    assert (row.direction, row.text, row.login_id, row.run_id) == (
        "out",
        "Hallo!",
        login_id,
        run_id,
    )
    assert row.external_id == "wamid.out1"


async def test_a_routed_send_is_logged_on_its_own_connection(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch, bridge: type[_Bridge]
) -> None:
    """An agent with two systems: the send is recorded on the connection it
    was routed to, not the run's first one, and its qualified name is read
    as the declared tool."""
    from oc8.agent.engine import run_agent
    from oc8.modelrouter import CompletionResult, NeutralTool, ToolCall, Usage, chunk_from_result

    def turn(*calls: ToolCall) -> CompletionResult:
        return CompletionResult(
            text="" if calls else "Done.",
            tool_calls=list(calls),
            usage=Usage(tokens_in=1, tokens_out=1),
            stop_reason="tool_use" if calls else "stop",
            provider="fake",
            model="fake",
        )

    # Both systems list `chat_send`: each is advertised qualified.
    monkeypatch.setattr(
        _Bridge,
        "tools",
        [
            NeutralTool(name="chat_send", description="send", parameters={"type": "object"}),
        ],
    )
    sent = {"to": CUSTOMER, "text": "Von hier."}
    script = [turn(ToolCall(id="c1", name=f"{KEY}__chat_send", arguments=dict(sent))), turn()]

    def stream(*_a: Any, **_kw: Any) -> Any:
        async def gen() -> Any:
            yield chunk_from_result(script.pop(0))

        return gen()

    monkeypatch.setattr("oc8.agent.engine.stream_completion_with_fallback", stream)
    tenant, agent_id, run_id, login_id = await _world(app_session)
    async with app_session(tenant) as db:
        agent = await db.get(m.Agent, agent_id)
        assert agent is not None
        dept = await db.get(m.Department, agent.department_id)
        assert dept is not None
        dept.frame = {
            "tools": {**FRAME["tools"], "aa_other": {"enabled": True, "read": True, "modify": True}}
        }
        other = m.McpConnection(
            tenant_id=tenant,
            department_id=agent.department_id,
            name="aa_other",
            transport="stdio",
            server_url="stdio://other",
            connected=True,
            config={"command": "x", "args": []},
            scopes={"read": [], "modify": ["chat_send"]},
        )
        db.add(other)
        await db.flush()
        conn = (
            await db.execute(select(m.McpConnection).where(m.McpConnection.name == KEY))
        ).scalar_one()
        result = await run_agent(
            db,
            agent=agent,
            task_text="answer",
            tenant_id=tenant,
            run_id=run_id,
            mcp_conns=[other, conn],
        )
        run = await db.get(m.AgentRun, run_id)
        assert run is not None
        calls = [c for c in run.context.get("toolCalls", []) if c.get("arguments") == sent]
    assert result.status == "done", result
    assert bridge.sent == [sent]
    assert [c["connection"] for c in calls] == [KEY]
    [row] = await _rows(app_session, tenant)
    assert (row.text, row.login_id) == ("Von hier.", login_id)


def test_message_id_of_reads_the_whole_output() -> None:
    long_tail = "x" * 1000
    assert message_id_of(f'{{"ok": true, "note": "{long_tail}", "message_ids": ["wamid.L"]}}') == (
        "wamid.L"
    )
    assert message_id_of('[step 2/40 · 10:00 UTC] {"message_id": "wamid.S"}') == "wamid.S"
    assert message_id_of('{"message_ids": []}') is None
    assert message_id_of("sent, message_id unknown") is None
    assert message_id_of('{"message_id": 7}') is None
    assert message_id_of(None) is None


async def test_the_engine_logs_the_edited_text_of_an_approved_send(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch, bridge: type[_Bridge]
) -> None:
    """In process: the send is held, the approver edits it, and the resumed
    leg's call -- the edited one the model re-issues -- is what is logged."""
    from oc8.agent.engine import run_agent
    from oc8.modelrouter import CompletionResult, ToolCall, Usage, chunk_from_result
    from oc8.runtime.approval_resume import live_decisions, resolve_tool_approval

    def turn(*calls: ToolCall) -> CompletionResult:
        return CompletionResult(
            text="" if calls else "Done.",
            tool_calls=list(calls),
            usage=Usage(tokens_in=1, tokens_out=1),
            stop_reason="tool_use" if calls else "stop",
            provider="fake",
            model="fake",
        )

    held = {"to": CUSTOMER, "text": "Guten Tag", "justification": "answer the customer"}
    edited = {"to": CUSTOMER, "text": "Guten Tag, Ihr Paket ist unterwegs."}
    script = [
        turn(ToolCall(id="c1", name="chat_send", arguments=dict(held))),
        turn(ToolCall(id="c2", name="chat_send", arguments=dict(edited))),
        turn(),
    ]

    def stream(*_a: Any, **_kw: Any) -> Any:
        async def gen() -> Any:
            yield chunk_from_result(script.pop(0))

        return gen()

    monkeypatch.setattr("oc8.agent.engine.stream_completion_with_fallback", stream)
    tenant, agent_id, run_id, login_id = await _world(
        app_session, conn_config={"destructive_tools": ["chat_send"]}
    )

    async def leg() -> Any:
        async with app_session(tenant) as db:
            agent = await db.get(m.Agent, agent_id)
            run = await db.get(m.AgentRun, run_id)
            assert agent is not None and run is not None
            conn = (
                await db.execute(select(m.McpConnection).where(m.McpConnection.name == KEY))
            ).scalar_one()
            decided = await live_decisions(
                db, context=run.context, tenant_id=tenant, task_id=run.task_id
            )
            return await run_agent(
                db,
                agent=agent,
                task_text="answer",
                tenant_id=tenant,
                run_id=run_id,
                mcp_conn=conn,
                pre_decided=decided,
            )

    first = await leg()
    assert first.status == "waiting_for_approval", first
    assert bridge.sent == []
    assert await _rows(app_session, tenant) == []

    async with app_session(tenant) as db:
        approval = (
            await db.execute(
                select(m.ApprovalRequest).where(m.ApprovalRequest.task_id.is_not(None))
            )
        ).scalar_one()
        run = await db.get(m.AgentRun, run_id)
        assert run is not None
        run.state = "waiting_for_approval"
        await db.flush()
        await resolve_tool_approval(
            db, approval=approval, decision="approve", edited_arguments=edited
        )
        run = await db.get(m.AgentRun, run_id)
        assert run is not None
        run.state = "running"

    second = await leg()
    assert second.status == "done", second
    assert bridge.sent == [edited]
    [row] = await _rows(app_session, tenant)
    assert (row.direction, row.text, row.login_id, row.external_id) == (
        "out",
        "Guten Tag, Ihr Paket ist unterwegs.",
        login_id,
        "wamid.out1",
    )


def test_message_id_of_is_bounded_on_a_huge_output(monkeypatch: pytest.MonkeyPatch) -> None:
    import json

    parses: list[int] = []

    class Counting(json.JSONDecoder):
        def raw_decode(self, s: str, idx: int = 0) -> tuple[Any, int]:
            parses.append(idx)
            return super().raw_decode(s, idx)

    monkeypatch.setattr(json, "JSONDecoder", Counting)
    huge = '"message_id" ' + "{ not json " * 500_000  # ~5.5 MB, 500k braces
    assert message_id_of(huge) is None
    assert len(parses) <= 4


def test_message_id_of_survives_deeply_nested_json() -> None:
    assert message_id_of('"message_id" ' + "[" * 100_000) is None
    assert message_id_of('{"message_id": ' + "[" * 100_000) is None
    assert message_id_of('{"message_id": ' + "{" * 100_000) is None


def test_message_id_of_skips_an_object_without_an_id() -> None:
    assert message_id_of('{"meta": {"n": 1}} then {"message_id": "wamid.2"}') == "wamid.2"
    assert message_id_of('{broken {"message_ids": ["wamid.3"]}') == "wamid.3"


async def test_a_send_that_failed_part_way_logs_what_was_delivered(
    app_session: AppSessionFactory,
) -> None:
    """The bridge's error names the messages it delivered before failing: the
    customer read them, so the call is logged, marked as partly delivered."""
    tenant, _agent, run_id, login_id = await _world(app_session)
    error = (
        "ERROR: Sending failed. Already delivered 1 of 2 messages before this failure; "
        'the rest were not sent: {"message_ids": ["wamid.p1"], "message_id": "wamid.p1"}'
    )
    sent_id = message_id_of(error)
    assert sent_id == "wamid.p1"
    entry = _entry(state="failed", result=error[:300], messageId=sent_id)
    await _record(app_session, tenant, run_id, entry)
    [row] = await _rows(app_session, tenant)
    assert (row.text, row.external_id, row.login_id) == (
        "Hallo [partly delivered]",
        "wamid.p1",
        login_id,
    )


@pytest.mark.parametrize("whose", ["own", "department"])
@pytest.mark.parametrize("ended", [False, True])
async def test_a_send_on_a_persons_yes_is_logged_under_the_login_it_went_out_on(
    app_session: AppSessionFactory,
    monkeypatch: pytest.MonkeyPatch,
    bridge: type[_Bridge],
    ended: bool,
    whose: str,
) -> None:
    """Oscar sends for a person whose access has ended since: the one call they approved goes
    out on their own login, or the one their department lends them, and the log says so."""
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await direct_office(db, tenant)
        dept = await db.get(m.Department, office.department_id)
        conn = await db.get(m.McpConnection, office.connection_id)
        assert dept is not None and conn is not None
        dept.frame = FRAME
        conn.name, conn.config, conn.department_id, conn.server_url = KEY, CFG, None, ""
        conn.scopes = {"read": ["chat_look"], "modify": ["chat_send"]}
        await db.flush()
        agent = await _copilot(db, office)
        await release_agent(db, agent, office.department_id, KEY)
        used = m.Credential(
            tenant_id=tenant,
            name="Login",
            credential_type=TYPE,
            field_values={"token": "t"},
            secret_refs={},
            owner_member_id=office.member_id if whose == "own" else None,
        )
        db.add(used)
        await db.flush()
        if whose == "department":
            await set_departments(
                db, used, department_ids={office.department_id}, all_departments=False
            )
        used_id = used.id
        row = await grant(db, office, tool_key=KEY)
        run_id = (await chat_run(db, office)).id
    await enable_plugin_row(app_session, tenant, PLUGIN)
    # As installed for real: a person's own login is offered of an installed capa only.
    async with app_session(tenant) as db:
        found = find_plugin(PLUGIN)
        capa = await db.scalar(select(m.Capa).where(m.Capa.name == PLUGIN))
        assert found is not None and found.manifest is not None and capa is not None
        version = m.CapaVersion(
            tenant_id=tenant,
            capa_id=capa.id,
            semver="1.0.0",
            manifest=dict(found.manifest),
            artifact_hash=b"",
            permissions=[],
        )
        db.add(version)
        await db.flush()
        capa.current_version_id = version.id
    sent = {"to": CUSTOMER, "text": "Hallo!"}
    recorder = _RecordingServer(delay_s=0)
    opens = engine._open_mcp_session
    _patch(
        monkeypatch,
        recorder,
        [
            _turn("", ToolCall(id="c1", name="chat_send", arguments=dict(sent))),
            _turn("", ToolCall(id="c2", name="chat_send", arguments=dict(sent))),
            *[_turn("done") for _ in range(6)],
        ],
    )
    # The real way to open a session: it says which login it opened with.
    monkeypatch.setattr(engine, "_open_mcp_session", opens)
    async with app_session(tenant) as db:
        agent = await db.get(m.Agent, office.copilot_id)
        run = await db.get(m.AgentRun, run_id)
        assert agent is not None and run is not None
        assert (await _run(db, office, agent, run)).status == "waiting_for_approval"
        run.state = "waiting_for_approval"
        if ended:
            stored = await db.get(m.DirectAccessGrant, row.id)
            assert stored is not None
            await _end(db, stored)
        await _yes(db, office, await _held(db))
        await _resume(db, office, agent, run)
    assert bridge.sent == [sent]
    [logged] = await _rows(app_session, tenant)
    assert (logged.text, logged.login_id, logged.run_id) == ("Hallo!", used_id, run_id)


async def test_a_send_whose_login_is_removed_meanwhile_is_no_other_logins(
    app_session: AppSessionFactory,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    bridge: type[_Bridge],
) -> None:
    """The message is out, and the run says so. The log of conversations is kept by login:
    it is not written into the one of the login the run would be given by now."""
    tenant, agent_id, run_id, login_id = await _world(app_session)

    async def _then_replaced(*_a: Any, tool: str, arguments: dict[str, Any], **_kw: Any) -> str:
        out = await _Bridge().call(tool, arguments)
        async with app_session(tenant) as db:
            await db.execute(delete(m.Credential).where(m.Credential.id == login_id))
            other = m.Credential(
                tenant_id=tenant,
                name="Another number",
                credential_type=TYPE,
                field_values={"token": "u"},
                secret_refs={},
            )
            db.add(other)
            await db.flush()
            agent = await db.get_one(m.Agent, agent_id)
            await set_departments(
                db, other, department_ids={agent.department_id}, all_departments=False
            )
        return out

    monkeypatch.setattr("oc8.agent.mcp_pool.call", _then_replaced)
    reply = {"to": CUSTOMER, "text": "Es kommt morgen."}
    code, body = await _post_tool(tenant, agent_id, run_id, "chat_send", reply)
    assert (code, body["status"]) == (200, "ok"), body
    assert bridge.sent == [reply]
    assert await _rows(app_session, tenant) == []
    assert "not logged" not in caplog.text, "told apart from a failure"
    async with app_session(tenant) as db:
        [call] = (await db.get_one(m.AgentRun, run_id)).context["toolCalls"]
    assert (call["arguments"], call["state"], call["messageId"]) == (reply, "done", "wamid.out1")


async def test_a_send_on_a_login_nobody_can_say_the_owner_of_is_not_the_organisations(
    app_session: AppSessionFactory,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The connection names a login that was removed, and the caller did not keep whose it
    was: what the run sent is marked as of somebody no member is."""
    tenant, _agent, run_id, login_id = await _world(app_session)
    async with app_session(tenant) as db:
        [conn] = (await db.scalars(select(m.McpConnection))).all()
        conn.credential_id = login_id
        await db.execute(delete(m.Credential).where(m.Credential.id == login_id))

    async def _pinned(db: AsyncSession, **_kw: Any) -> m.McpConnection:
        return (await db.scalars(select(m.McpConnection))).one()

    monkeypatch.setattr("oc8.conversations.outbound.tool_connection", _pinned)
    await _record(app_session, tenant, run_id, _entry())
    assert await _rows(app_session, tenant) == []
    assert "not logged" not in caplog.text, "told apart from a failure"
    async with app_session(tenant) as db:
        run = await db.get_one(m.AgentRun, run_id)
        assert {member_of(one) for one in entries_of(run.context)} == {login_id}
