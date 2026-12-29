"""What Oscar's own tools write down or show is as sensitive as the work it came out of,
also in another chat of the same person: the class of a reply on a messenger."""

from __future__ import annotations

import datetime as dt
import uuid
from typing import Any

import pytest
from sqlalchemy import select

from oc8 import models as m
from oc8.agent.control_tools import execute_control_tool
from oc8.agent.engine import open_run_task
from oc8.authz.pdp import Decision, Effect
from oc8.authz.permissions import COPILOT_USE
from oc8.chat.context.base import viewer_for_member
from oc8.chat.context.manifest import build_manifest, manifest_text
from oc8.copilot.followups import fire_followup
from oc8.modelrouter.types import ToolCall
from oc8.runtime.repository import RunRepository
from tests.conftest import AppSessionFactory
from tests.runtime.test_messenger_reply_and_knowledge import _Embeds, _Known, _searches
from tests.runtime.test_messenger_reply_follows_the_link import CHANNEL

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("redis_url")]

OWES = "Carl owes 4,200 EUR."


class _Oscar(_Known):
    """Anna's chats with Oscar, each on her messenger."""

    #: The latest answer of a tool.
    shown = ""

    async def open(self, *a: Any, **context: Any) -> None:
        await super().open(*a, **context)
        async with self.app_session(self.tenant) as db:
            oscar = await db.get_one(m.Agent, self.agent)
            oscar.is_tenant_assistant = oscar.is_team_lead = True
            role = m.Role(tenant_id=self.tenant, name="talks to Oscar", kind="human")
            db.add(role)
            await db.flush()
            db.add(m.RolePermission(tenant_id=self.tenant, role_id=role.id, permission=COPILOT_USE))
            (await db.get_one(m.OrgMember, self.member)).role_id = role.id
            await self._has_a_task(db, self.session)
            run = await db.get_one(m.AgentRun, self.run)
            run.context = {**run.context, **self._by_her()}

    def _by_her(self) -> dict[str, str]:
        return {"originating_operator": "anna", "for_member": str(self.member)}

    async def _has_a_task(self, db: Any, session_id: uuid.UUID) -> None:
        oscar = await db.get_one(m.Agent, self.agent)
        task = await open_run_task(db, agent=oscar, task_text="chat", tenant_id=self.tenant)
        (await db.get_one(m.ChatSession, session_id)).task_id = task.id

    async def new_chat(self, *pins: m.Responsibility) -> uuid.UUID:
        """The run of the first turn in another chat, with these pinned to it."""
        async with self.app_session(self.tenant) as db:
            session = m.ChatSession(
                tenant_id=self.tenant,
                agent_id=self.agent,
                member_id=self.member,
                pinned_refs=[{"kind": "responsibility", "id": str(one.id)} for one in pins],
            )
            db.add(session)
            await db.flush()
            await self._has_a_task(db, session.id)
            anna = await db.get_one(m.OrgMember, self.member)
            viewer = await viewer_for_member(db, anna, token_role="member")
            manifest = await build_manifest(db, viewer=viewer, message_refs=[], session=session)
            assert len(manifest.entries) == len(pins)
            self.session = session.id
            run = await RunRepository(db).create(
                tenant_id=self.tenant,
                agent_id=self.agent,
                source="chat",
                context={
                    "task": f"what about it?\n{manifest_text(manifest)}",
                    "chat_session_id": str(session.id),
                    "chat_channel": CHANNEL,
                    "chat_channel_external_id": "old",
                    "context_manifest": manifest.entries,
                    **self._by_her(),
                },
            )
            return run.id

    async def calls(
        self, db: Any, agent: m.Agent, run_id: uuid.UUID, tool: str, **args: Any
    ) -> str:
        run = await db.get_one(m.AgentRun, run_id)
        session = await db.get_one(m.ChatSession, uuid.UUID(run.context["chat_session_id"]))
        got = await execute_control_tool(
            db,
            tenant_id=self.tenant,
            agent=agent,
            task=await db.get_one(m.Task, session.task_id),
            tc=ToolCall(id="1", name=tool, arguments=args),
            decision=Decision(Effect.ALLOW),
            assigned_skills=[],
            active_skills=[],
            mcp_conn=None,
            originating_operator="anna",
            run_id=run_id,
        )
        assert got is not None and not got.output.startswith("ERROR"), got
        self.shown = got.output
        return self.shown

    async def duty(self) -> m.Responsibility:
        async with self.app_session(self.tenant) as db:
            return (await db.scalars(select(m.Responsibility))).one()


@pytest.fixture
def world(app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch) -> _Oscar:
    for module in ("knowledge.ingest", "knowledge.retrieval", "memory.router"):
        monkeypatch.setattr(f"oc8.{module}.get_model_router", lambda: _Embeds())
    return _Oscar(app_session, monkeypatch)


# ---------------------------------------------------------------- responsibilities


@pytest.mark.parametrize("label", ["internal", "confidential"])
async def test_a_responsibility_brings_what_its_chat_read(world: _Oscar, label: str) -> None:
    async def keeps_track(db: Any, agent: m.Agent, run_id: uuid.UUID) -> None:
        await _searches(db, agent, run_id)
        await world.calls(db, agent, run_id, "responsibility_open", title="Carl", goal=OWES)

    await world.open()
    await world.knows(source=label)
    await world.turn(keeps_track)
    assert world.withheld() is (label == "confidential")
    await world.turn(run_id=await world.new_chat(await world.duty()))
    assert len(world.said) == 2 and world.withheld() is (label == "confidential")


@pytest.mark.parametrize("pinned", [True, False])
@pytest.mark.parametrize("reported", [True, False])
async def test_it_brings_what_a_later_turn_wrote_into_it(
    world: _Oscar, reported: bool, pinned: bool
) -> None:
    """That turn may be of any chat of hers: the tool asks for its id alone."""

    async def keeps_track(db: Any, agent: m.Agent, run_id: uuid.UUID) -> None:
        await world.calls(db, agent, run_id, "responsibility_open", title="Carl", goal="Paid?")

    async def notes_it(db: Any, agent: m.Agent, run_id: uuid.UUID) -> None:
        await _searches(db, agent, run_id)
        await world.calls(
            db,
            agent,
            run_id,
            "responsibility_update",
            responsibility_id=str(duty.id),
            next_step=OWES,
            report=reported,
        )

    await world.open()
    await world.knows(source="confidential")
    await world.turn(keeps_track)
    assert not world.withheld()
    duty = await world.duty()
    await world.turn(notes_it, await world.new_chat(*[duty] if pinned else []))
    await world.turn(run_id=await world.new_chat(duty))
    assert len(world.said) == 3 and world.withheld()


@pytest.mark.parametrize("pinned", [True, False])
async def test_a_follow_up_brings_what_the_chat_that_planned_it_read(
    world: _Oscar, pinned: bool
) -> None:
    """Its words are the task of a turn in the chat of the responsibility."""

    async def keeps_track(db: Any, agent: m.Agent, run_id: uuid.UUID) -> None:
        await world.calls(db, agent, run_id, "responsibility_open", title="Carl", goal="Paid?")

    async def plans(db: Any, agent: m.Agent, run_id: uuid.UUID) -> None:
        await _searches(db, agent, run_id)
        await world.calls(
            db,
            agent,
            run_id,
            "schedule_followup",
            responsibility_id=str(duty.id),
            kind="once",
            run_at=(dt.datetime.now(tz=dt.UTC) + dt.timedelta(hours=1)).isoformat(),
            timezone="Europe/Berlin",
            prompt=f"Ask again, {OWES}",
        )

    async def reports(db: Any, agent: m.Agent, run_id: uuid.UUID) -> None:
        run = await db.get_one(m.AgentRun, run_id)
        assert OWES in run.context["task"]
        await world.calls(
            db,
            agent,
            run_id,
            "responsibility_update",
            responsibility_id=str(duty.id),
            report=True,
        )

    await world.open()
    first = world.session
    await world.knows(source="confidential")
    await world.turn(keeps_track)
    duty = await world.duty()
    await world.turn(plans, await world.new_chat(*[duty] if pinned else []))
    async with world.app_session(world.tenant) as db:
        (await db.get_one(m.Responsibility, duty.id)).origin_channel = CHANNEL
        planned = (await db.scalars(select(m.Trigger))).one()
        assert await fire_followup(db, planned, tenant_id=world.tenant) == "fired"
    async with world.app_session(world.tenant) as db:
        fired = (
            await db.scalars(select(m.AgentRun).where(m.AgentRun.context.has_key("followup")))
        ).one()
    world.session = first
    await world.turn(reports, fired.id)
    assert len(world.said) == 3 and world.withheld()


@pytest.mark.parametrize(
    ("tool", "told"),
    [
        ("responsibility_update", {"report": True}),
        ("responsibility_close", {"state": "done", "reason": "Paid"}),
    ],
)
async def test_a_tool_that_shows_it_brings_its_marks_without_a_pin(
    world: _Oscar, tool: str, told: dict[str, Any]
) -> None:
    async def keeps_track(db: Any, agent: m.Agent, run_id: uuid.UUID) -> None:
        await _searches(db, agent, run_id)
        await world.calls(db, agent, run_id, "responsibility_open", title="Carl", goal=OWES)
        await world.calls(
            db,
            agent,
            run_id,
            "responsibility_update",
            responsibility_id=str((await db.scalars(select(m.Responsibility.id))).one()),
            next_step=OWES,
        )

    async def looks(db: Any, agent: m.Agent, run_id: uuid.UUID) -> None:
        await world.calls(db, agent, run_id, tool, responsibility_id=str(duty.id), **told)

    await world.open()
    await world.knows(source="confidential")
    await world.turn(keeps_track)
    duty = await world.duty()
    await world.turn(looks, await world.new_chat())
    assert len(world.said) == 2 and world.withheld()


async def test_why_it_was_closed_is_not_told_with_the_pin(world: _Oscar) -> None:
    async def keeps_track(db: Any, agent: m.Agent, run_id: uuid.UUID) -> None:
        await world.calls(db, agent, run_id, "responsibility_open", title="Carl", goal="Paid?")

    async def closes(db: Any, agent: m.Agent, run_id: uuid.UUID) -> None:
        await _searches(db, agent, run_id)
        about = {"responsibility_id": str(duty.id), "state": "done", "reason": OWES}
        await world.calls(db, agent, run_id, "responsibility_close", **about)

    await world.open()
    await world.knows(source="confidential")
    await world.turn(keeps_track)
    duty = await world.duty()
    await world.turn(closes, await world.new_chat())
    assert (await world.duty()).close_reason == OWES
    last = await world.new_chat(duty)
    async with world.app_session(world.tenant) as db:
        assert OWES not in str((await db.get_one(m.AgentRun, last)).context)
    await world.turn(run_id=last)
    assert not world.withheld()


@pytest.mark.parametrize("label", ["internal", "confidential"])
async def test_one_from_before_counts_as_holding_what_there_is(world: _Oscar, label: str) -> None:
    """Who wrote its next step nobody can tell."""

    async def keeps_track(db: Any, agent: m.Agent, run_id: uuid.UUID) -> None:
        await world.calls(db, agent, run_id, "responsibility_open", title="Carl", goal="Paid?")

    await world.open()
    await world.knows(source=label)
    await world.turn(keeps_track)
    duty = await world.duty()
    async with world.app_session(world.tenant) as db:
        (await db.get_one(m.Responsibility, duty.id)).next_step = OWES
    await world.turn(run_id=await world.new_chat(duty))
    assert len(world.said) == 2 and world.withheld() is (label == "confidential")
