"""One login resolver for agents and the Copilot (unified connections design,
"Resolver order (agents)" and "Resolver order (Copilot direct access)").

Built on a throwaway tool pack and login type, so no vendor is involved."""

from __future__ import annotations

import datetime as dt
import re
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import CheckConstraint, select

from oc8 import config
from oc8 import models as m
from oc8.agent.assistant import get_or_create_assistant
from oc8.agent.control_tools import _create_delegation
from oc8.agent.decision_followup import carry_out_decision
from oc8.authz.permissions import RUN_START
from oc8.capas.discovery import invalidate_discovery_cache
from oc8.capas.manifest import CredentialTypeSpec, SetupFieldSpec
from oc8.collab.flow_context import FLOW_ASKER_KEY
from oc8.collab.intake import route_to_team_lead
from oc8.connections import runtime_env
from oc8.connections.access import (
    ConnectionRequired,
    ToolAccess,
    resolve_direct_access,
    resolve_tool_access,
    trigger_fingerprint,
)
from oc8.connections.acting import ACTING_PERSON_WITHHELD, SOMEONE_ELSES_WORDS
from oc8.connections.integrations import integration_for_connection
from oc8.connections.login import asker_with_own_login, resolve_login
from oc8.connections.read_only import ReadOnlyBridge
from oc8.connections.runtime_env import run_mcp_env
from oc8.credentials import registry
from oc8.credentials.enablement import set_departments
from oc8.credentials.service import update_credential
from oc8.data_rights.asker import Asker, asker_stamp, record_text_author, resolve_asker
from oc8.runtime.intake import enqueue_run
from tests.conftest import AppSessionFactory
from tests.connections.helpers import enable_plugin_row, member
from tests.data_rights.rights import release_agent
from tests.factories import _make_agent

pytestmark = pytest.mark.asyncio

PLUGIN = "test_login_pack"
KEY = "test_login_tool"
TYPE = "test_login"

PLUGIN_TOML = f"""
[plugin]
name = "{PLUGIN}"
label = "Test Login"
version = "1.0.0"
type = "tool_pack"
trust = "first_party"
summary = "A throwaway tool pack whose bridge takes a login"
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
read = ["look"]
modify = ["change"]

[connections.credential_env_fields]
LOGIN_URL = "url"
LOGIN_TOKEN = "token"

[connections.config]
command = "python"
args = ["-m", "bridge"]

[connections.config.env]
LOGIN_MODE = "plain"
"""

CFG: dict[str, Any] = {
    "_plugin_name": PLUGIN,
    "_connection_key": "primary",
    "command": "python",
    "args": ["-m", "bridge"],
    "env": {"LOGIN_MODE": "plain"},
    "secret_env": {},
}

FRAME = {"tools": {KEY: {"enabled": True, "read": True, "modify": True}}}


@pytest.fixture(autouse=True)
def _test_pack(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, _connection_settings: None
) -> Iterator[None]:
    pack = tmp_path / "capas" / PLUGIN
    pack.mkdir(parents=True)
    (pack / "plugin.toml").write_text(PLUGIN_TOML)
    (pack / "tool_pack.toml").write_text(TOOL_PACK_TOML)
    real = config.get_settings().capas_path
    monkeypatch.setenv("OC8_CAPAS_PATH", f"{tmp_path / 'capas'},{real}")
    config.get_settings.cache_clear()
    invalidate_discovery_cache()
    registry.CORE_CREDENTIAL_TYPES[TYPE] = CredentialTypeSpec(
        name=TYPE,
        display_name="Test login",
        fields=[
            SetupFieldSpec(key="url", label="URL", kind="url"),
            SetupFieldSpec(key="token", label="Token", kind="password", required=False),
        ],
    )
    try:
        yield
    finally:
        registry.CORE_CREDENTIAL_TYPES.pop(TYPE, None)
        invalidate_discovery_cache()


# ------------------------------------------------------------------ fixtures


async def _world(
    app_session: AppSessionFactory,
    *,
    context: dict[str, Any] | None = None,
    source: str = "manual",
    department_row: bool = False,
    env: dict[str, str] | None = None,
) -> tuple[m.Agent, uuid.UUID, uuid.UUID, uuid.UUID]:
    """(agent, anna, connection, run). Anna is seated in the agent's department."""
    agent = await _make_agent(app_session)
    anna = await member(app_session, agent.tenant_id, "anna@acme.test")
    async with app_session(agent.tenant_id) as db:
        dept = await db.get(m.Department, agent.department_id)
        assert dept is not None
        dept.frame = FRAME
        conn = m.McpConnection(
            tenant_id=agent.tenant_id,
            name=KEY,
            server_url="",
            transport="stdio",
            connected=True,
            config={**CFG, "env": {**CFG["env"], **(env or {})}},
            department_id=agent.department_id if department_row else None,
        )
        db.add(conn)
        session = m.ChatSession(tenant_id=agent.tenant_id, agent_id=agent.id, member_id=anna)
        db.add(session)
        await db.flush()
        ctx = (
            context
            if context is not None
            else {"originating_operator": "anna@acme.test", "on_behalf_of": "<anna>"}
        )
        ctx = {
            k: (str(session.id) if v == "<session>" else str(anna) if v == "<anna>" else v)
            for k, v in ctx.items()
        }
        run = m.AgentRun(tenant_id=agent.tenant_id, agent_id=agent.id, source=source, context=ctx)
        db.add(run)
        await db.flush()
        conn_id, run_id = conn.id, run.id
    await enable_plugin_row(app_session, agent.tenant_id, PLUGIN)
    return agent, anna, conn_id, run_id


LIVE_CHAT = {
    "originating_operator": "anna@acme.test",
    "for_member": "<anna>",
    "chat_session_id": "<session>",
    "door": "web",
}
TELEGRAM_CHAT = {
    **LIVE_CHAT,
    "door": "messenger",
    "chat_channel": "telegram",
    "chat_channel_external_id": "4711",
}
#: A schedule's run; the trigger is gone, which changes nothing here.
SCHEDULED = {"trigger_id": str(uuid.uuid4())}


async def _login(
    app_session: AppSessionFactory,
    tenant: uuid.UUID,
    *,
    name: str,
    owner: uuid.UUID | None = None,
    url: str = "https://svc.acme.test",
    departments: set[uuid.UUID] | None = None,
    all_departments: bool = False,
) -> uuid.UUID:
    async with app_session(tenant) as db:
        row = m.Credential(
            tenant_id=tenant,
            name=name,
            credential_type=TYPE,
            field_values={"url": url} if url else {},
            secret_refs={},
            owner_member_id=owner,
        )
        db.add(row)
        await db.flush()
        if departments or all_departments:
            await set_departments(
                db, row, department_ids=departments or set(), all_departments=all_departments
            )
        return row.id


async def _access(
    app_session: AppSessionFactory, agent: m.Agent, conn_id: uuid.UUID, run_id: uuid.UUID
) -> ToolAccess:
    async with app_session(agent.tenant_id) as db:
        conn = await db.get(m.McpConnection, conn_id)
        run = await db.get(m.AgentRun, run_id)
        live = await db.get(m.Agent, agent.id)
        assert conn is not None and run is not None and live is not None
        return await resolve_tool_access(db, run=run, agent=live, conn=conn)


async def _department(
    app_session: AppSessionFactory, tenant: uuid.UUID, name: str, frame: dict[str, Any]
) -> uuid.UUID:
    async with app_session(tenant) as db:
        dept = m.Department(tenant_id=tenant, name=name, frame=frame)
        db.add(dept)
        await db.flush()
        return dept.id


# ------------------------------------------------------------------ agents


async def test_fixed_choice_wins_over_department_enablement(
    app_session: AppSessionFactory,
) -> None:
    agent, _anna, conn, run = await _world(app_session)
    await _login(app_session, agent.tenant_id, name="Enabled", departments={agent.department_id})
    chosen = await _login(app_session, agent.tenant_id, name="Chosen")
    async with app_session(agent.tenant_id) as db:
        db.add(
            m.AgentToolAccess(
                tenant_id=agent.tenant_id,
                agent_id=agent.id,
                tool_key=KEY,
                mode="fixed",
                credential_id=chosen,
                set_with_manage=True,
            )
        )
    access = await _access(app_session, agent, conn, run)
    assert (access.kind, access.credential.id) == ("credential", chosen)  # type: ignore[union-attr]


async def test_live_chat_uses_the_persons_own_login(app_session: AppSessionFactory) -> None:
    agent, anna, conn, run = await _world(app_session, context=LIVE_CHAT, source="chat")
    await _login(app_session, agent.tenant_id, name="Dept", departments={agent.department_id})
    own = await _login(app_session, agent.tenant_id, name="Mine", owner=anna)
    access = await _access(app_session, agent, conn, run)
    assert (access.credential.id, access.on_behalf_of) == (own, anna)  # type: ignore[union-attr]


async def test_a_scheduled_run_ignores_the_persons_own_login(
    app_session: AppSessionFactory,
) -> None:
    agent, anna, conn, run = await _world(app_session, source="cron", context=SCHEDULED)
    dept = await _login(
        app_session, agent.tenant_id, name="Dept", departments={agent.department_id}
    )
    await _login(app_session, agent.tenant_id, name="Mine", owner=anna)
    access = await _access(app_session, agent, conn, run)
    assert access.credential.id == dept  # type: ignore[union-attr]


async def _fixed(app_session: AppSessionFactory, agent: m.Agent) -> uuid.UUID:
    """The agent's fixed login, chosen by an administrator."""
    chosen = await _login(app_session, agent.tenant_id, name="Chosen")
    async with app_session(agent.tenant_id) as db:
        db.add(
            m.AgentToolAccess(
                tenant_id=agent.tenant_id,
                agent_id=agent.id,
                tool_key=KEY,
                mode="fixed",
                credential_id=chosen,
                set_with_manage=True,
            )
        )
    return chosen


async def test_the_askers_own_login_beats_the_agents_fixed_one(
    app_session: AppSessionFactory,
) -> None:
    agent, anna, conn, run = await _world(app_session, context=LIVE_CHAT, source="chat")
    chosen = await _fixed(app_session, agent)
    # Without a login of their own, the agent's choice still applies.
    assert (await _access(app_session, agent, conn, run)).credential.id == chosen  # type: ignore[union-attr]
    own = await _login(app_session, agent.tenant_id, name="Mine", owner=anna)
    access = await _access(app_session, agent, conn, run)
    assert (access.credential.id, access.on_behalf_of) == (own, anna)  # type: ignore[union-attr]


async def test_a_released_agent_keeps_its_fixed_login(app_session: AppSessionFactory) -> None:
    agent, anna, conn, run = await _world(app_session, context=LIVE_CHAT, source="chat")
    chosen = await _fixed(app_session, agent)
    own = await _login(app_session, agent.tenant_id, name="Mine", owner=anna)
    async with app_session(agent.tenant_id) as db:
        await release_agent(db, agent, agent.department_id, KEY)
    # Released to a team Anna is not in.
    assert (await _access(app_session, agent, conn, run)).credential.id == own  # type: ignore[union-attr]
    await _may_run(app_session, agent, anna)  # takes a seat there
    assert (await _access(app_session, agent, conn, run)).credential.id == chosen  # type: ignore[union-attr]


async def test_a_partly_released_agent_leaves_the_own_login_first(
    app_session: AppSessionFactory,
) -> None:
    """Released for one area only, its login is for those who have none."""
    agent, anna, conn, run = await _world(app_session, context=LIVE_CHAT, source="chat")
    chosen = await _fixed(app_session, agent)
    await _may_run(app_session, agent, anna)  # takes a seat in the released team
    async with app_session(agent.tenant_id) as db:
        await release_agent(db, agent, agent.department_id, KEY, "sales")
    assert (await _access(app_session, agent, conn, run)).credential.id == chosen  # type: ignore[union-attr]
    own = await _login(app_session, agent.tenant_id, name="Mine", owner=anna)
    access = await _access(app_session, agent, conn, run)
    assert (access.credential.id, access.on_behalf_of) == (own, anna)  # type: ignore[union-attr]


async def test_a_telegram_turn_uses_the_members_own_login(app_session: AppSessionFactory) -> None:
    agent, anna, conn, run = await _world(app_session, context=TELEGRAM_CHAT, source="chat")
    await _fixed(app_session, agent)
    own = await _login(app_session, agent.tenant_id, name="Mine", owner=anna)
    access = await _access(app_session, agent, conn, run)
    assert (access.credential.id, access.on_behalf_of) == (own, anna)  # type: ignore[union-attr]


async def test_a_scheduled_run_keeps_the_fixed_login(app_session: AppSessionFactory) -> None:
    agent, anna, conn, run = await _world(app_session, source="cron", context=SCHEDULED)
    chosen = await _fixed(app_session, agent)
    await _login(app_session, agent.tenant_id, name="Mine", owner=anna)
    assert (await _access(app_session, agent, conn, run)).credential.id == chosen  # type: ignore[union-attr]


async def test_a_turn_whose_person_was_withheld_keeps_the_fixed_login(
    app_session: AppSessionFactory,
) -> None:
    agent, anna, conn, run = await _world(
        app_session,
        context={**LIVE_CHAT, ACTING_PERSON_WITHHELD: SOMEONE_ELSES_WORDS},
        source="chat",
    )
    chosen = await _fixed(app_session, agent)
    await _login(app_session, agent.tenant_id, name="Mine", owner=anna)
    assert (await _access(app_session, agent, conn, run)).credential.id == chosen  # type: ignore[union-attr]


async def test_words_written_into_somebodys_schedule_do_not_lend_the_writers_login(
    app_session: AppSessionFactory,
) -> None:
    """Anna answered a question of a schedule that is not hers: she is the
    asker, but a trigger's run lends only the login of whoever set it up."""
    agent, anna, conn, run = await _world(app_session, source="cron", context=SCHEDULED)
    chosen = await _fixed(app_session, agent)
    await _login(app_session, agent.tenant_id, name="Mine", owner=anna)
    async with app_session(agent.tenant_id) as db:
        row = await db.get(m.AgentRun, run)
        assert row is not None
        await record_text_author(db, row, anna)
        await db.refresh(row)
        assert (await resolve_asker(db, row)).member_id == anna
    assert (await _access(app_session, agent, conn, run)).credential.id == chosen  # type: ignore[union-attr]


# A delegation from a person's live web chat turn, as `_create_delegation`
# writes it: the causal link, the carried chat and door keys, the person.
DELEGATED_FROM_LIVE_CHAT = {
    "task": "look it up",
    "parent_task_id": str(uuid.uuid4()),
    "delegation_depth": 1,
    "parent_run_id": str(uuid.uuid4()),
    "chat_session_id": "<session>",
    "door": "web",
    "originating_operator": "anna@acme.test",
    "on_behalf_of": "<anna>",
}


async def test_a_delegation_from_a_live_web_chat_uses_the_persons_own_login(
    app_session: AppSessionFactory,
) -> None:
    agent, anna, conn, chat_run = await _world(app_session, context=LIVE_CHAT, source="chat")
    await _may_run(app_session, agent, anna)
    await _login(app_session, agent.tenant_id, name="Dept", departments={agent.department_id})
    own = await _login(app_session, agent.tenant_id, name="Mine", owner=anna)
    sub_run = await _delegate_from(app_session, agent, chat_run, 1)
    access = await _access(app_session, agent, conn, sub_run)
    assert (access.credential.id, access.on_behalf_of) == (own, anna)  # type: ignore[union-attr]


async def test_the_persons_own_login_wins_over_the_agents_fixed_one_in_a_delegation(
    app_session: AppSessionFactory,
) -> None:
    agent, anna, conn, chat_run = await _world(app_session, context=LIVE_CHAT, source="chat")
    await _may_run(app_session, agent, anna)
    chosen = await _fixed(app_session, agent)
    own = await _login(app_session, agent.tenant_id, name="Mine", owner=anna)
    sub_run = await _delegate_from(app_session, agent, chat_run, 1)
    assert (await _access(app_session, agent, conn, sub_run)).credential.id == own  # type: ignore[union-attr]
    async with app_session(agent.tenant_id) as db:
        await release_agent(db, agent, agent.department_id, KEY)
    assert (await _access(app_session, agent, conn, sub_run)).credential.id == chosen  # type: ignore[union-attr]


class _Queue:
    async def enqueue(self, *, run_id: uuid.UUID, tenant_id: uuid.UUID) -> None:
        return None


@pytest.fixture
def _no_queue(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("oc8.runtime.intake.get_run_queue", _Queue)


async def _own_trigger(
    app_session: AppSessionFactory, agent: m.Agent, creator: uuid.UUID, *, confirmed: bool
) -> str:
    """A schedule `creator` set up; `confirmed`: for the agent as it is."""
    async with app_session(agent.tenant_id) as db:
        trigger = m.Trigger(
            tenant_id=agent.tenant_id,
            agent_id=agent.id,
            kind="cron",
            cron_expression="0 7 * * *",
            task_text="t",
            created_by_member_id=creator,
        )
        db.add(trigger)
        await db.flush()
        if confirmed:
            trigger.access_fingerprint = await trigger_fingerprint(db, trigger)
        return str(trigger.id)


async def _patch_run(
    app_session: AppSessionFactory,
    agent: m.Agent,
    run_id: uuid.UUID,
    *,
    age: dt.timedelta | None = None,
    source: str | None = None,
    **context: Any,
) -> None:
    async with app_session(agent.tenant_id) as db:
        row = await db.get_one(m.AgentRun, run_id)
        row.context = {**row.context, **context}
        row.source = source or row.source
        if age is not None:
            row.created_at = dt.datetime.now(dt.UTC) - age


@pytest.mark.parametrize("confirmed", [False, True])
@pytest.mark.parametrize("started", ["followup", "event"])
async def test_a_delegation_from_a_triggered_run_needs_the_triggers_consent(
    app_session: AppSessionFactory, started: str, confirmed: bool
) -> None:
    """Anna is the asker and may run the agent; only the consent decides."""
    agent, anna, conn, parent = await _world(app_session, context=LIVE_CHAT, source="chat")
    await _may_run(app_session, agent, anna)
    dept = await _login(
        app_session, agent.tenant_id, name="Dept", departments={agent.department_id}
    )
    own = await _login(app_session, agent.tenant_id, name="Mine", owner=anna)
    trigger = await _own_trigger(app_session, agent, anna, confirmed=confirmed)
    if started == "followup":
        await _patch_run(app_session, agent, parent, followup={"id": "f1", "trigger_id": trigger})
    else:
        async with app_session(agent.tenant_id) as db:
            context = {"trigger_id": trigger, **asker_stamp(Asker("person", anna))}
            run = m.AgentRun(
                tenant_id=agent.tenant_id, agent_id=agent.id, source="event", context=context
            )
            db.add(run)
            await db.flush()
            parent = run.id
    sub_run = await _delegate_from(app_session, agent, parent, 1)
    async with app_session(agent.tenant_id) as db:
        row = await db.get_one(m.AgentRun, sub_run)
        assert (await resolve_asker(db, row)).member_id == anna
    access = await _access(app_session, agent, conn, sub_run)
    assert access.credential.id == (own if confirmed else dept)  # type: ignore[union-attr]


async def _decide(
    app_session: AppSessionFactory, agent: m.Agent, asking: uuid.UUID, by: uuid.UUID
) -> uuid.UUID:
    """The run that carries out a decision `asking` asked for."""
    async with app_session(agent.tenant_id) as db:
        approval = m.ApprovalRequest(
            tenant_id=agent.tenant_id,
            agent_id=agent.id,
            action_type="decision",
            title="refund?",
            status="approved",
            decided_by=by,
            payload={"run_id": str(asking)},
        )
        db.add(approval)
        await db.flush()
        run_id = await carry_out_decision(
            db, approval=approval, decision="approve", reason="", option=None
        )
        assert run_id is not None
        return run_id


async def _hand_over(
    app_session: AppSessionFactory, agent: m.Agent, who: uuid.UUID, trigger: str | None
) -> uuid.UUID:
    """The run of an accepted handoff that `who` raised, or that a flow an
    event of theirs started by `trigger` made."""
    async with app_session(agent.tenant_id) as db:
        dept = await db.get_one(m.Department, agent.department_id)
        dept.team_lead_agent_id = agent.id
        htype = m.HandoffType(tenant_id=agent.tenant_id, name="won", payload_schema={})
        flow_run = m.FlowRun(
            tenant_id=agent.tenant_id,
            flow_version_id=uuid.uuid4(),
            started_by_trigger_id=uuid.UUID(trigger) if trigger else None,
            started_by=who,
            context={FLOW_ASKER_KEY: asker_stamp(Asker("person", who))["asker"]},
        )
        db.add_all([htype, flow_run])
        await db.flush()
        handoff = m.Handoff(
            tenant_id=agent.tenant_id,
            handoff_type_id=htype.id,
            source_department_id=dept.id,
            target_department_id=dept.id,
            status="accepted",
            created_by=(await db.get_one(m.OrgMember, who)).subject_uuid,
            flow_run_id=flow_run.id if trigger else None,
        )
        db.add(handoff)
        await db.flush()
        await route_to_team_lead(db, handoff, tenant_id=agent.tenant_id)
        run = await db.scalar(select(m.AgentRun).where(m.AgentRun.source == "handoff"))
        assert run is not None
        assert (await resolve_asker(db, run)).member_id == who
        return run.id


async def _anna_and_two_logins(
    app_session: AppSessionFactory,
) -> tuple[m.Agent, uuid.UUID, uuid.UUID, uuid.UUID, uuid.UUID, uuid.UUID]:
    """(agent, anna, connection, her chat run, the agent's fixed login, hers).
    She may run the agent."""
    agent, anna, conn, chat = await _world(app_session, context=LIVE_CHAT, source="chat")
    await _may_run(app_session, agent, anna)
    chosen = await _fixed(app_session, agent)
    own = await _login(app_session, agent.tenant_id, name="Mine", owner=anna)
    return agent, anna, conn, chat, chosen, own


@pytest.mark.usefixtures("_no_queue")
@pytest.mark.parametrize("triggered", [False, True], ids=["raised", "triggered-flow"])
@pytest.mark.parametrize("days", [0, 30])
async def test_a_handoff_never_lends_an_own_login(
    app_session: AppSessionFactory, triggered: bool, days: int
) -> None:
    """Somebody else shapes and accepts it; so do the runs it leads to."""
    agent, anna, conn, _chat, chosen, _own = await _anna_and_two_logins(app_session)
    trigger = await _own_trigger(app_session, agent, anna, confirmed=True) if triggered else None
    run = await _hand_over(app_session, agent, anna, trigger)
    await _patch_run(app_session, agent, run, age=dt.timedelta(days=days))
    for each in (
        run,
        await _delegate_from(app_session, agent, run, 1),
        await _decide(app_session, agent, run, anna),
    ):
        # The run it goes back to decides, not only the marker it carries.
        await _patch_run(app_session, agent, each, **{ACTING_PERSON_WITHHELD: None})
        access = await _access(app_session, agent, conn, each)
        assert access.credential.id == chosen  # type: ignore[union-attr]


@pytest.mark.usefixtures("_no_queue")
@pytest.mark.parametrize("hours", [0, 25])
@pytest.mark.parametrize("via", ["asked", "delegated-first", "delegated-after", "decided-twice"])
async def test_a_decision_lends_the_own_login_for_a_day_from_where_the_work_began(
    app_session: AppSessionFactory, via: str, hours: int
) -> None:
    agent, anna, conn, chat, chosen, own = await _anna_and_two_logins(app_session)
    # Only the first run is old: the ones after it began just now.
    await _patch_run(app_session, agent, chat, age=dt.timedelta(hours=hours))
    asking = await _delegate_from(app_session, agent, chat, 1) if via == "delegated-first" else chat
    run = await _decide(app_session, agent, asking, anna)
    if via == "delegated-after":
        run = await _delegate_from(app_session, agent, run, 1)
    if via == "decided-twice":
        run = await _decide(app_session, agent, run, anna)
    access = await _access(app_session, agent, conn, run)
    assert access.credential.id == (chosen if hours else own)  # type: ignore[union-attr]


@pytest.mark.usefixtures("_no_queue")
async def test_a_decision_needs_the_right_to_run_the_agent(app_session: AppSessionFactory) -> None:
    agent, anna, conn, chat = await _world(app_session, context=LIVE_CHAT, source="chat")
    chosen = await _fixed(app_session, agent)
    await _login(app_session, agent.tenant_id, name="Mine", owner=anna)
    run = await _decide(app_session, agent, chat, anna)
    assert (await _access(app_session, agent, conn, run)).credential.id == chosen  # type: ignore[union-attr]


@pytest.mark.usefixtures("_no_queue")
@pytest.mark.parametrize("confirmed", [False, True])
async def test_a_decision_from_a_triggered_run_needs_the_triggers_consent(
    app_session: AppSessionFactory, confirmed: bool
) -> None:
    """Told by the run it began with, whatever the decision's run carries."""
    agent, anna, conn, chat, chosen, own = await _anna_and_two_logins(app_session)
    trigger = await _own_trigger(app_session, agent, anna, confirmed=confirmed)
    await _patch_run(app_session, agent, chat, followup={"id": "f1", "trigger_id": trigger})
    run = await _decide(app_session, agent, chat, anna)
    await _patch_run(app_session, agent, run, trigger_id=None)
    access = await _access(app_session, agent, conn, run)
    assert access.credential.id == (own if confirmed else chosen)  # type: ignore[union-attr]


@pytest.mark.usefixtures("_no_queue")
@pytest.mark.parametrize("lost", ["gone", "unsaid", "malformed", "itself"])
async def test_a_decision_nobody_can_trace_lends_nothing(
    app_session: AppSessionFactory, lost: str
) -> None:
    agent, anna, conn, chat, chosen, _own = await _anna_and_two_logins(app_session)
    run = await _decide(app_session, agent, chat, anna)
    link = {"gone": str(uuid.uuid4()), "unsaid": None, "malformed": "x", "itself": str(run)}
    await _patch_run(app_session, agent, run, decision_of_run_id=link[lost])
    assert (await _access(app_session, agent, conn, run)).credential.id == chosen  # type: ignore[union-attr]


@pytest.mark.usefixtures("_no_queue")
async def test_only_a_decisions_run_says_whose_question_it_answers(
    app_session: AppSessionFactory,
) -> None:
    agent, _anna, _conn, chat = await _world(app_session, context=LIVE_CHAT, source="chat")
    async with app_session(agent.tenant_id) as db:
        run, _ = await enqueue_run(
            db,
            tenant_id=agent.tenant_id,
            agent_id=agent.id,
            context={"task": "t", "decision_of_run_id": str(chat)},
            source="manual",
        )
        assert "decision_of_run_id" not in run.context


#: Whether a run of each source, started by or for Anna just now and with no
#: other run behind it, may work on her own login.
LENDS = {
    "manual": True,
    "chat": True,
    "flow": True,
    "batch": True,
    # Only with the consent of the trigger, and these name none.
    "cron": False,
    "event": False,
    "webhook": False,
    # Only from the run it goes back to, and these name none.
    "delegation": False,
    "decision": False,
    "handoff": False,
    "rehearsal": False,
    # One nobody has decided about yet.
    "imported": False,
}


async def test_every_source_is_decided_on() -> None:
    [check] = [
        c
        for c in m.AgentRun.__table_args__
        if isinstance(c, CheckConstraint) and "source" in str(c.sqltext)
    ]
    known = set(re.findall(r"'(\w+)'", str(check.sqltext)))
    assert known == set(LENDS) - {"imported"}


@pytest.mark.parametrize("source", LENDS)
async def test_a_run_lends_the_own_login_by_its_source(
    app_session: AppSessionFactory, source: str
) -> None:
    agent, anna, _conn, chat = await _world(app_session, context=LIVE_CHAT, source="chat")
    await _may_run(app_session, agent, anna)
    async with app_session(agent.tenant_id) as db:
        context = (await db.get_one(m.AgentRun, chat)).context
        if source != "chat":
            context = {"originating_operator": "anna@acme.test", "on_behalf_of": str(anna)}
        # Not stored: the table knows the known sources only.
        run = m.AgentRun(
            id=uuid.uuid4(),
            tenant_id=agent.tenant_id,
            agent_id=agent.id,
            source=source,
            context=context,
        )
        lent = await asker_with_own_login(db, run, Asker("person", anna))
    assert lent == (anna if LENDS[source] else None)


async def test_a_delegation_without_its_causal_link_does_not_use_the_persons_own_login(
    app_session: AppSessionFactory,
) -> None:
    ctx = {k: v for k, v in DELEGATED_FROM_LIVE_CHAT.items() if k != "parent_run_id"}
    agent, anna, conn, run = await _world(app_session, context=ctx, source="delegation")
    dept = await _login(
        app_session, agent.tenant_id, name="Dept", departments={agent.department_id}
    )
    await _login(app_session, agent.tenant_id, name="Mine", owner=anna)
    access = await _access(app_session, agent, conn, run)
    assert access.credential.id == dept  # type: ignore[union-attr]


async def test_a_delegation_acting_for_nobody_does_not_use_any_own_login(
    app_session: AppSessionFactory,
) -> None:
    ctx = {k: v for k, v in DELEGATED_FROM_LIVE_CHAT.items() if k != "on_behalf_of"}
    ctx[ACTING_PERSON_WITHHELD] = SOMEONE_ELSES_WORDS
    agent, anna, conn, run = await _world(app_session, context=ctx, source="delegation")
    dept = await _login(
        app_session, agent.tenant_id, name="Dept", departments={agent.department_id}
    )
    await _login(app_session, agent.tenant_id, name="Mine", owner=anna)
    access = await _access(app_session, agent, conn, run)
    assert (access.credential.id, access.on_behalf_of) == (dept, None)  # type: ignore[union-attr]


async def _may_run(app_session: AppSessionFactory, agent: m.Agent, who: uuid.UUID) -> None:
    """Give `who` a role that may start runs, and a seat in the agent's
    department (`member_may_run_agent`)."""
    async with app_session(agent.tenant_id) as db:
        role = m.Role(tenant_id=agent.tenant_id, name=f"r-{uuid.uuid4().hex[:8]}", kind="human")
        db.add(role)
        await db.flush()
        db.add(m.RolePermission(tenant_id=agent.tenant_id, role_id=role.id, permission=RUN_START))
        row = await db.get(m.OrgMember, who)
        assert row is not None
        row.role_id = role.id
        db.add(
            m.OrgMemberDepartment(
                tenant_id=agent.tenant_id,
                member_id=who,
                department_id=agent.department_id,
                seat_role="dept_viewer",
            )
        )


async def _task(db: Any, agent: m.Agent) -> m.Task:
    task = m.Task(
        tenant_id=agent.tenant_id,
        department_id=agent.department_id,
        assigned_agent_id=agent.id,
        title="look it up",
    )
    db.add(task)
    await db.flush()
    return task


async def _delegate_from(
    app_session: AppSessionFactory, agent: m.Agent, parent_run_id: uuid.UUID, hops: int
) -> uuid.UUID:
    """Delegate `hops` times down from `parent_run_id` along the real
    delegation path (`_create_delegation`); the last sub-run's id."""
    async with app_session(agent.tenant_id) as db:
        current = await db.get(m.AgentRun, parent_run_id)
        live = await db.get(m.Agent, agent.id)
        assert current is not None and live is not None
        if current.task_id is None:
            current.task_id = (await _task(db, agent)).id
        task = await db.get(m.Task, current.task_id)
        assert task is not None
        for _ in range(hops):
            current = await _create_delegation(
                db,
                tenant_id=agent.tenant_id,
                task=task,
                executing_run=current,
                target=live,
                task_text="look it up",
                mcp_conn=None,
            )
        return current.id


@pytest.mark.parametrize("hops", [1, 2], ids=["delegation", "nested"])
async def test_a_nested_delegation_from_a_live_web_chat_uses_the_persons_own_login(
    app_session: AppSessionFactory, hops: int
) -> None:
    agent, anna, conn, chat_run = await _world(app_session, context=LIVE_CHAT, source="chat")
    await _may_run(app_session, agent, anna)
    await _login(app_session, agent.tenant_id, name="Dept", departments={agent.department_id})
    own = await _login(app_session, agent.tenant_id, name="Mine", owner=anna)
    sub_run = await _delegate_from(app_session, agent, chat_run, hops)
    access = await _access(app_session, agent, conn, sub_run)
    assert (access.credential.id, access.on_behalf_of) == (own, anna)  # type: ignore[union-attr]


async def test_a_delegation_from_a_messenger_chat_turn_uses_the_persons_own_login(
    app_session: AppSessionFactory,
) -> None:
    """Through the real delegation path: a member on a messenger is as much
    the asker as on the web."""
    agent, anna, conn, chat_run = await _world(app_session, context=TELEGRAM_CHAT, source="chat")
    await _may_run(app_session, agent, anna)
    await _login(app_session, agent.tenant_id, name="Dept", departments={agent.department_id})
    own = await _login(app_session, agent.tenant_id, name="Mine", owner=anna)
    sub_run = await _delegate_from(app_session, agent, chat_run, 2)
    access = await _access(app_session, agent, conn, sub_run)
    assert (access.credential.id, access.on_behalf_of) == (own, anna)  # type: ignore[union-attr]


async def test_a_delegation_whose_chain_does_not_reach_a_live_web_turn_uses_no_own_login(
    app_session: AppSessionFactory,
) -> None:
    """Every carried key forged to look live, but `parent_run_id` names no
    run: the server-side chain decides, not the keys."""
    agent, anna, conn, run = await _world(
        app_session, context=DELEGATED_FROM_LIVE_CHAT, source="delegation"
    )
    await _may_run(app_session, agent, anna)
    dept = await _login(
        app_session, agent.tenant_id, name="Dept", departments={agent.department_id}
    )
    await _login(app_session, agent.tenant_id, name="Mine", owner=anna)
    access = await _access(app_session, agent, conn, run)
    assert access.credential.id == dept  # type: ignore[union-attr]


async def test_a_delegation_from_a_web_turn_older_than_a_day_uses_no_own_login(
    app_session: AppSessionFactory,
) -> None:
    agent, anna, conn, chat_run = await _world(app_session, context=LIVE_CHAT, source="chat")
    await _may_run(app_session, agent, anna)
    dept = await _login(
        app_session, agent.tenant_id, name="Dept", departments={agent.department_id}
    )
    await _login(app_session, agent.tenant_id, name="Mine", owner=anna)
    async with app_session(agent.tenant_id) as db:
        root = await db.get(m.AgentRun, chat_run)
        assert root is not None
        root.created_at = dt.datetime.now(dt.UTC) - dt.timedelta(hours=25)
    sub_run = await _delegate_from(app_session, agent, chat_run, 1)
    access = await _access(app_session, agent, conn, sub_run)
    assert access.credential.id == dept  # type: ignore[union-attr]


async def test_a_delegation_to_an_agent_the_person_may_not_run_uses_no_own_login(
    app_session: AppSessionFactory,
) -> None:
    agent, anna, conn, chat_run = await _world(app_session, context=LIVE_CHAT, source="chat")
    # No `_may_run`: anna holds no role that starts runs.
    dept = await _login(
        app_session, agent.tenant_id, name="Dept", departments={agent.department_id}
    )
    await _login(app_session, agent.tenant_id, name="Mine", owner=anna)
    sub_run = await _delegate_from(app_session, agent, chat_run, 1)
    access = await _access(app_session, agent, conn, sub_run)
    assert access.credential.id == dept  # type: ignore[union-attr]


async def test_a_delegation_from_another_persons_web_turn_uses_no_own_login(
    app_session: AppSessionFactory,
) -> None:
    """Ben's web turn delegates; the sub-run claims to act for Anna. Her own
    login is not lent: the chain's root is not her turn."""
    agent, anna, conn, chat_run = await _world(
        app_session,
        context={**LIVE_CHAT, "originating_operator": "ben@acme.test"},
        source="chat",
    )
    ben = await member(app_session, agent.tenant_id, "ben@acme.test")
    await _may_run(app_session, agent, anna)
    async with app_session(agent.tenant_id) as db:
        root = await db.get(m.AgentRun, chat_run)
        assert root is not None
        session = await db.get(m.ChatSession, uuid.UUID(root.context["chat_session_id"]))
        assert session is not None
        session.member_id = ben
        root.context = {**root.context, "for_member": str(ben)}
    dept = await _login(
        app_session, agent.tenant_id, name="Dept", departments={agent.department_id}
    )
    await _login(app_session, agent.tenant_id, name="Mine", owner=anna)
    sub_run = await _delegate_from(app_session, agent, chat_run, 1)
    async with app_session(agent.tenant_id) as db:
        row = await db.get(m.AgentRun, sub_run)
        assert row is not None and row.context["on_behalf_of"] == str(ben)
        row.context = {**row.context, "on_behalf_of": str(anna)}
    access = await _access(app_session, agent, conn, sub_run)
    assert (access.credential.id, access.on_behalf_of) == (dept, anna)  # type: ignore[union-attr]


async def test_a_delegation_after_a_wake_up_of_a_live_turn_uses_the_persons_own_login(
    app_session: AppSessionFactory,
) -> None:
    """Web turn -> delegation -> the lead's wake-up with its result -> a
    further delegation: the wake-up is a hop on the way to the web turn."""
    agent, anna, conn, chat_run = await _world(app_session, context=LIVE_CHAT, source="chat")
    await _may_run(app_session, agent, anna)
    await _login(app_session, agent.tenant_id, name="Dept", departments={agent.department_id})
    own = await _login(app_session, agent.tenant_id, name="Mine", owner=anna)
    first = await _delegate_from(app_session, agent, chat_run, 1)
    async with app_session(agent.tenant_id) as db:
        root = await db.get(m.AgentRun, chat_run)
        assert root is not None
        wake = m.AgentRun(
            tenant_id=agent.tenant_id,
            agent_id=agent.id,
            task_id=root.task_id,
            source="chat",
            context={
                "task": "Sub-task completed.",
                "parent_task_id": str(root.task_id),
                "delegation_depth": 1,
                "wake_of_run_id": str(first),
                "chat_session_id": root.context["chat_session_id"],
                "door": "web",
                "on_behalf_of": str(anna),
                "for_person": "anna@acme.test",
                "for_member": str(anna),
            },
        )
        db.add(wake)
        await db.flush()
        wake_id = wake.id
    sub_run = await _delegate_from(app_session, agent, wake_id, 1)
    access = await _access(app_session, agent, conn, sub_run)
    assert (access.credential.id, access.on_behalf_of) == (own, anna)  # type: ignore[union-attr]


async def test_the_login_enabled_for_the_agents_department_is_used(
    app_session: AppSessionFactory,
) -> None:
    agent, _anna, conn, run = await _world(app_session)
    other = await _department(app_session, agent.tenant_id, "Other", FRAME)
    await _login(app_session, agent.tenant_id, name="Other's", departments={other})
    mine = await _login(
        app_session, agent.tenant_id, name="Ours", departments={agent.department_id}
    )
    access = await _access(app_session, agent, conn, run)
    assert (access.kind, access.credential.id) == ("credential", mine)  # type: ignore[union-attr]
    async with app_session(agent.tenant_id) as db:
        conn_row = await db.get(m.McpConnection, conn)
        live = await db.get(m.Agent, agent.id)
        assert conn_row is not None and live is not None
        integration = integration_for_connection(conn_row)
        assert integration is not None
        choice = await resolve_login(
            db,
            agent=live,
            integration=integration,
            conn=conn_row,
            live_member_id=None,
            department_ids=[agent.department_id],
            right="read",
        )
    assert (choice.source, choice.credential.id) == ("department", mine)  # type: ignore[union-attr]


async def test_two_enabled_logins_without_a_choice_are_ambiguous(
    app_session: AppSessionFactory,
) -> None:
    agent, _anna, conn, run = await _world(app_session)
    await _login(app_session, agent.tenant_id, name="One", departments={agent.department_id})
    await _login(app_session, agent.tenant_id, name="Two", departments={agent.department_id})
    with pytest.raises(ConnectionRequired) as exc:
        await _access(app_session, agent, conn, run)
    assert exc.value.reason == "ambiguous"
    assert str(exc.value) == (
        "connection_required: Several Test Login logins are enabled for this department "
        "and the agent has none chosen."
    )


async def test_a_direct_department_choice_wins_over_an_all_departments_login(
    app_session: AppSessionFactory,
) -> None:
    """A login chosen for the department itself beats one enabled for all
    departments; only two of the same kind are ambiguous."""
    agent, _anna, conn, run = await _world(app_session)
    await _login(app_session, agent.tenant_id, name="Everyone", all_departments=True)
    ours = await _login(
        app_session, agent.tenant_id, name="Ours", departments={agent.department_id}
    )
    access = await _access(app_session, agent, conn, run)
    assert access.credential.id == ours  # type: ignore[union-attr]
    await _login(app_session, agent.tenant_id, name="Everyone too", all_departments=True)
    access = await _access(app_session, agent, conn, run)
    assert access.credential.id == ours  # type: ignore[union-attr]


async def test_two_all_departments_logins_are_ambiguous(
    app_session: AppSessionFactory,
) -> None:
    agent, _anna, conn, run = await _world(app_session)
    await _login(app_session, agent.tenant_id, name="One", all_departments=True)
    await _login(app_session, agent.tenant_id, name="Two", all_departments=True)
    with pytest.raises(ConnectionRequired) as exc:
        await _access(app_session, agent, conn, run)
    assert exc.value.reason == "ambiguous"


async def test_single_organisation_login_is_used_when_nothing_is_enabled(
    app_session: AppSessionFactory,
) -> None:
    agent, _anna, conn, run = await _world(app_session)
    only = await _login(app_session, agent.tenant_id, name="Only")
    access = await _access(app_session, agent, conn, run)
    assert access.credential.id == only  # type: ignore[union-attr]


async def test_an_enabled_login_of_another_department_is_not_used(
    app_session: AppSessionFactory,
) -> None:
    agent, _anna, conn, run = await _world(app_session)
    other = await _department(app_session, agent.tenant_id, "Other", FRAME)
    # The tenant's only login, but enabled for another department: step 4
    # (single organisation login) no longer applies once enablement is used.
    await _login(app_session, agent.tenant_id, name="Other's", departments={other})
    with pytest.raises(ConnectionRequired) as exc:
        await _access(app_session, agent, conn, run)
    assert exc.value.reason == "not_configured"


async def test_unconsolidated_department_row_still_serves_its_agents(
    app_session: AppSessionFactory,
) -> None:
    agent, _anna, conn, run = await _world(
        app_session, department_row=True, env={"LOGIN_URL": "https://copied.acme.test"}
    )
    other = await _department(app_session, agent.tenant_id, "Other", FRAME)
    await _login(app_session, agent.tenant_id, name="Other's", departments={other})
    access = await _access(app_session, agent, conn, run)
    assert access.kind == "legacy"
    async with app_session(agent.tenant_id) as db:
        conn_row = await db.get(m.McpConnection, conn)
        live = await db.get(m.Agent, agent.id)
        assert conn_row is not None and live is not None
        integration = integration_for_connection(conn_row)
        assert integration is not None
        choice = await resolve_login(
            db,
            agent=live,
            integration=integration,
            conn=conn_row,
            live_member_id=None,
            department_ids=[agent.department_id],
            right="read",
        )
    assert (choice.source, choice.legacy_conn.id) == ("legacy", conn)  # type: ignore[union-attr]


# ------------------------------------------------------------------ launch


async def test_an_incomplete_login_is_reported_not_started(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    started: list[Any] = []

    async def _never(*args: Any, **kwargs: Any) -> dict[str, str]:
        started.append(kwargs)
        return {}

    monkeypatch.setattr(runtime_env, "resolve_mcp_env", _never)
    agent, _anna, conn, run = await _world(app_session)
    await _login(
        app_session, agent.tenant_id, name="Empty", url="", departments={agent.department_id}
    )
    ctx: dict[str, Any] = {}
    async with app_session(agent.tenant_id) as db:
        run_row = await db.get(m.AgentRun, run)
        conn_row = await db.get(m.McpConnection, conn)
        assert run_row is not None and conn_row is not None
        with pytest.raises(ConnectionRequired) as call:
            await run_mcp_env(db, run=run_row, conn=conn_row, tool="look", ctx=ctx)
        with pytest.raises(ConnectionRequired) as listing:
            await run_mcp_env(db, run=run_row, conn=conn_row, listing=True)
    assert (call.value.reason, call.value.missing) == ("incomplete", ["url"])
    assert listing.value.reason == "incomplete"
    assert ctx["connection_required"]["missing"] == ["url"]
    assert str(call.value) == (
        "connection_required: The Test Login login is incomplete: url missing. "
        "Ask an admin to complete it under Settings → Connections."
    )
    assert started == []  # no bridge, not even a listing one without its login


async def test_editing_a_login_reaches_the_next_bridge_start(
    app_session: AppSessionFactory,
) -> None:
    agent, _anna, conn, run = await _world(app_session)
    login = await _login(
        app_session,
        agent.tenant_id,
        name="Ours",
        url="https://before.acme.test",
        departments={agent.department_id},
    )

    async def _launch() -> dict[str, str]:
        async with app_session(agent.tenant_id) as db:
            run_row = await db.get(m.AgentRun, run)
            conn_row = await db.get(m.McpConnection, conn)
            assert run_row is not None and conn_row is not None
            return (await run_mcp_env(db, run=run_row, conn=conn_row, tool="look")).env

    assert (await _launch())["LOGIN_URL"] == "https://before.acme.test"
    async with app_session(agent.tenant_id) as db:
        await update_credential(
            db,
            tenant_id=agent.tenant_id,
            credential_id=login,
            field_values={"url": "https://after.acme.test"},
        )
    assert (await _launch())["LOGIN_URL"] == "https://after.acme.test"


# ------------------------------------------------------------------ Copilot


async def test_copilot_write_needs_a_department_granting_modify(
    app_session: AppSessionFactory,
) -> None:
    tenant = uuid.uuid4()
    anna = await member(app_session, tenant, "anna@acme.test")
    reading = await _department(
        app_session,
        tenant,
        "Reading",
        {"tools": {KEY: {"enabled": True, "read": True, "modify": False}}},
    )
    async with app_session(tenant) as db:
        await get_or_create_assistant(db, tenant_id=tenant)
        db.add(
            m.OrgMemberDepartment(
                tenant_id=tenant, member_id=anna, department_id=reading, seat_role="dept_viewer"
            )
        )
        conn = m.McpConnection(
            tenant_id=tenant,
            name=KEY,
            server_url="",
            transport="stdio",
            connected=True,
            config=dict(CFG),
        )
        db.add(conn)
        await db.flush()
        conn_id = conn.id
    await enable_plugin_row(app_session, tenant, PLUGIN)
    read_login = await _login(app_session, tenant, name="Read", departments={reading})

    async def _direct(right: str) -> ToolAccess:
        async with app_session(tenant) as db:
            row = await db.get(m.McpConnection, conn_id)
            assert row is not None
            return await resolve_direct_access(
                db,
                member_id=anna,
                conn=row,
                right=right,  # type: ignore[arg-type]
            )

    assert (await _direct("read")).credential.id == read_login  # type: ignore[union-attr]
    with pytest.raises(ConnectionRequired):
        # The reading department's login does not lend itself to a write.
        await _direct("modify")
    writing = await _department(app_session, tenant, "Writing", FRAME)
    async with app_session(tenant) as db:
        db.add(
            m.OrgMemberDepartment(
                tenant_id=tenant, member_id=anna, department_id=writing, seat_role="dept_viewer"
            )
        )
    write_login = await _login(app_session, tenant, name="Write", departments={writing})
    access = await _direct("modify")
    assert (access.credential.id, access.on_behalf_of) == (write_login, anna)  # type: ignore[union-attr]


async def _copilot_run(
    app_session: AppSessionFactory, *, seats: dict[str, dict[str, Any]]
) -> tuple[uuid.UUID, uuid.UUID, dict[str, uuid.UUID], uuid.UUID, uuid.UUID]:
    """A live Copilot web turn of Anna's holding a direct-access grant for the
    tool. `seats`: department name -> frame; Anna sits in each. Returns
    (tenant, anna, department ids by name, connection, run)."""
    tenant = uuid.uuid4()
    anna = await member(app_session, tenant, "anna@acme.test")
    departments = {
        name: await _department(app_session, tenant, name, frame) for name, frame in seats.items()
    }
    async with app_session(tenant) as db:
        copilot = await get_or_create_assistant(db, tenant_id=tenant)
        for dept in departments.values():
            db.add(
                m.OrgMemberDepartment(
                    tenant_id=tenant, member_id=anna, department_id=dept, seat_role="dept_viewer"
                )
            )
        conn = m.McpConnection(
            tenant_id=tenant,
            name=KEY,
            server_url="",
            transport="stdio",
            connected=True,
            config=dict(CFG),
        )
        session = m.ChatSession(tenant_id=tenant, agent_id=copilot.id, member_id=anna)
        db.add_all([conn, session])
        await db.flush()
        approval = m.ApprovalRequest(
            tenant_id=tenant,
            agent_id=copilot.id,
            action_type="direct_access",
            title="t",
            status="approved",
            payload={},
        )
        db.add(approval)
        await db.flush()
        db.add(
            m.DirectAccessGrant(
                tenant_id=tenant,
                chat_session_id=session.id,
                member_id=anna,
                tool_key=KEY,
                approval_id=approval.id,
            )
        )
        run = m.AgentRun(
            tenant_id=tenant,
            agent_id=copilot.id,
            source="chat",
            context={"chat_session_id": str(session.id), "door": "web", "on_behalf_of": str(anna)},
        )
        db.add(run)
        await db.flush()
        conn_id, run_id = conn.id, run.id
    await enable_plugin_row(app_session, tenant, PLUGIN)
    return tenant, anna, departments, conn_id, run_id


READ_ONLY = {"tools": {KEY: {"enabled": True, "read": True, "modify": False}}}


class _FakeSession:
    def __init__(self) -> None:
        self.tools = [type("T", (), {"name": n})() for n in ("look", "change")]
        self.calls: list[str] = []

    async def __aenter__(self) -> _FakeSession:
        return self

    async def __aexit__(self, *exc: Any) -> None:
        return None

    async def call(self, name: str, arguments: dict[str, Any]) -> str:
        self.calls.append(name)
        return "ok"


async def test_copilot_cannot_write_through_a_login_resolved_for_reading(
    app_session: AppSessionFactory,
) -> None:
    tenant, _anna, depts, conn, run = await _copilot_run(app_session, seats={"Reading": READ_ONLY})
    read_login = await _login(app_session, tenant, name="Read", departments={depts["Reading"]})
    async with app_session(tenant) as db:
        run_row = await db.get(m.AgentRun, run)
        conn_row = await db.get(m.McpConnection, conn)
        assert run_row is not None and conn_row is not None
        # The whole-run bridge falls back to the reading department's login,
        # and says it was resolved for reading only.
        bridge = await run_mcp_env(db, run=run_row, conn=conn_row, tool="*")
        assert (bridge.env["LOGIN_URL"], bridge.right) == ("https://svc.acme.test", "read")
        # A single write call is resolved for modify: nothing lends it a login.
        with pytest.raises(ConnectionRequired):
            await run_mcp_env(db, run=run_row, conn=conn_row, tool="change")
        assert (await run_mcp_env(db, run=run_row, conn=conn_row, tool="look")).right == "read"
        inner = _FakeSession()
        async with ReadOnlyBridge(inner, conn_row) as session:
            assert [t.name for t in session.tools] == ["look"]
            assert await session.call("look", {}) == "ok"
            with pytest.raises(ConnectionRequired) as refused:
                await session.call("change", {})
    assert refused.value.reason == "read_only"
    assert inner.calls == ["look"]  # the write never reached the bridge
    assert read_login


async def test_a_whole_run_bridge_resolves_with_modify_when_the_tool_can_write(
    app_session: AppSessionFactory,
) -> None:
    tenant, _anna, depts, conn, run = await _copilot_run(
        app_session, seats={"Reading": READ_ONLY, "Writing": FRAME}
    )
    await _login(
        app_session,
        tenant,
        name="Read",
        url="https://read.acme.test",
        departments={depts["Reading"]},
    )
    await _login(
        app_session,
        tenant,
        name="Write",
        url="https://write.acme.test",
        departments={depts["Writing"]},
    )
    async with app_session(tenant) as db:
        run_row = await db.get(m.AgentRun, run)
        conn_row = await db.get(m.McpConnection, conn)
        assert run_row is not None and conn_row is not None
        bridge = await run_mcp_env(db, run=run_row, conn=conn_row, tool="*")
    assert (bridge.env["LOGIN_URL"], bridge.right) == ("https://write.acme.test", "modify")


async def test_listing_without_a_login_does_not_ask_for_a_connection(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    started: list[Any] = []

    async def _never(*args: Any, **kwargs: Any) -> dict[str, str]:
        started.append(kwargs)
        return {}

    monkeypatch.setattr(runtime_env, "resolve_mcp_env", _never)
    agent, _anna, conn, run = await _world(app_session)  # no login at all
    async with app_session(agent.tenant_id) as db:
        run_row = await db.get(m.AgentRun, run)
        conn_row = await db.get(m.McpConnection, conn)
        assert run_row is not None and conn_row is not None
        with pytest.raises(ConnectionRequired) as listing:
            await run_mcp_env(db, run=run_row, conn=conn_row, listing=True)
    assert listing.value.reason == "not_configured"
    assert started == []  # no bridge
    async with app_session(agent.tenant_id) as db:
        run_row = await db.get(m.AgentRun, run)
        assert run_row is not None
        assert "connection_required" not in (run_row.context or {})
        conn_row = await db.get(m.McpConnection, conn)
        assert conn_row is not None
        # Only an actual call asks for the connection.
        with pytest.raises(ConnectionRequired):
            await run_mcp_env(db, run=run_row, conn=conn_row, tool="look")
    async with app_session(agent.tenant_id) as db:
        run_row = await db.get(m.AgentRun, run)
        assert run_row is not None
        assert run_row.context["connection_required"]["reason"] == "not_configured"


INCOMPLETE_LINE = (
    "connection_required: The Test Login login is incomplete: url missing. "
    "Ask an admin to complete it under Settings → Connections."
)


async def test_listing_records_a_notice_not_a_connection_prompt(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An incomplete (or ambiguous) login is an admin's configuration error:
    a listing records a quiet notice on the run naming the tool -- never the
    connect prompt a call raises."""

    async def _never(*args: Any, **kwargs: Any) -> dict[str, str]:
        raise AssertionError("no bridge for an incomplete login")

    monkeypatch.setattr(runtime_env, "resolve_mcp_env", _never)
    agent, _anna, conn, run = await _world(app_session)
    await _login(
        app_session, agent.tenant_id, name="Empty", url="", departments={agent.department_id}
    )
    async with app_session(agent.tenant_id) as db:
        run_row = await db.get(m.AgentRun, run)
        conn_row = await db.get(m.McpConnection, conn)
        assert run_row is not None and conn_row is not None
        for _ in range(2):  # a second listing does not repeat it
            with pytest.raises(ConnectionRequired):
                await run_mcp_env(db, run=run_row, conn=conn_row, listing=True)
    async with app_session(agent.tenant_id) as db:
        run_row = await db.get(m.AgentRun, run)
        assert run_row is not None
        assert "connection_required" not in run_row.context
        assert run_row.context["tool_notices"] == [
            {
                "tool": KEY,
                "integration": "test_login_pack",
                "label": "Test Login",
                "reason": "incomplete",
                "missing": ["url"],
            }
        ]


async def test_listing_without_any_login_records_no_notice(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    agent, _anna, conn, run = await _world(app_session)  # no login at all
    async with app_session(agent.tenant_id) as db:
        run_row = await db.get(m.AgentRun, run)
        conn_row = await db.get(m.McpConnection, conn)
        assert run_row is not None and conn_row is not None
        with pytest.raises(ConnectionRequired):
            await run_mcp_env(db, run=run_row, conn=conn_row, listing=True)
    async with app_session(agent.tenant_id) as db:
        run_row = await db.get(m.AgentRun, run)
        assert run_row is not None
        assert "tool_notices" not in (run_row.context or {})


async def test_an_incomplete_login_is_named_to_the_model_in_isolated_runtimes(
    app_session: AppSessionFactory,
) -> None:
    """Both isolated runtimes tell the model, in one line, why the tool is
    missing: the step endpoint's listing note and the gateway's
    `initialize` instructions -- the same words a call would raise."""
    from oc8.agent.offering import connection_notes
    from oc8.api.mcp_gateway import _initialize_result
    from oc8.api.v1.internal_agent import _discover_connection_tools

    agent, _anna, conn, run = await _world(app_session)
    await _login(
        app_session, agent.tenant_id, name="Empty", url="", departments={agent.department_id}
    )
    async with app_session(agent.tenant_id) as db:
        dept = await db.get(m.Department, agent.department_id)
        assert dept is not None
        dept.frame = FRAME
    async with app_session(agent.tenant_id) as db:
        run_row = await db.get(m.AgentRun, run)
        conn_row = await db.get(m.McpConnection, conn)
        live = await db.get(m.Agent, agent.id)
        dept = await db.get(m.Department, agent.department_id)
        assert run_row is not None and conn_row is not None and live is not None
        schemas, _routes, unavailable, _res, _prompts = await _discover_connection_tools(
            db, run=run_row, agent=live, dept=dept, conns=[conn_row], pinned={"narrowing": {}}
        )
        assert schemas == []
        assert connection_notes(unavailable) == [INCOMPLETE_LINE]
        result = await _initialize_result(db, run=run_row, agent=live, dept=dept, conns=[conn_row])
    assert result["instructions"] == INCOMPLETE_LINE


async def test_an_ambiguous_login_joins_the_run_and_is_named(
    app_session: AppSessionFactory,
) -> None:
    """Several logins and none chosen: the tool is not dropped before its
    listing, which then names the problem."""
    from oc8.api.mcp_gateway import _initialize_result
    from oc8.authz.pdp import effective_tool_policies
    from oc8.connections.runtime_env import integration_connections

    agent, _anna, conn, run = await _world(app_session)
    for name in ("One", "Two"):
        await _login(app_session, agent.tenant_id, name=name, departments={agent.department_id})
    async with app_session(agent.tenant_id) as db:
        run_row = await db.get(m.AgentRun, run)
        live = await db.get(m.Agent, agent.id)
        assert run_row is not None and live is not None
        joined = await integration_connections(
            db, agent=live, policies=effective_tool_policies(FRAME, {}), have=set(), run=run_row
        )
        assert [c.id for c in joined] == [conn]
        dept = await db.get(m.Department, agent.department_id)
        assert dept is not None
        dept.frame = FRAME
        result = await _initialize_result(db, run=run_row, agent=live, dept=dept, conns=joined)
    assert result["instructions"] == (
        "connection_required: Several Test Login logins are enabled for this department "
        "and the agent has none chosen."
    )
    async with app_session(agent.tenant_id) as db:
        run_row = await db.get(m.AgentRun, run)
        assert run_row is not None
        assert [n["reason"] for n in run_row.context["tool_notices"]] == ["ambiguous"]


async def test_copilot_engine_wraps_a_read_resolved_session_read_only(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The in-process engine opens the whole-run bridge itself: a login lent
    only for reading comes back wrapped, so the session lists no write tool
    and a write call through it is refused before it reaches the bridge."""
    from oc8.agent import engine

    inner = _FakeSession()
    opened: list[dict[str, str]] = []

    async def _fake_open(conn: Any, cfg: Any, env: dict[str, str]) -> _FakeSession:
        opened.append(env)
        return inner

    monkeypatch.setattr(engine, "_open_tool_session_for", _fake_open)
    tenant, _anna, depts, conn, run = await _copilot_run(app_session, seats={"Reading": READ_ONLY})
    await _login(app_session, tenant, name="Read", departments={depts["Reading"]})
    async with app_session(tenant) as db:
        run_row = await db.get(m.AgentRun, run)
        conn_row = await db.get(m.McpConnection, conn)
        assert run_row is not None and conn_row is not None
        session = await engine._open_mcp_session(
            db, tenant_id=tenant, mcp_conn=conn_row, run=run_row
        )
        assert isinstance(session, ReadOnlyBridge)
        async with session as entered:
            assert [t.name for t in entered.tools] == ["look"]
            with pytest.raises(ConnectionRequired) as refused:
                await entered.call("change", {})
            assert await entered.call("look", {}) == "ok"
    assert refused.value.reason == "read_only"
    assert inner.calls == ["look"]
    assert opened and opened[0]["LOGIN_URL"] == "https://svc.acme.test"


async def test_a_removed_login_does_not_keep_the_run_from_its_other_tools(
    app_session: AppSessionFactory,
) -> None:
    """A connection that still names a login which was removed offers nothing. The handshake
    of the gateway goes on and says why: without it the run would have no tool at all."""
    from oc8.api.mcp_gateway import _initialize_result, _list_tools
    from oc8.api.v1.internal_agent import _discover_connection_tools

    agent, _anna, conn, run = await _world(app_session)
    async with app_session(agent.tenant_id) as db:
        dept = await db.get_one(m.Department, agent.department_id)
        dept.frame = FRAME
        (await db.get_one(m.McpConnection, conn)).credential_id = uuid.uuid4()
    async with app_session(agent.tenant_id) as db:
        run_row, conn_row = (
            await db.get_one(m.AgentRun, run),
            await db.get_one(m.McpConnection, conn),
        )
        live = await db.get_one(m.Agent, agent.id)
        dept = await db.get_one(m.Department, agent.department_id)
        with pytest.raises(ConnectionRequired) as refused:
            await run_mcp_env(db, run=run_row, conn=conn_row, listing=True)
        assert refused.value.reason == "login_unusable"
        about = {"run": run_row, "agent": live, "dept": dept, "conns": [conn_row]}
        assert (await _initialize_result(db, **about))["instructions"] == str(refused.value)
        assert KEY not in str(await _list_tools(db, **about))
        found = await _discover_connection_tools(db, **about, pinned={"narrowing": {}})
        assert found[0] == []
