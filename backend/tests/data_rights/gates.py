"""One tool call through each of the three real gates, against a bridge that
records what reaches it."""

from __future__ import annotations

import re
import uuid
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

import pytest
from asgi_lifespan import LifespanManager
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.agent import mcp_pool, mcp_warm
from oc8.agent.control_tools import CONTROL_TOOL_NAMES, _create_delegation
from oc8.agent.engine import run_agent
from oc8.agent.harness.calls import call_sig
from oc8.agent.tool_idempotency import record_invocation
from oc8.agent.tool_routing import build_routes, qualified
from oc8.auth import get_identity_provider
from oc8.connections.tool_connection import note_connected
from oc8.data_rights.decide import SessionLogin, open_login
from oc8.main import create_app
from oc8.modelrouter import (
    CompletionResult,
    NeutralTool,
    ToolCall,
    Usage,
    chunk_from_result,
)
from oc8.runtime.approval_resume import Decisions
from tests.connections.helpers import api, credential_row, enable_plugin_row, headers
from tests.data_rights.rights import World, custom, odoo

GATES = ["engine", "gateway", "internal_agent"]
TOOLS = [
    "search_records",
    "get_record",
    "create_record",
    "update_record",
    "create_records",
    "update_records",
    "list_record_attachments",
    "list_models",
    "post_message",
    "get_current_context",
]
#: Calls the shipped mapping can place.
READ_INVOICES = {"model": "account.move", "fields": ["name", "amount_total"]}
READ_CONTACTS = {"model": "res.partner", "fields": ["name"]}
WRITE_INVOICE = {"model": "account.move", "values": {"ref": "A-1"}}


@dataclass
class Bridge:
    """The far system: every call and resource read that reached it, in order."""

    calls: list[tuple[str, dict[str, Any]]] = field(default_factory=list)
    #: The login each call ran on.
    logins: list[uuid.UUID | None] = field(default_factory=list)
    #: The system each call went to: the last argument its server starts with.
    systems: list[str] = field(default_factory=list)
    answer: str = '{"records": [{"id": 1, "name": "INV-1"}]}'

    async def call(self, name: str, arguments: dict[str, Any]) -> str:
        self.calls.append((name, dict(arguments)))
        return self.answer


@dataclass
class Result:
    text: str
    approvals: int
    context: dict[str, Any]


def _started_with(args: Sequence[str]) -> str:
    return args[-1] if args else ""


def _plain(text: str) -> str:
    """Without the step stamp a runtime puts before a result."""
    return re.sub(r"^\[step [^]]*\] ERROR from oc8 \(\w+\):", "ERROR:", text)


class Gate:
    def __init__(self, kind: str, world: World, monkeypatch: pytest.MonkeyPatch) -> None:
        self.kind = kind
        self.world = world
        self.bridge = Bridge()
        self.monkeypatch = monkeypatch
        #: What the engine's sessions list.
        self.tools = TOOLS
        #: Systems the engine opens next to the one under test.
        self.also: list[m.McpConnection] = []
        #: The run has no system: neither those nor the one under test.
        self.without_systems = False
        #: The session of the engine's leg.
        self.leg: AsyncSession | None = None
        #: The messages the engine's model was sent last.
        self.sent: list[str] = []
        #: The login of each session the engine's leg opened, in order.
        self.opened: list[uuid.UUID | None] = []
        self._patch(monkeypatch)

    def _patch(self, monkeypatch: pytest.MonkeyPatch) -> None:
        bridge = self.bridge
        opened = self.opened
        gate = self

        async def session_login(
            db: AsyncSession, conn: m.McpConnection, login: uuid.UUID | None
        ) -> SessionLogin:
            opened.append(login)
            return await open_login(db, conn, login)

        class Session:
            def __init__(self, *a: Any, **_kw: Any) -> None:
                self.system = _started_with(a[1] if len(a) > 1 else [])
                self.tools = [
                    NeutralTool(name=n, description=n, parameters={"type": "object"})
                    for n in gate.tools
                ]

            async def __aenter__(self) -> Session:
                return self

            async def __aexit__(self, *_exc: Any) -> None:
                return None

            async def call(self, name: str, arguments: dict[str, Any]) -> str:
                bridge.logins.append(opened[0])
                bridge.systems.append(self.system)
                return await bridge.call(name, arguments)

        async def pooled(
            _conn: uuid.UUID,
            *,
            tool: str,
            arguments: dict[str, Any],
            identity: mcp_pool.SessionIdentity,
            args: Sequence[str] = (),
            **_: Any,
        ) -> str:
            bridge.systems.append(_started_with(args))
            bridge.logins.append(identity.login)
            return await bridge.call(tool, arguments)

        async def resource(_conn: uuid.UUID, *, uri: str, **_: Any) -> str:
            return await bridge.call("read_resource", {"uri": uri})

        async def no_env(*_a: Any, **_kw: Any) -> dict[str, str]:
            return {}

        monkeypatch.setattr("oc8.agent.mcp_client.McpSession", Session)
        monkeypatch.setattr("oc8.agent.engine.open_login", session_login)
        monkeypatch.setattr(mcp_pool, "call", pooled)
        monkeypatch.setattr(mcp_pool, "read_resource", resource)
        # The secret store is not what these tests are about.
        monkeypatch.setattr("oc8.connections.runtime_env.resolve_mcp_env", no_env)

    async def office(
        self,
        *,
        frame: dict[str, Any] | None = None,
        conn: m.McpConnection | None = None,
        definition: dict[str, Any] | None = None,
        **agent_fields: Any,
    ) -> None:
        """Nora in Sales on the organisation's login, and Anna of the same team
        asking her in a web chat."""
        w = self.world
        if conn is None:
            conn = odoo(w.tenant)
            await enable_plugin_row(w.app_session, w.tenant, "odoo_mcp")
        conn.connected = True
        policy = {"enabled": True, "read": True, "modify": True, **(frame or {})}
        self.team = await w.team(frame={"tools": {conn.name: policy}})
        if conn.name != "odoo":
            conn.department_id = self.team
        self.conn = await w.system(conn)
        if conn.name == "odoo":
            self.org_login = await credential_row(w.app_session, w.tenant, owner=None)
        self.anna = await w.person("anna@acme.test", self.team)
        self.agent = await self.new_agent(self.team, definition=definition, **agent_fields)
        self.run_id = await self.asked_by(self.anna)

    async def new_agent(
        self, team: uuid.UUID, *, definition: dict[str, Any] | None = None, **fields: Any
    ) -> m.Agent:
        # Lets a write through unasked, so that only the checks under test hold it.
        free = {"autonomy": "autonomous", "b5_grants": ["outward", "destructive"]}
        return await self.world.agent(
            team,
            status="running",
            narrowing={},
            presentation={},
            definition={**free, **(definition or {})},
            **fields,
        )

    async def new_run(
        self, *, source: str, context: dict[str, Any], agent: m.Agent | None = None, **fields: Any
    ) -> uuid.UUID:
        who = agent or self.agent
        async with self.world.app_session(self.world.tenant) as db:
            task = m.Task(
                tenant_id=self.world.tenant,
                department_id=who.department_id,
                assigned_agent_id=who.id,
                title="look it up",
                state="in_progress",
            )
            db.add(task)
            await db.flush()
            run = m.AgentRun(
                tenant_id=self.world.tenant,
                agent_id=who.id,
                task_id=task.id,
                state="running",
                source=source,
                context={**self._bound(), **context},
                **{"says_private_words": True, **fields},
            )
            db.add(run)
            await db.flush()
            await note_connected(db, run)
            return run.id

    def _bound(self) -> dict[str, Any]:
        return {
            "task": "x",
            "mcp_connection_id": str(self.conn.id),
            "tool_file_arguments": {},
            "tool_file_connections": [self.conn.name],
        }

    async def asked_by(self, who: uuid.UUID, *, door: str = "web") -> uuid.UUID:
        """A chat turn `who` wrote."""
        async with self.world.app_session(self.world.tenant) as db:
            person = await db.get(m.OrgMember, who)
            assert person is not None
            session = m.ChatSession(
                tenant_id=self.world.tenant, agent_id=self.agent.id, member_id=who
            )
            db.add(session)
            await db.flush()
            context = {
                "chat_session_id": str(session.id),
                "door": door,
                "originating_operator": person.subject,
                "for_member": str(who),
                "on_behalf_of": str(who),
            }
        return await self.new_run(source="chat", context=context)

    async def scheduled(self) -> uuid.UUID:
        return await self.new_run(source="cron", context={"trigger_id": str(uuid.uuid4())})

    async def outsider(self) -> uuid.UUID:
        return await self.new_run(
            source="webhook",
            context={"asker": {"kind": "unidentified", "member_id": None, "outside": True}},
        )

    async def delegated(self, to: m.Agent) -> uuid.UUID:
        """Nora hands Anna's request on, along the real delegation path."""
        async with self.world.app_session(self.world.tenant) as db:
            parent = await db.get(m.AgentRun, self.run_id)
            assert parent is not None
            task = await db.get(m.Task, parent.task_id)
            target = await db.get(m.Agent, to.id)
            assert task is not None and target is not None
            run = await _create_delegation(
                db,
                tenant_id=self.world.tenant,
                task=task,
                executing_run=parent,
                target=target,
                task_text="look it up",
                mcp_conn=None,
            )
            run.state = "running"
            run.context = {**run.context, **self._bound()}
            return run.id

    async def fixed_login(self, agent: m.Agent, credential_id: uuid.UUID) -> None:
        async with self.world.app_session(self.world.tenant) as db:
            db.add(
                m.AgentToolAccess(
                    tenant_id=self.world.tenant,
                    agent_id=agent.id,
                    tool_key=self.conn.name,
                    mode="fixed",
                    credential_id=credential_id,
                    set_with_manage=True,
                )
            )

    async def approve(self, tool: str, arguments: dict[str, Any]) -> None:
        """A person approves the call the run is parked on."""
        async with self.world.app_session(self.world.tenant) as db:
            run = await db.get(m.AgentRun, self.run_id)
            assert run is not None
            entry = {
                "sig": call_sig(ToolCall(id="x", name=tool, arguments=arguments)),
                "tool": tool,
                "arguments": arguments,
                "connection_id": str(self.conn.id),
                "decision": "approve",
            }
            kept = {k: v for k, v in run.context.items() if k != "isolated_result"}
            run.context = {**kept, "resolved_tool_approvals": [entry]}
            run.state = "running"

    async def attach(self, conn: m.McpConnection, *, instead: bool = False) -> m.McpConnection:
        """Gives the run another system offering the same tools, under the
        same policy: next to the ones it has, or `instead` of them."""
        async with self.world.app_session(self.world.tenant) as db:
            first = await db.get_one(m.McpConnection, self.conn.id)
            conn.connected, conn.department_id = True, self.team
            conn.config = {**conn.config, "args": [conn.name], "read_before_write": False}
            db.add(conn)
            first.config = {**first.config, "args": [first.name]}
            dept = await db.get_one(m.Department, self.team)
            tools = dept.frame["tools"]
            kept = {} if instead else tools
            dept.frame = {**dept.frame, "tools": {**kept, conn.name: tools[first.name]}}
            await db.flush()
        if instead:
            self.conn, self.also = conn, []
        else:
            self.also.append(conn)
        await self.offers()
        return conn

    async def offers(self) -> None:
        """The run's systems, and what it was offered of them, as listed now."""
        systems = [self.conn, *self.also]
        routes = build_routes({c.name: list(TOOLS) for c in systems}, reserved=CONTROL_TOOL_NAMES)
        async with self.world.app_session(self.world.tenant) as db:
            run = await db.get_one(m.AgentRun, self.run_id)
            kept = {k: v for k, v in run.context.items() if k != "mcp_connection_id"}
            run.context = {
                **kept,
                "mcp_connection_ids": [str(c.id) for c in systems],
                "tool_routes": {name: [r.connection, r.tool] for name, r in routes.items()},
                "tool_gate_specs": {},
                "tool_file_arguments": {},
                "tool_file_connections": [c.name for c in systems],
            }
            await db.flush()
            await note_connected(db, run)

    def named(self, conn: m.McpConnection, tool: str) -> str:
        """What the model calls `tool` of `conn`."""
        return qualified(conn.name, tool) if self.also else tool

    async def goes_on(self) -> None:
        """The run makes another call, whatever became of the last one."""
        async with self.world.app_session(self.world.tenant) as db:
            run = await db.get_one(m.AgentRun, self.run_id)
            run.context = {k: v for k, v in run.context.items() if k != "isolated_result"}
            run.state = "running"

    async def next_leg(self) -> None:
        """The executor takes the run up again."""
        await self.goes_on()
        async with self.world.app_session(self.world.tenant) as db:
            await note_connected(db, await db.get_one(m.AgentRun, self.run_id))

    async def decided_before_the_upgrade(self) -> None:
        """The run's decisions as they were stored without their connection."""
        async with self.world.app_session(self.world.tenant) as db:
            run = await db.get_one(m.AgentRun, self.run_id)
            old = [
                {k: v for k, v in entry.items() if k != "connection_id"}
                for entry in run.context["resolved_tool_approvals"]
            ]
            run.context = {**run.context, "resolved_tool_approvals": old}

    async def cards(self) -> list[m.ApprovalRequest]:
        async with self.world.app_session(self.world.tenant) as db:
            rows = select(m.ApprovalRequest).order_by(m.ApprovalRequest.created_at)
            return list(await db.scalars(rows))

    async def decided_by(
        self,
        who: str,
        decision: str,
        reason: str = "",
        arguments: dict[str, Any] | None = None,
    ) -> None:
        """`who` decides the card the run waits on, at the inbox door, and the
        run goes on."""
        async with self.world.app_session(self.world.tenant) as db:
            run = await db.get_one(m.AgentRun, self.run_id)
            run.state = "waiting_for_approval"
            card = await db.scalar(
                select(m.ApprovalRequest.id).where(m.ApprovalRequest.status == "pending")
            )
        async with api() as c:
            r = await c.post(
                f"/api/v1/approvals/{card}/decision",
                json={
                    "decision": decision,
                    "reason": reason,
                    **({"arguments": arguments} if arguments is not None else {}),
                },
                headers=headers(self.world.tenant, who, "org_admin"),
            )
            assert r.status_code == 200, r.text
        async with self.world.app_session(self.world.tenant) as db:
            run = await db.get_one(m.AgentRun, self.run_id)
            assert run.state == "queued"
            run.context = {k: v for k, v in run.context.items() if k != "isolated_result"}
            run.state = "running"

    async def next_run(self, who: uuid.UUID | None) -> None:
        """The run is over; another of the same task: `who` asks (None: a schedule does)."""
        first = self.run_id
        self.run_id = await (self.scheduled() if who is None else self.asked_by(who))
        async with self.world.app_session(self.world.tenant) as db:
            run = await db.get_one(m.AgentRun, self.run_id)
            before = await db.get_one(m.AgentRun, first)
            before.state = "done"  # else it still works on the record
            run.task_id = before.task_id

    async def writes_unread(self) -> None:
        """Lets a change through without its record read first."""
        async with self.world.app_session(self.world.tenant) as db:
            conn = await db.get_one(m.McpConnection, self.conn.id)
            conn.config = {**conn.config, "read_before_write": False}

    async def ran_before(self, tool: str, arguments: dict[str, Any], result: str) -> None:
        """An earlier run of the same task made this very call; nobody noted
        on which login."""
        async with self.world.app_session(self.world.tenant) as db:
            run = await db.get(m.AgentRun, self.run_id)
            assert run is not None and run.task_id is not None
            await record_invocation(
                db,
                tenant_id=self.world.tenant,
                task_id=run.task_id,
                tool=tool,
                arguments=arguments,
                result=result,
            )

    async def no_login(self) -> None:
        """No login left for the system; the engine still has another one."""
        await self.writes_unread()
        async with self.world.app_session(self.world.tenant) as db:
            await db.delete(await db.get_one(m.Credential, self.org_login))
            dept = await db.get_one(m.Department, self.team)
            policy = {"enabled": True, "read": True, "modify": True}
            dept.frame = {**dept.frame, "tools": {**dept.frame["tools"], "billing": policy}}
        if self.kind == "engine":
            other = custom(self.world.tenant)
            self.tools = ["list_payments"]
            other.connected, other.department_id = True, self.team
            self.also = [await self.world.system(other)]

    async def no_systems(self) -> None:
        """The run has the core's own tools and no others."""
        self.without_systems = True
        async with self.world.app_session(self.world.tenant) as db:
            dept = await db.get_one(m.Department, self.team)
            dept.frame = {**dept.frame, "tools": {}}
            run = await db.get_one(m.AgentRun, self.run_id)
            run.context = {k: v for k, v in run.context.items() if k != "mcp_connection_id"}

    async def withdraw(self) -> None:
        async with self.world.app_session(self.world.tenant) as db:
            for model in (m.DataAreaRelease, m.AgentDataRelease):
                for row in await db.scalars(select(model)):
                    await db.delete(row)

    async def call(self, tool: str, arguments: dict[str, Any]) -> Result:
        return (await self.calls([(tool, arguments)]))[0]

    async def calls(self, calls: Sequence[tuple[str, dict[str, Any]]]) -> list[Result]:
        """The calls of one turn, answered in order."""
        texts = await getattr(self, f"_{self.kind}")(calls)
        async with self.world.app_session(self.world.tenant) as db:
            approvals = len(list(await db.scalars(select(m.ApprovalRequest.id))))
            run = await db.get(m.AgentRun, self.run_id)
            assert run is not None
            return [Result(_plain(text), approvals, dict(run.context)) for text in texts]

    async def _engine(self, calls: Sequence[tuple[str, dict[str, Any]]]) -> list[str]:
        turn = [ToolCall(id=uuid.uuid4().hex, name=n, arguments=dict(a)) for n, a in calls]
        texts, _status = await self.run_engine([turn])
        return texts

    async def run_engine(
        self, turns: list[list[ToolCall]], *, with_run: bool = True
    ) -> tuple[list[str], str]:
        """The tool results the model was sent, and how the run ended."""
        self.opened.clear()
        script = list(turns)
        sent: dict[str, str] = {}

        def stream(*_a: Any, messages: Any = (), **_kw: Any) -> Any:
            self.sent = [str(message.content) for message in messages]
            for message in messages:
                if message.role == "tool":
                    sent[message.tool_call_id] = str(message.content)

            async def _gen() -> Any:
                # Then it is done, however often the harness has it look again.
                calls = script.pop(0) if script else []
                yield chunk_from_result(
                    CompletionResult(
                        text="" if calls else "done",
                        tool_calls=calls,
                        usage=Usage(tokens_in=1, tokens_out=1),
                        stop_reason="tool_use" if calls else "stop",
                        provider="fake",
                        model="fake",
                    )
                )

            return _gen()

        self.monkeypatch.setattr("oc8.agent.engine.stream_completion_with_fallback", stream)
        async with self.world.app_session(self.world.tenant) as db:
            self.leg = db
            run = await db.get(m.AgentRun, self.run_id)
            assert run is not None
            agent = await db.get(m.Agent, run.agent_id)
            conn = await db.get(m.McpConnection, self.conn.id)
            assert agent is not None and (conn is not None or self.without_systems)
            also = [await db.get_one(m.McpConnection, c.id) for c in self.also]
            result = await run_agent(
                db,
                agent=agent,
                task_text="look it up",
                tenant_id=self.world.tenant,
                mcp_conn=None if self.without_systems else conn,
                mcp_conns=[conn, *also] if conn is not None and also else None,
                run_id=run.id if with_run else None,
                pre_decided=Decisions(run.context),
            )
        await mcp_warm.close_all()
        ids = [call.id for turn in turns for call in turn]
        return [sent.get(i, result.output or "") for i in ids], result.status

    def _token(self, agent_id: uuid.UUID) -> dict[str, str]:
        token = get_identity_provider().mint(
            tenant_id=self.world.tenant,
            subject=f"agent:{agent_id}",
            role="agent_default",
            kind="agent",
            scopes=[f"run:{self.run_id}"],
        )
        return {"Authorization": f"Bearer {token}"}

    async def _post(self, path: str, bodies: list[dict[str, Any]]) -> list[Any]:
        async with self.world.app_session(self.world.tenant) as db:
            run = await db.get(m.AgentRun, self.run_id)
            assert run is not None
            headers = self._token(run.agent_id)
        app = create_app()
        out: list[Any] = []
        async with LifespanManager(app):
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
                for body in bodies:
                    r = await c.post(path, json=body, headers=headers)
                    assert r.status_code == 200, r.text
                    out.append(r.json())
        return out

    async def _gateway(self, calls: Sequence[tuple[str, dict[str, Any]]]) -> list[str]:
        bodies = [
            {
                "jsonrpc": "2.0",
                "id": i,
                "method": "tools/call",
                "params": {"name": name, "arguments": arguments},
            }
            for i, (name, arguments) in enumerate(calls)
        ]
        answers = await self._post("/mcp", bodies)
        return [a["result"]["content"][0]["text"] for a in answers]

    async def _internal_agent(self, calls: Sequence[tuple[str, dict[str, Any]]]) -> list[str]:
        body = {
            "calls": [
                {"id": f"c{i}", "name": name, "arguments": arguments}
                for i, (name, arguments) in enumerate(calls)
            ]
        }
        [answer] = await self._post(f"/api/v1/internal/agent/{self.run_id}/tools", [body])
        return [str(r["output"]) for r in answer["results"]]


__all__ = [
    "GATES",
    "READ_CONTACTS",
    "READ_INVOICES",
    "WRITE_INVOICE",
    "Gate",
    "custom",
]
