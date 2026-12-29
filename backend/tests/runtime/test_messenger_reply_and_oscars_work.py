"""What Oscar's own tools write down or show is as sensitive as the work it came out of,
also in another chat of the same person: the class of a reply on a messenger."""

from __future__ import annotations

import datetime as dt
import uuid
from typing import Any

import pytest
from sqlalchemy import select, update

from oc8 import models as m
from oc8.agent.control_tools import execute_control_tool
from oc8.agent.engine import open_run_task
from oc8.approvals.service import raise_approval
from oc8.authz.pdp import Decision, Effect
from oc8.authz.permissions import APPROVAL, COPILOT_USE, VIEW, perm
from oc8.chat.context.base import viewer_for_member
from oc8.chat.context.manifest import build_manifest, manifest_text
from oc8.chat.service import delete_session
from oc8.copilot.followups import fire_followup
from oc8.data_rights.results import hidden_among
from oc8.data_rights.touched import (
    CONFIDENTIAL_KNOWLEDGE,
    OUTSIDE_WORDS,
    PRIVATE_WORDS,
    RESTRICTED_KNOWLEDGE,
    entries_of,
    note_knowledge,
    run_is_marked,
    take_over,
)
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


ODOO = "odoo_mcp/primary"
LEDGER = f"{ODOO}:accounting"


async def _planned_after_reading(world: _Oscar, area: str = "accounting") -> m.Responsibility:
    """Opened in one chat; another one read `area`, wrote its next step and planned a
    follow-up."""

    async def keeps_track(db: Any, agent: m.Agent, run_id: uuid.UUID) -> None:
        await world.calls(db, agent, run_id, "responsibility_open", title="Carl", goal="Paid?")

    async def reads_and_plans(db: Any, agent: m.Agent, run_id: uuid.UUID) -> None:
        await take_over(db, await db.get_one(m.AgentRun, run_id), {f"{ODOO}:{entry}"}, readers=())
        of = {"responsibility_id": str(duty.id)}
        await world.calls(db, agent, run_id, "responsibility_update", next_step=OWES, **of)
        soon = dt.datetime.now(tz=dt.UTC) + dt.timedelta(hours=1)
        when = {"kind": "once", "run_at": soon.isoformat(), "timezone": "Europe/Berlin"}
        await world.calls(db, agent, run_id, "schedule_followup", prompt=OWES, **when, **of)

    await world.open()
    entry = area.format(world.member)
    await world.turn(keeps_track)
    duty = await world.duty()
    await world.turn(reads_and_plans, await world.new_chat())
    assert world.withheld()
    return duty


async def _writer_unknown(world: _Oscar, how: str) -> None:
    async with world.app_session(world.tenant) as db:
        duty = (await db.scalars(select(m.Responsibility))).one()
        planned = (await db.scalars(select(m.Trigger))).one()
        if how == "gone":
            await db.delete(await db.get_one(m.AgentRun, duty.next_step_run_id))
        else:
            # As migration 0202 leaves what is there already.
            await db.execute(
                update(m.Responsibility).values(
                    next_step_run_id=None, updated_at=m.Responsibility.updated_at
                )
            )
            planned.written_by_run_id = None


async def _told_in_a_new_chat(world: _Oscar, how: str, duty: m.Responsibility) -> uuid.UUID:
    """The run of a turn that gets its words: by a pin, a follow-up or a tool."""

    async def asks(db: Any, agent: m.Agent, run_id: uuid.UUID) -> None:
        said = await world.calls(
            db, agent, run_id, "responsibility_update", responsibility_id=str(duty.id), report=True
        )
        assert how != "tool" or OWES in said

    if how == "follow-up":
        async with world.app_session(world.tenant) as db:
            (await db.get_one(m.Responsibility, duty.id)).origin_channel = CHANNEL
            planned = (await db.scalars(select(m.Trigger))).one()
            assert await fire_followup(db, planned, tenant_id=world.tenant) == "fired"
        async with world.app_session(world.tenant) as db:
            fired = select(m.AgentRun).where(m.AgentRun.context.has_key("followup"))
            run_id = (await db.scalars(fired)).one().id
            world.session = duty.chat_session_id
    else:
        run_id = await world.new_chat(*[duty] if how == "pin" else [])
    await world.turn(None if how == "pin" else asks, run_id)
    return run_id


async def _holds(world: _Oscar, run_id: uuid.UUID) -> frozenset[str]:
    async with world.app_session(world.tenant) as db:
        return entries_of((await db.get_one(m.AgentRun, run_id)).context)


@pytest.mark.parametrize("told", ["pin", "follow-up", "tool"])
async def test_one_from_before_holds_what_her_runs_with_oscar_had_read(
    world: _Oscar, told: str
) -> None:
    """Who wrote it nobody can tell, so whichever of them may have."""
    duty = await _planned_after_reading(world)
    await _writer_unknown(world, "never known")
    run_id = await _told_in_a_new_chat(world, told, duty)
    assert len(world.said) == 3 and world.withheld()
    assert LEDGER in await _holds(world, run_id)


@pytest.mark.parametrize("told", ["pin", "follow-up", "tool"])
async def test_one_whose_writer_is_gone_is_confidential(world: _Oscar, told: str) -> None:
    duty = await _planned_after_reading(world)
    await _writer_unknown(world, "gone")
    run_id = await _told_in_a_new_chat(world, told, duty)
    assert len(world.said) == 3 and world.withheld()
    assert {OUTSIDE_WORDS, PRIVATE_WORDS} <= await _holds(world, run_id)


async def test_one_from_before_holds_nothing_read_after_its_last_change(world: _Oscar) -> None:
    async def reads(db: Any, agent: m.Agent, run_id: uuid.UUID) -> None:
        run = await db.get_one(m.AgentRun, run_id)
        await take_over(db, run, {f"{ODOO}:sales"}, readers=())

    duty = await _planned_after_reading(world)
    await _writer_unknown(world, "never known")
    await world.turn(reads, await world.new_chat())
    held = await _holds(world, await _told_in_a_new_chat(world, "pin", duty))
    assert LEDGER in held and f"{ODOO}:sales" not in held


@pytest.mark.parametrize("how", ["never known", "gone"])
async def test_she_still_sees_and_uses_one_whose_writer_is_unknown(world: _Oscar, how: str) -> None:
    duty = await _planned_after_reading(world, "member:{}")
    await _writer_unknown(world, how)
    world.channel.ceiling = "confidential"
    run_id = await _told_in_a_new_chat(world, "pin", duty)
    assert not world.withheld()
    async with world.app_session(world.tenant) as db:
        assert not await hidden_among(db, [run_id], member_id=world.member)


# ------------------------------------------------------------- others' work


@pytest.mark.parametrize("label", [None, "confidential", "restricted"])
async def test_the_cards_he_lists_bring_what_the_work_behind_them_read(
    world: _Oscar, label: str | None
) -> None:
    async def lists(db: Any, agent: m.Agent, run_id: uuid.UUID) -> None:
        assert OWES in await world.calls(db, agent, run_id, "list_pending_approvals")

    await world.open()
    async with world.app_session(world.tenant) as db:
        anna = await db.get_one(m.OrgMember, world.member)
        anna.all_departments = True
        db.add(
            m.RolePermission(
                tenant_id=world.tenant, role_id=anna.role_id, permission=perm(APPROVAL, VIEW)
            )
        )
        oscar = await db.get_one(m.Agent, world.agent)
        clerk = m.Agent(
            tenant_id=world.tenant,
            department_id=oscar.department_id,
            name="Clerk",
            status="idle",
            definition={},
            presentation={},
        )
        db.add(clerk)
        await db.flush()
        work = await RunRepository(db).create(
            tenant_id=world.tenant, agent_id=clerk.id, source="manual", context={"task": "bill"}
        )
        if label is not None:
            await note_knowledge(db, work, label)
        await raise_approval(
            db,
            tenant_id=world.tenant,
            agent_id=clerk.id,
            action_type="tool_send",
            title=OWES,
            detail="",
            payload={"run_id": str(work.id)},
        )
    world.said.clear()
    await world.turn(lists)
    assert world.withheld() is (label is not None)
    world.channel.ceiling = "confidential"
    await world.turn(lists, await world.new_chat())
    assert world.withheld() is (label == "restricted")


def _writes(world: _Oscar, duty: m.Responsibility, text: str, first: Any = None) -> Any:
    async def writes(db: Any, agent: m.Agent, run_id: uuid.UUID) -> None:
        if first is not None:
            await first(db, agent, run_id)
        of = {"responsibility_id": str(duty.id)}
        await world.calls(db, agent, run_id, "responsibility_update", next_step=text, **of)

    return writes


async def _opened(world: _Oscar) -> m.Responsibility:
    async def opens(db: Any, agent: m.Agent, run_id: uuid.UUID) -> None:
        await world.calls(db, agent, run_id, "responsibility_open", title="Carl", goal="Paid?")

    await world.open()
    await world.turn(opens)
    return await world.duty()


async def _from_before(world: _Oscar) -> m.Responsibility:
    """Opened and given a next step by turns that read nothing; the second is not known."""
    duty = await _opened(world)
    await world.turn(_writes(world, duty, "ask"), await world.new_chat())
    async with world.app_session(world.tenant) as db:
        await db.execute(
            update(m.Responsibility).values(
                next_step_run_id=None, updated_at=m.Responsibility.updated_at
            )
        )
    return duty


async def test_the_second_writer_counts(world: _Oscar) -> None:
    duty = await _opened(world)
    await world.knows(source="confidential")
    await world.turn(_writes(world, duty, "ask"), await world.new_chat())
    assert not world.withheld()
    await world.turn(_writes(world, duty, OWES, _searches), await world.new_chat())
    await world.turn(run_id=await world.new_chat(duty))
    assert world.withheld()


@pytest.mark.parametrize("pinned", [False, True])
async def test_one_from_before_is_as_usual_where_nothing_sensitive_was_read(
    world: _Oscar, pinned: bool
) -> None:
    duty = await _from_before(world)
    await world.turn(
        _writes(world, duty, "call him"), await world.new_chat(*[duty] if pinned else [])
    )
    assert not world.withheld()
    await world.turn(run_id=await world.new_chat(await world.duty()))
    assert not world.withheld()


async def test_a_chat_goes_on_as_usual_after_a_follow_up_from_before(world: _Oscar) -> None:
    async def plans(db: Any, agent: m.Agent, run_id: uuid.UUID) -> None:
        soon = dt.datetime.now(tz=dt.UTC) + dt.timedelta(hours=1)
        when = {"kind": "once", "run_at": soon.isoformat(), "timezone": "Europe/Berlin"}
        of = {"responsibility_id": str(duty.id)}
        await world.calls(db, agent, run_id, "schedule_followup", prompt="ask", **when, **of)

    duty = await _opened(world)
    await world.turn(plans, await world.new_chat())
    async with world.app_session(world.tenant) as db:
        (await db.scalars(select(m.Trigger))).one().written_by_run_id = None
    await _told_in_a_new_chat(world, "follow-up", duty)
    assert not world.withheld()
    await world.turn(run_id=await world.next_turn())
    assert not world.withheld()


async def test_one_from_before_may_hold_the_restricted_knowledge_there_is(world: _Oscar) -> None:
    world.channel.ceiling = "restricted"
    duty = await _from_before(world)
    await world.knows(source="restricted")
    held = await _holds(world, await _told_in_a_new_chat(world, "pin", duty))
    assert world.withheld() and RESTRICTED_KNOWLEDGE in held


async def test_other_members_runs_stay_out(world: _Oscar) -> None:
    duty = await _from_before(world)
    async with world.app_session(world.tenant) as db:
        carl = m.OrgMember(tenant_id=world.tenant, subject="carl", subject_uuid=uuid.uuid4())
        db.add(carl)
        await db.flush()
        chats = [
            m.ChatSession(tenant_id=world.tenant, agent_id=world.agent, member_id=carl.id)
            for _ in range(2)
        ]
        db.add_all(chats)
        await db.flush()
        for chat in chats:
            run = await RunRepository(db).create(
                tenant_id=world.tenant,
                agent_id=world.agent,
                source="chat",
                context={
                    "task": "x",
                    "chat_session_id": str(chat.id),
                    "originating_operator": "carl",
                    "for_member": str(carl.id),
                },
            )
            await take_over(db, run, {LEDGER}, readers=())
        await db.delete(chats[1])
    async with world.app_session(world.tenant) as db:
        # Moves the time of its last change past his runs.
        (await db.get_one(m.Responsibility, duty.id)).next_step = "ask him"
    held = await _holds(world, await _told_in_a_new_chat(world, "pin", duty))
    assert LEDGER not in held and CONFIDENTIAL_KNOWLEDGE not in held


async def _deletes_the_writers_chat(world: _Oscar) -> None:
    async with world.app_session(world.tenant) as db:
        run = await db.scalar(select(m.AgentRun).where(run_is_marked(), _read_the_ledger()))
        assert run is not None
        chat = await db.get_one(m.ChatSession, uuid.UUID(run.context["chat_session_id"]))
        await delete_session(db, session=chat, tenant_id=world.tenant)


def _read_the_ledger() -> Any:
    return m.AgentRun.context["data_areas"].contains([LEDGER])


async def test_a_run_of_a_chat_she_deleted_may_have_written_it(world: _Oscar) -> None:
    duty = await _planned_after_reading(world)
    await _writer_unknown(world, "never known")
    await _deletes_the_writers_chat(world)
    held = await _holds(world, await _told_in_a_new_chat(world, "pin", duty))
    assert world.withheld() and LEDGER in held


@pytest.mark.parametrize(
    "what", ["opener gone", "older than the marks", "nobody's by now", "no run"]
)
async def test_one_from_before_is_confidential_where_a_writer_cannot_tell(
    world: _Oscar, what: str
) -> None:
    duty = await _from_before(world)
    async with world.app_session(world.tenant) as db:
        opener = await db.get_one(m.AgentRun, duty.created_by_run_id)
        other = (await db.scalars(select(m.AgentRun).where(m.AgentRun.id != opener.id))).one()
        if what == "opener gone":
            await db.delete(opener)
        elif what == "no run":
            row = await db.get_one(m.Responsibility, duty.id)
            row.created_by_run_id = None
            await db.delete(opener)
            await db.delete(other)
        elif what == "older than the marks":
            other.says_private_words = None
        else:
            left = {k: v for k, v in other.context.items() if k != "for_member"}
            other.context = left
            await db.delete(await db.get_one(m.ChatSession, uuid.UUID(left["chat_session_id"])))
    held = await _holds(world, await _told_in_a_new_chat(world, "pin", duty))
    assert world.withheld() and CONFIDENTIAL_KNOWLEDGE in held
