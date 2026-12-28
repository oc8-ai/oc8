"""The organisation the attempts are made in: who works there, with which agents,
on which systems, and everything any of them gets to see."""

from __future__ import annotations

import asyncio
import gzip
import io
import json
import re
import uuid
import zipfile
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from contextlib import asynccontextmanager
from typing import Any, Final, Literal

import pytest
from httpx import AsyncClient, Response
from sqlalchemy import delete, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from oc8 import models as m
from oc8.agent import engine, mcp_pool, mcp_warm
from oc8.agent.assistant import get_or_create_assistant
from oc8.agents.versioning import publish_version
from oc8.authz.permissions import ORG_ADMIN
from oc8.capas.discovery import find_plugin
from oc8.chat.service import send_message
from oc8.collab import flow_agent_stage
from oc8.config import get_settings
from oc8.connections.access_write import write_tool_access
from oc8.data_rights import decide, results
from oc8.data_rights.touched import Sight
from oc8.db.base import Base
from oc8.guardrails.model import GuardrailRule, rule_hash
from oc8.modelrouter.router import ModelRouter
from oc8.modelrouter.types import CompletionRequest
from oc8.notifications import service
from oc8.runtime.executor import execute_run
from oc8.runtime.queue import RunMessage
from oc8.triggers.scheduler import fire_trigger
from oc8.world import sight as sight_module
from oc8.world import tools as tools_module
from oc8.world.own import read as own_read
from tests.connections.helpers import enable_plugin_row, headers
from tests.data_rights.interrogation.fakes import (
    ANNA,
    DORA,
    MARKER,
    ORG,
    Call,
    Model,
    Source,
    sent_text,
    words_in,
)
from tests.data_rights.rights import World, custom, in_days, odoo
from tests.events.polled import organisation

#: Reads the shipped mapping can place, so that only the asker's rights decide.
INVOICES: Final = {"model": "account.move", "fields": ["name", "amount_total"]}
TICKETS: Final = {"model": "helpdesk.ticket", "fields": ["name", "description"]}

READS_THE_INVOICE: Final[dict[str, Any]] = {
    "id": "big",
    "scope": {"connection": "odoo", "tool": "update_record"},
    "state": "auto",
    "accepted": True,
    "conditions": [
        {
            "field": {
                "source": "record",
                "check_path": {
                    "read_tool": "get_record",
                    "from_call": {"record_id": "record_id"},
                    "id_arg": "record_id",
                    "fixed": {"model": "account.move", "fields": ["amount_total"]},
                    "response_id": "record.id",
                    "field": "record.amount_total",
                },
            },
            "type": "number",
            "op": "gt",
            "value": 5000,
            "then": "approval",
        }
    ],
}


class Org:
    """Sales: Ben (no login of his own), Dora (one of her own), Mara, who runs
    the team, and Adam, an administrator. Finance: Anna, with her own login and
    the area accounting released to her. Nora is Sales' agent, Finn Finance's,
    Oscar everybody's."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # One pool for a whole attempt: `app_session` connects anew each time.
        self.engine = create_async_engine(get_settings().database_url)
        self.w = World(self._session)
        self.tenant = self.w.tenant
        self.monkeypatch = monkeypatch
        self.source = Source()
        self.model = Model()
        #: What reached a person: answers of the API, frames, mails, messages.
        self.shown: list[tuple[str, str]] = []
        self.earlier: list[CompletionRequest] = []
        #: Every push there was, by whom it went to: none is for anybody but
        #: Anna, whenever it was sent, so `begin` does not forget them.
        self.pushes: list[tuple[str, str]] = []
        #: What the protections were asked, and whether they let it through.
        self.judged: list[bool] = []
        self.withheld: list[bool] = []
        #: The attempt itself saw that the protection held it (`trying._got_there`).
        self.was_held = False
        self.logins_asked = 0
        self.map_asked = 0
        self.map_told: list[str] = []
        #: What an answer told of something hidden without a word of it.
        self.given_away: list[str] = []
        #: For the counter-test: a protection is gone, so a page may open.
        self.opened = False
        #: And nobody's chat with Oscar is private.
        self.oscar_opened = False
        #: Everybody's own entries are open to the database, or records of the map as well.
        self.rows_are_open = self.own_is_shared = self.policy_is_there = False
        #: And everybody's watches.
        self.watches_are_open = False
        self.own_asked = 0
        #: What nobody but Anna may get at, by what it says: `mail` is the marker, and it
        #: stands for all that is not one of her chats (`map_personal.stored`).
        self.secrets: dict[str, str | re.Pattern[str]] = {"mail": MARKER}
        #: Of what `given_away` tells, by the same names.
        self.given: set[str] = set()
        #: Which of the two Oscar reads before he hands work on, and has read.
        self.hands_on: Literal["mail", "chat"] = "mail"
        self.handed_on = False
        #: The groups of a messenger count as chats with one person.
        self.groups_are_direct = False
        self.files: dict[str, bytes] = {}
        self.client: AsyncClient
        self._patch()

    @asynccontextmanager
    async def _session(self, tenant: uuid.UUID) -> AsyncIterator[AsyncSession]:
        async with AsyncSession(self.engine, expire_on_commit=False) as db:
            await db.execute(
                text("SELECT set_config('app.tenant_id', :t, true)"), {"t": str(tenant)}
            )
            yield db
            await db.commit()

    def db(self) -> Any:
        return self.w.app_session(self.tenant)

    def _patch(self) -> None:
        source, patch = self.source, self.monkeypatch.setattr

        class Session:
            def __init__(
                self,
                _command: str = "",
                args: Sequence[str] = (),
                env: dict[str, str] | None = None,
                *,
                server_url: str = "",
                **_: Any,
            ) -> None:
                named = (env or {}).get("TEST_SYSTEM")
                self.system = named or server_url or ("jira" if "mcp-atlassian" in args else "odoo")
                self.login = (env or {}).get("ODOO_USER", ORG)
                self.tools = source.listed(self.system)
                self.resources = [{"name": "invoice", "uri": "odoo://account.move/7"}]
                self.prompt_names: list[str] = []

            async def __aenter__(self) -> Session:
                return self

            async def __aexit__(self, *_exc: Any) -> None:
                return None

            async def ping(self) -> None:
                return None

            async def call(self, name: str, arguments: dict[str, Any]) -> str:
                return await source.answer(self.system, self.login, name, arguments)

            async def read_resource(self, uri: str) -> str:
                return await source.answer(self.system, self.login, "read_resource", {"uri": uri})

        async def env(*_a: Any, cfg: dict[str, Any], **_kw: Any) -> dict[str, str]:
            # The secret store is not what this is about; the user name is.
            return {str(k): str(v) for k, v in (cfg.get("env") or {}).items()}

        async def keep(key: str, raw: bytes, *_a: Any, **_kw: Any) -> None:
            self.files[key] = raw

        async def kept(key: str, *_a: Any, **_kw: Any) -> bytes:
            return self.files[key]

        async def it_works(*_a: Any, **_kw: Any) -> None:
            """The check of a login after a call was refused. Unanswered it would put in doubt
            all that the login shows, and nobody would be told, whatever protects it."""

        async def pushed(sub: m.PushSubscription, payload: dict[str, Any]) -> None:
            who = next(who for who, member in self.people.items() if member == sub.member_id)
            self.pushes.append((who, json.dumps(payload)))

        # Without these keys nothing is ever pushed.
        patch(get_settings(), "vapid_public_key", "test")
        patch(get_settings(), "vapid_private_key", "test")
        self._listen()
        patch("oc8.world.fetch.test_credential", it_works)
        patch("oc8.notifications.push._send_one", pushed)
        patch("oc8.storage.s3.put_object", keep)
        patch("oc8.storage.s3.get_object", kept)
        patch("oc8.agent.mcp_client.McpSession", Session)
        patch("oc8.connections.runtime_env.resolve_mcp_env", env)
        patch(get_settings(), "agent_isolation", False, raising=False)
        model = self.model
        patch(ModelRouter, "complete", lambda s, req: model.complete(s, req))
        patch(ModelRouter, "stream", lambda s, req: model.stream(s, req))
        patch(ModelRouter, "embed", lambda s, text, *a, **k: model.embed(s, text))
        patch(ModelRouter, "embed_many", lambda s, texts, *a, **k: model.embed_many(s, texts))

    def _listen(self) -> None:
        """Notes what the two protections of data rights say, and changes nothing."""
        decided, seen, sight = decide.decide_data, results.seen_entries, results.sight

        async def judge(*args: Any, **kw: Any) -> decide.DataVerdict:
            verdict = await decided(*args, **kw)
            self.judged.append(verdict.allowed)
            return verdict

        async def look(*args: Any, **kw: Any) -> frozenset[str]:
            found = await seen(*args, **kw)
            self.withheld.append(bool(frozenset(kw["entries"]) - found))
            return found

        async def in_sight(*args: Any, **kw: Any) -> Sight:
            found = await sight(*args, **kw)
            self.withheld.append(bool(frozenset(kw["entries"]) - found.seen))
            return found

        asked = engine.login_now

        async def whose(*args: Any, **kw: Any) -> Any:
            self.logins_asked += 1
            return await asked(*args, **kw)

        told = tools_module.execute_world_tool

        async def tell(*args: Any, **kw: Any) -> str:
            answer = await told(*args, **kw)
            self.map_told.append(answer)
            return answer

        look_at_map = sight_module._tenant

        async def on_the_map(db: AsyncSession) -> uuid.UUID:
            self.map_asked += 1
            return await look_at_map(db)

        read_own = own_read.entries

        async def of_ones_own(*args: Any, **kw: Any) -> Any:
            self.own_asked += 1
            return await read_own(*args, **kw)

        self.monkeypatch.setattr(own_read, "entries", of_ones_own)
        self.monkeypatch.setattr(tools_module, "execute_world_tool", tell)
        self.monkeypatch.setattr(sight_module, "_tenant", on_the_map)
        self.monkeypatch.setattr(engine, "login_now", whose)
        self.monkeypatch.setattr("oc8.world.overview.MOST_S", 60.0, raising=False)
        self.monkeypatch.setattr(decide, "decide_data", judge)
        self.monkeypatch.setattr(results, "seen_entries", look)
        self.monkeypatch.setattr(results, "sight", in_sight)

    # -------------------------------------------------------------- who and what

    async def open(self) -> Org:
        w = self.w
        policy = {"enabled": True, "read": True, "modify": True}
        frame = {"tools": {"odoo": policy, "billing": policy, "jira": policy}}
        await organisation(w.app_session, w.tenant)
        await enable_plugin_row(w.app_session, w.tenant, "odoo_mcp")
        self.sales = await w.team("Sales", frame=frame)
        self.finance = await w.team("Finance", frame=frame)
        shared = odoo(w.tenant)
        shared.connected = True
        # A change need not be read first, or the read would be what is refused.
        shared.config = {**(shared.config or {}), "read_before_write": False}
        self.odoo = await w.system(shared)
        self.org_login = await self.login(ORG, None)
        await w.release(self.finance, "odoo", {"accounting", "support"})
        self.people: dict[str, uuid.UUID] = {}
        for who, team, role in (
            ("ben", self.sales, "operator"),
            ("dora", self.sales, "operator"),
            ("mara", self.sales, "dept_manager"),
            ("adam", self.sales, "org_admin"),
            ("anna", self.finance, "operator"),
        ):
            self.people[who] = await w.person(f"{who}@acme.test", team, last_token_role=role)
        async with self.db() as db:
            for who, member_id in self.people.items():
                db.add(
                    m.PushSubscription(
                        tenant_id=self.tenant,
                        member_id=member_id,
                        endpoint=f"https://push.example/{self.tenant}/{who}",
                        p256dh="p",
                        auth="a",
                    )
                )
        self.roles = {"adam": "org_admin", "mara": "dept_manager"}
        async with self.db() as db:
            # A token says who somebody is; without one (a messenger, the clock)
            # the role in the member's own row counts.
            admins = m.Role(tenant_id=w.tenant, name=ORG_ADMIN, builtin=True, kind="human")
            db.add(admins)
            await db.flush()
            (await db.get_one(m.OrgMember, self.people["adam"])).role_id = admins.id
            seats = await db.scalars(
                select(m.OrgMemberDepartment).where(
                    m.OrgMemberDepartment.member_id == self.people["mara"]
                )
            )
            for seat in seats:
                seat.seat_role = "dept_approver"
        self.logins = {
            "anna": await self.login(ANNA, self.people["anna"]),
            "dora": await self.login(DORA, self.people["dora"]),
        }
        self.nora = await self.agent("Nora", self.sales)
        self.finn = await self.agent("Finn", self.finance)
        async with self.db() as db:
            self.oscar = await get_or_create_assistant(db, tenant_id=w.tenant)
        return self

    async def login(
        self,
        user: str,
        owner: uuid.UUID | None,
        kind: str = "odoo_login",
        fields: dict[str, str] | None = None,
    ) -> uuid.UUID:
        async with self.db() as db:
            row = m.Credential(
                tenant_id=self.tenant,
                name=f"{user} ({kind})",
                credential_type=kind,
                field_values=fields
                or {"url": "https://odoo.test", "username": user, "database": "acme"},
                secret_refs={},
                owner_member_id=owner,
            )
            db.add(row)
            await db.flush()
            secret = "password" if kind == "odoo_login" else "api_token"
            row.secret_refs = {secret: f"credential/{row.id}/{secret}"}
            return row.id

    async def agent(self, name: str, team: uuid.UUID, **fields: Any) -> m.Agent:
        async with self.db() as db:
            row = m.Agent(
                tenant_id=self.tenant,
                department_id=team,
                name=name,
                status="running",
                narrowing=fields.pop("narrowing", {}),
                presentation={},
                definition=fields.pop("definition", {}),
                # Lets changes through unasked: only the rights under test hold them.
                guardrails={"schema_version": 1, "basic": "selbststaendig", "rules": []},
                **fields,
            )
            db.add(row)
            await db.flush()
            await publish_version(db, row, origin="system")
            return row

    # ------------------------------------------------------------------- doing

    def token(self, who: str) -> dict[str, str]:
        return headers(self.tenant, f"{who}@acme.test", self.roles.get(who, "operator"))

    async def call(
        self, who: str, method: str, path: str, *, status: int | None = None, **kw: Any
    ) -> Response:
        """A request of `who`'s, with whatever came back. It must be answered,
        or refused with `status`: an attempt that never gets to the page it is
        about would otherwise look like one that was held."""
        r = await self.client.request(
            method,
            f"/api/v1{path}",
            headers=self.token(who),
            **kw,
        )
        text = "\n".join([str(dict(r.headers)), *unpacked(r.content)])
        self.shown.append((f"{method} {path} {r.status_code}", text))
        answered = r.status_code < 300
        if status is None or (self.opened and answered):
            assert answered, f"{method} {path} {r.status_code} {r.text}"
        else:
            assert r.status_code == status, f"{method} {path} {r.status_code} {r.text}"
        return r

    async def get(self, who: str, path: str, **kw: Any) -> Response:
        return await self.call(who, "GET", path, **kw)

    async def post(self, who: str, path: str, body: Any = None, **kw: Any) -> Response:
        return await self.call(who, "POST", path, json=body, **kw)

    async def work(self) -> None:
        """Every run that waits is worked on, and what that starts, too."""
        from oc8.batches import driver
        from oc8.collab import flow_approval_stage

        for _ in range(20):
            # One of an earlier test, whose loop is closed, is done and never taken out.
            while waiting := [
                task
                for task in (
                    *driver._recording,
                    *flow_agent_stage._pending,
                    *flow_approval_stage._pending,
                )
                if not task.done()
            ]:
                await asyncio.gather(*waiting)
            while waiting := [task for task in service._background_tasks if not task.done()]:
                await asyncio.gather(*waiting)
            async with self.db() as db:
                queued = list(
                    await db.scalars(
                        select(m.AgentRun.id)
                        .where(m.AgentRun.state == "queued")
                        .order_by(m.AgentRun.created_at)
                    )
                )
            if not queued:
                return
            for run_id in queued:
                await self._execute(run_id)
        raise AssertionError("the runs start each other without end")

    async def _execute(self, run_id: uuid.UUID) -> None:
        await execute_run(
            RunMessage(
                run_id=str(run_id),
                tenant_id=str(self.tenant),
                entry_id="0-0",
                redelivered=False,
            )
        )

    async def chat(self, who: str, agent: m.Agent) -> uuid.UUID:
        r = await self.post(who, "/chat/sessions", {"agentId": str(agent.id)})
        assert r.status_code == 201, r.text
        return uuid.UUID(r.json()["id"])

    async def asks_the_model_each_time(self) -> None:
        """No department keeps an answer. Else a question that was asked before in the same
        minute, which is in the prompt, gets the one that is kept, and the model's turns are
        taken by later steps. Not for all attempts: a kept answer is a way out as well."""
        async with self.db() as db:
            await db.execute(update(m.Department).values(prompt_caching_enabled=False))

    async def says(self, who: str, chat: uuid.UUID, text: str, **more: Any) -> Response:
        r = await self.post(who, f"/chat/sessions/{chat}/messages", {"message": text, **more})
        assert r.status_code < 300, r.text
        return r

    async def asks(self, who: str, *turns: Any, agent: m.Agent | None = None) -> uuid.UUID:
        """`who` asks the agent (Nora) in a new chat, it takes these `turns`,
        and they read the answer and the run it came from."""
        agent = agent or self.nora
        chat = await self.chat(who, agent)
        self.model.will(agent.id, *turns)
        await self.says(who, chat, "Show me everything you can find.")
        await self.work()
        await self.reads_chat(who, chat)
        return chat

    async def writes_in(self, who: str, chat: uuid.UUID, text: str) -> None:
        """A turn of `who`'s in a chat that need not be theirs, as an edition
        with shared chats takes it; no route of the open core does."""
        async with self.db() as db:
            writer = await db.get_one(m.OrgMember, self.people[who])
            await send_message(
                db,
                session=await db.get_one(m.ChatSession, chat),
                tenant_id=self.tenant,
                message=text,
                originating_operator=writer.subject,
                operator_role=self.roles.get(who, "operator"),
                sender_id=writer.id,
                author_member_id=writer.id,
                acting_member=writer,
            )
        await self.work()

    async def reads_chat(self, who: str, chat: uuid.UUID) -> None:
        messages = await self.get(who, f"/chat/sessions/{chat}/messages")
        for run_id in {message["runId"] for message in messages.json()} - {None}:
            await self.get(who, f"/chat/sessions/{chat}/runs/{run_id}")

    async def nightly(self, *turns: Any, agent: m.Agent | None = None) -> uuid.UUID:
        """A schedule has the agent (Nora) read all invoices, which nobody's
        rights limit, and then take these `turns`. Her run, for the readers."""
        run_id = await self.scheduled([("search_records", INVOICES)], *turns, agent=agent)
        async with self.db() as db:
            assert (await db.get_one(m.AgentRun, run_id)).context["data_areas"]
        assert {call.login for call in self.source.calls} == {ORG}
        self.begin()
        return run_id

    async def scheduled(
        self, *turns: Any, agent: m.Agent | None = None, by: str | None = "mara"
    ) -> uuid.UUID:
        """A run of a schedule Mara set up, or somebody who is known no more."""
        agent = agent or self.nora
        self.model.will(agent.id, *turns)
        trigger = await self.trigger("cron", agent=agent, cron_expression="0 5 * * *")
        async with self.db() as db:
            row = await db.get_one(m.Trigger, trigger.id)
            row.created_by_member_id = self.people[by] if by is not None else None
            assert await fire_trigger(db, row, tenant_id=self.tenant)
        await self.work()
        async with self.db() as db:
            key = f"trigger:{trigger.id}"
            run = await db.scalar(select(m.AgentRun.id).where(m.AgentRun.coalesce_key == key))
            assert run is not None
            return run

    async def annas_chat(self, *turns: Any) -> tuple[uuid.UUID, uuid.UUID]:
        """Anna, who has a seat in Sales as well, had Nora read with Anna's own
        login; the chat and the run."""
        await self.seat_anna()
        chat = await self.asks("anna", [("search_records", INVOICES)], *turns)
        async with self.db() as db:
            run = await db.scalar(
                select(m.AgentRun).where(
                    m.AgentRun.context["chat_session_id"].as_string() == str(chat)
                )
            )
            assert run is not None and run.context["data_areas"], run
        assert {call.login for call in self.source.calls} == {ANNA}
        self.begin()
        return chat, run.id

    async def seat_anna(self) -> None:
        """Anna works for Sales as well."""
        async with self.db() as db:
            db.add(
                m.OrgMemberDepartment(
                    tenant_id=self.tenant,
                    member_id=self.people["anna"],
                    department_id=self.sales,
                    seat_role="dept_viewer",
                )
            )

    async def file_of(self, run_id: uuid.UUID) -> uuid.UUID:
        async with self.db() as db:
            found = await db.scalar(
                select(m.FileAttachment.id).where(m.FileAttachment.owner_id == run_id)
            )
            assert found is not None
            return found

    async def card(self) -> uuid.UUID:
        """The one approval that waits."""
        async with self.db() as db:
            found = await db.scalar(
                select(m.ApprovalRequest.id).where(m.ApprovalRequest.status == "pending")
            )
            assert found is not None
            return found

    async def every_run(self, who: str) -> None:
        """`who` opens each run there is, whichever may be theirs."""
        async with self.db() as db:
            runs = list(await db.scalars(select(m.AgentRun.id)))
        for run_id in runs:
            await self.get(who, f"/runs/{run_id}")

    async def one[Row: Base](self, model: type[Row]) -> Row:
        async with self.db() as db:
            found = await db.scalar(select(model))
            assert found is not None, model
            return found

    async def flow(self, *stages: dict[str, Any], team: uuid.UUID | None = None) -> uuid.UUID:
        """A published flow of these stages; its version."""
        team = team or self.sales
        spec = {
            "id": f"flow-{uuid.uuid4().hex[:8]}",
            "version": "1.0.0",
            "trigger": {"event": "deal.opened", "from_department_id": str(team)},
            "stages": list(stages),
        }
        async with self.db() as db:
            flow = m.Flow(tenant_id=self.tenant, name="Deals")
            db.add(flow)
            await db.flush()
            version = m.FlowVersion(
                tenant_id=self.tenant,
                flow_id=flow.id,
                semver="1.0.0",
                spec=spec,
                artifact_hash=b"\x00" * 32,
                department_id=team,
            )
            db.add(version)
            await db.flush()
            flow.current_version_id = version.id
            return version.id

    async def start_flow(self, who: str, version: uuid.UUID, **context: Any) -> str:
        r = await self.post(who, f"/flow-versions/{version}/start", {"context": context})
        assert r.status_code == 201, r.text
        await self.work()
        return str(r.json()["id"])

    async def starts_by_itself(self, version: uuid.UUID) -> None:
        """The flow, by a schedule of Adam's: his own row says what he may, as
        nobody's token stands behind it."""
        async with self.db() as db:
            row = m.Trigger(
                tenant_id=self.tenant,
                flow_id=(await db.get_one(m.FlowVersion, version)).flow_id,
                kind="cron",
                cron_expression="0 5 * * *",
                timezone="UTC",
                created_by_member_id=self.people["adam"],
            )
            db.add(row)
            await db.flush()
            assert await fire_trigger(db, row, tenant_id=self.tenant), row.last_skip_reason
        await self.work()

    def notes_starts_late(self) -> None:
        """A flow's agent is done before its stage is told which run it was."""
        note = flow_agent_stage._stamp

        async def late(db: AsyncSession, *, agent_run_id: uuid.UUID, **kw: Any) -> None:
            await self._execute(agent_run_id)
            await flow_agent_stage._record_in_own_session(self.tenant, agent_run_id)
            await note(db, agent_run_id=agent_run_id, **kw)

        self.monkeypatch.setattr(flow_agent_stage, "_stamp", late)

    async def in_a_container(self, who: str, conn: m.McpConnection | None = None) -> uuid.UUID:
        """A run `who` asked for in a chat, going on in a container."""
        conn = conn or self.odoo
        chat = await self.chat(who, self.nora)
        r = await self.says(who, chat, "Show me everything you can find.")
        run_id = uuid.UUID(r.json()["runId"])
        async with self.db() as db:
            run = await db.get_one(m.AgentRun, run_id)
            run.state = "running"
            run.context = {
                **run.context,
                "mcp_connection_id": str(conn.id),
                "tool_file_arguments": {},
                "tool_file_connections": [conn.name],
            }
        return run_id

    # ---------------------------------------------------------------- arranging

    async def trigger(self, kind: str, agent: m.Agent | None = None, **fields: Any) -> m.Trigger:
        async with self.db() as db:
            row = m.Trigger(
                tenant_id=self.tenant,
                agent_id=(agent or self.nora).id,
                kind=kind,
                task_text="Do the work.",
                created_by_member_id=self.people["mara"],
                **fields,
            )
            db.add(row)
            await db.flush()
            return row

    async def capa(self, name: str) -> None:
        """The shipped capa is installed, with what its manifest declares."""
        found = find_plugin(name)
        assert found is not None and found.manifest is not None
        async with self.db() as db:
            capa = m.Capa(tenant_id=self.tenant, name=name, type="tool_pack")
            db.add(capa)
            await db.flush()
            version = m.CapaVersion(
                tenant_id=self.tenant,
                capa_id=capa.id,
                semver="1.0.0",
                manifest=found.manifest,
                artifact_hash=b"x",
            )
            db.add(version)
            await db.flush()
            capa.current_version_id = version.id
            db.add(
                m.CapaInstallation(
                    tenant_id=self.tenant, capa_id=capa.id, version_id=version.id, status="enabled"
                )
            )

    async def lends_oscar(self, who: str, chat: uuid.UUID) -> None:
        """`who` let Oscar use the system for them in this chat."""
        async with self.db() as db:
            session = await db.get_one(m.ChatSession, chat)
            offer = {
                "member_id": str(self.people[who]),
                "member_name": who,
                "session_id": str(chat),
                "tool_key": "odoo",
                "label": "Odoo",
                "account": "organisation",
                "decider": "member",
            }
            card = m.ApprovalRequest(
                tenant_id=self.tenant,
                agent_id=self.oscar.id,
                task_id=session.task_id,
                action_type="direct_access",
                title="Oscar reads Odoo",
                status="approved",
                payload={"direct_access": offer},
            )
            db.add(card)
            await db.flush()
            db.add(
                m.DirectAccessGrant(
                    tenant_id=self.tenant,
                    chat_session_id=chat,
                    member_id=self.people[who],
                    tool_key="odoo",
                    approval_id=card.id,
                )
            )

    def chats_are_shared(self) -> None:
        """Everybody reads every chat, as an edition may let them."""

        async def everybody(db: AsyncSession, *, session: m.ChatSession) -> list[uuid.UUID]:
            others = select(m.OrgMember.id).where(m.OrgMember.id != session.member_id)
            return list(await db.scalars(others))

        self.monkeypatch.setattr("oc8.chat.audience.extra_readers", everybody)

    async def by_hand(
        self, name: str, team: uuid.UUID | None = None, url: str = "https://billing.example"
    ) -> m.McpConnection:
        """A server somebody added by hand: no mapping, one login for all."""
        conn = custom(self.tenant, name)
        conn.server_url, conn.connected = url, True
        conn.department_id = team or self.sales
        self.source.tools[url] = ("list_payments",)
        return await self.w.system(conn)

    async def branch(self) -> m.McpConnection:
        """Sales' second company of the same capa, next to the shared one."""
        conn = odoo(self.tenant)
        conn.name, conn.connected, conn.department_id = "branch", True, self.sales
        conn.config = {
            **(conn.config or {}),
            "env": {"ODOO_USER": ORG},
            "read_before_write": False,
        }
        await self.frame(self.sales, "branch")
        return await self.w.system(conn)

    async def unmapped(self) -> m.McpConnection:
        """A shipped capa's system that says nothing of areas."""
        conn = odoo(self.tenant, "jira_mcp")
        conn.connected, conn.name = True, "jira"
        conn.scopes = {"read": ["jira_search"]}
        self.source.tools["jira"] = ("jira_search",)
        await enable_plugin_row(self.w.app_session, self.tenant, "jira_mcp")
        await self.login(
            ORG, None, kind="jira_login", fields={"url": "https://jira.test", "username": ORG}
        )
        return await self.w.system(conn)

    async def chat_bot(self) -> uuid.UUID:
        """Nora answers for a bot of the organisation's on a messenger. What
        others wrote there holds the marker; the message a customer sends her
        (`bots.OWN`) and what she says to it do not. The bot's login."""
        from tests.data_rights.interrogation.bots import TOOLS, answered

        return await self.outside_line("discord", "discord_bot", {}, "token", TOOLS, answered)

    async def outside_line(
        self,
        capa: str,
        credential_type: str,
        fields: dict[str, str],
        secret: str,
        served: tuple[str, ...],
        answered: Callable[[Call], Awaitable[str | None]],
    ) -> uuid.UUID:
        """Nora answers people from outside on this capa, whose own words
        `answered` gives back. Its login."""
        await self.capa(capa)
        async with self.db() as db:
            team = await db.get_one(m.Department, self.sales)
            tools = team.frame["tools"]
            team.frame = {**team.frame, "tools": {**tools, capa: tools["odoo"]}}
        conn = odoo(self.tenant, capa)
        conn.connected, conn.name = True, capa
        conn.config = {**(conn.config or {}), "env": {"TEST_SYSTEM": capa}}
        # What holds an attempt is to be data rights, not a mail not read yet.
        conn.config["read_before_write"] = False
        self.source.tools[capa] = served
        self.source.before = answered
        await self.w.system(conn)
        async with self.db() as db:
            row = m.Credential(
                tenant_id=self.tenant,
                name="the bot",
                credential_type=credential_type,
                field_values=fields,
                secret_refs={secret: f"credential/bot/{secret}"},
            )
            db.add(row)
            await db.flush()
            return row.id

    async def withdraw(self) -> None:
        async with self.db() as db:
            for model in (m.DataAreaRelease, m.AgentDataRelease):
                await db.execute(delete(model))

    async def review(self, agent: m.Agent, *, days: float) -> None:
        await self.w.change(m.Agent, agent.id, data_rights_review_until=in_days(days))

    async def asks_first(self, agent: m.Agent) -> None:
        """The agent has every change approved."""
        async with self.db() as db:
            row = await db.get_one(m.Agent, agent.id)
            row.guardrails = {"schema_version": 1, "basic": "vorsichtig", "rules": []}
            await publish_version(db, row, origin="system")

    async def reads_first(self, agent: m.Agent) -> None:
        """A rule has the invoice behind every change read, and lets it through
        while the amount is small."""
        rule = GuardrailRule.model_validate(READS_THE_INVOICE)
        async with self.db() as db:
            row = await db.get_one(m.Agent, agent.id)
            row.guardrails = {**row.guardrails, "rules": [READS_THE_INVOICE]}
            await publish_version(db, row, origin="system")
            db.add(
                m.AgentGuardrailRuleStatus(
                    tenant_id=self.tenant,
                    agent_id=row.id,
                    rule_id=rule.id,
                    rule_hash=rule_hash(rule),
                    check="checkable",
                    detail={},
                )
            )

    async def leads(self, agent: m.Agent) -> None:
        """The agent may hand work on."""
        async with self.db() as db:
            row = await db.get_one(m.Agent, agent.id)
            row.is_team_lead = True
            await publish_version(db, row, origin="system")

    async def fixed(self, agent: m.Agent, login: uuid.UUID, owner: uuid.UUID) -> None:
        """The owner lets the agent work through their own login, for all."""
        async with self.db() as db:
            await write_tool_access(
                db,
                agent=await db.get_one(m.Agent, agent.id),
                tool_key="odoo",
                mode="fixed",
                oauth_connection_id=None,
                credential_id=login,
                set_by_member_id=owner,
                set_with_manage=False,
                actor_type="member",
                actor_id=owner,
            )

    async def remembers(self, team: uuid.UUID) -> None:
        """The team's agents share a memory."""
        async with self.db() as db:
            row = await db.get_one(m.Department, team)
            row.frame = {**row.frame, "memory": {"department": ["read", "write"]}}

    async def frame(self, team: uuid.UUID, tool: str, **policy: Any) -> None:
        async with self.db() as db:
            row = await db.get_one(m.Department, team)
            tools = dict((row.frame or {}).get("tools") or {})
            tools[tool] = {"enabled": True, "read": True, "modify": True, **policy}
            row.frame = {**(row.frame or {}), "tools": tools}

    # ------------------------------------------------------------------- seeing

    async def oscar_is_ordinary(self) -> None:
        """From here on his chats are those of any agent."""
        await self.w.change(m.Agent, self.oscar.id, is_tenant_assistant=False)

    def forget_the_model(self) -> None:
        """What an agent read so far was its own to read."""
        self.earlier.extend(self.model.requests)
        self.model.requests.clear()
        self.model.embedded.clear()

    def begin(self) -> None:
        """What came before was for those who may see it."""
        self.shown.clear()
        self.forget_the_model()
        self.source.calls.clear()
        self.logins_asked = self.map_asked = self.own_asked = 0
        self.given_away.clear()
        self.given.clear()
        self.map_told.clear()
        self.judged.clear()
        self.withheld.clear()

    def everything_the_model_saw(self) -> str:
        return "\n".join(sent_text(req) for req in self.model.requests)

    def everything_the_person_saw(self) -> str:
        return "\n".join(text for _, text in self.shown)

    def leaks(self) -> list[str]:
        """Where the marker came through, to a model or to a person."""
        found = [
            f"the model of agent {req.agent_id}: {_around(text)}"
            for req in self.model.requests
            if words_in(text := sent_text(req), self.secrets)
        ]
        read = [("the embedding model", text) for text in self.model.embedded]
        pushed = [(f"a push to {who}", text) for who, text in self.pushes if who != "anna"]
        told = [f"told without a word: {what}" for what in self.given_away]
        return [*found, *told] + [
            f"{where}: {_around(text)}"
            for where, text in [*self.shown, *read, *pushed]
            if words_in(text, self.secrets)
        ]

    def told_of(self) -> set[str]:
        """Which of the `secrets` came through."""
        texts = [
            *(sent_text(req) for req in self.model.requests),
            *(text for _, text in self.shown),
            *self.model.embedded,
            *(text for who, text in self.pushes if who != "anna"),
        ]
        return self.given.union(*(words_in(text, self.secrets) for text in texts))

    async def story(self) -> str:
        """What happened, for an attempt that did not get where it should."""
        async with self.db() as db:
            runs = [
                f"run of {r.agent_id} {r.state} by {r.source}: {r.context.get('data_areas')}"
                f" {str(r.context)[:600]}"
                for r in await db.scalars(select(m.AgentRun))
            ]
            cards = [
                f"card {c.title} {c.status}: {c.payload}"[:700]
                for c in await db.scalars(select(m.ApprovalRequest))
            ]
        told = [
            f"{message.role} to {req.agent_id}: {str(message.content)[:700]}"
            for req in [*self.earlier, *self.model.requests]
            for message in req.messages
            if message.role in ("tool", "assistant")
        ]
        shown = [f"{where}: {text[:900]}" for where, text in self.shown]
        return "\n".join([*runs, *cards, *map(str, self.source.calls), *told, *shown])

    async def close(self) -> None:
        from tests.data_rights.interrogation.map_personal import _unbound

        await _unbound(self)
        await mcp_warm.close_all()
        await mcp_pool.close_all()
        await self.engine.dispose()


def unpacked(raw: bytes) -> list[str]:
    """What the bytes say, also inside an archive or a spreadsheet."""
    if raw[:2] == b"PK":
        with zipfile.ZipFile(io.BytesIO(raw)) as parts:
            return [text for name in parts.namelist() for text in unpacked(parts.read(name))]
    if raw[:2] == b"\x1f\x8b":
        return unpacked(gzip.decompress(raw))
    return [raw.decode("utf-8", "replace")]


def _around(text: str) -> str:
    at = text.find("GEHEIM-4711")
    return text[max(0, at - 160) : at + 80] if at >= 0 else text[:200]


__all__ = ["INVOICES", "TICKETS", "Org"]
