"""What Oscar keeps doing for a person, worded from a system an administrator blocked since:
nobody reads it, no follow-up says it, and it is all there again when the block ends."""

from __future__ import annotations

import datetime as dt
import uuid
from typing import Any

import pytest
from sqlalchemy import select

from oc8 import models as m
from oc8.authz.permissions import COPILOT_USE
from oc8.chat.context.base import viewer_for_member
from oc8.chat.context.objects import ResponsibilityResolver
from oc8.connections.blocked import set_blocked_systems
from oc8.copilot.followups import fire_followup
from oc8.data_rights.touched import system_key
from tests.conftest import AppSessionFactory
from tests.connections.closed_words import WORDS, ClosedWords, closed_words
from tests.copilot.builder_helpers import copilot_run
from tests.runtime.test_messenger_reply_follows_the_link import _Channel, _World

pytestmark = pytest.mark.usefixtures("redis_url")

_QUESTION = {
    "id": "who",
    "prompt": WORDS,
    "kind": "single",
    "options": [{"key": "y", "label": "Yes"}, {"key": "n", "label": "No"}],
}
#: Who wrote it, of the run that read the system and one that did not.
Writer = str


async def _planned(
    one: ClosedWords,
    *,
    title_by: Writer = "clean",
    step_by: Writer = "clean",
    text_by: Writer = "clean",
    kind: str = "once",
) -> tuple[uuid.UUID, uuid.UUID]:
    """A responsibility with one follow-up that is due."""
    now = dt.datetime.now(tz=dt.UTC)
    async with one.app_session(one.tenant) as db:
        clean, _ = await copilot_run(db, one.office, says_private_words=True)
        runs = {
            "clean": clean.id,
            "closed": one.run_id,
            "nobody knows": None,
            "gone": uuid.uuid4(),
        }
        seat = one.office.admin
        member = await db.get_one(m.OrgMember, seat.member_id)
        if member.role_id is None:
            role = m.Role(tenant_id=one.tenant, name="oscar", kind="human")
            db.add(role)
            await db.flush()
            db.add(m.RolePermission(tenant_id=one.tenant, role_id=role.id, permission=COPILOT_USE))
            member.role_id = role.id
        duty = m.Responsibility(
            tenant_id=one.tenant,
            member_id=seat.member_id,
            chat_session_id=seat.session_id,
            title=WORDS,
            goal=WORDS,
            next_step=WORDS,
            created_by_run_id=runs[title_by],
            next_step_run_id=runs[step_by],
        )
        db.add(duty)
        await db.flush()
        trigger = m.Trigger(
            tenant_id=one.tenant,
            agent_id=one.office.assistant_id,
            kind=kind,
            task_text=WORDS,
            cron_expression="0 9 * * *" if kind == "cron" else None,
            next_run_at=now,
            ends_at=now + dt.timedelta(days=30) if kind == "cron" else None,
            chat_session_id=seat.session_id,
            responsibility_id=duty.id,
            written_by_run_id=runs[text_by],
            timezone="UTC",
        )
        db.add(trigger)
        # The turn that wrote it is over: a running one keeps the chat busy.
        for run in await db.scalars(select(m.AgentRun)):
            run.state = "done"
        await db.flush()
        return duty.id, trigger.id


@pytest.mark.parametrize("which", ["title_by", "step_by"])
async def test_the_dock_says_only_that_it_is_blocked(
    app_session: AppSessionFactory, which: str
) -> None:
    one = await closed_words(app_session)
    duty, _ = await _planned(one, **{which: "closed"})
    clear, _ = await _planned(one)
    async with one.client() as http:
        await one.block()
        said = {r["id"]: r for r in (await http.get("/copilot/responsibilities")).json()}
        closed = said[str(duty)]
        assert (closed["title"], closed["goal"], closed["nextStep"]) == ("", "", "")
        assert (closed["state"], closed["hiddenBecause"]) == ("active", "blocked")
        assert (said[str(clear)]["title"], said[str(clear)]["hiddenBecause"]) == (WORDS, None)
        planned = {
            f["responsibilityId"]: (f["responsibilityTitle"], f["hiddenBecause"])
            for f in (await http.get("/copilot/followups")).json()
        }
        assert planned == {str(duty): ("", "blocked"), str(clear): (WORDS, None)}
        paused = await http.patch(f"/copilot/responsibilities/{duty}", json={"state": "paused"})
        assert (paused.status_code, paused.json()["state"]) == (200, "paused")
        assert WORDS not in paused.text
        await one.unblock()
        assert (await http.get("/copilot/responsibilities")).text.count(WORDS) == 6


async def _fire(one: ClosedWords, trigger_id: uuid.UUID) -> str:
    async with one.app_session(one.tenant) as db:
        return await fire_followup(
            db, await db.get_one(m.Trigger, trigger_id), tenant_id=one.tenant
        )


async def _turns(one: ClosedWords) -> list[str]:
    async with one.app_session(one.tenant) as db:
        said = select(m.ChatMessage.content).where(m.ChatMessage.role == "followup")
        return list(await db.scalars(said))


@pytest.mark.parametrize("which", ["title_by", "step_by", "text_by"])
async def test_a_follow_up_is_skipped_and_says_why(
    app_session: AppSessionFactory, which: str
) -> None:
    one = await closed_words(app_session)
    _, once = await _planned(one, **{which: "closed"})
    await one.block()
    assert await _fire(one, once) == "system_blocked"
    assert await _turns(one) == []
    async with one.client() as http:
        [planned] = (await http.get("/copilot/followups")).json()
    # Spent, as with a paused Oscar: it does not go off weeks later when the block ends.
    assert (planned["enabled"], planned["lastSkipReason"]) == (False, "system_blocked")


async def test_a_schedule_goes_on_when_the_block_ends(app_session: AppSessionFactory) -> None:
    one = await closed_words(app_session)
    _, daily = await _planned(one, text_by="closed", kind="cron")
    await one.block()
    assert await _fire(one, daily) == "system_blocked"
    async with one.app_session(one.tenant) as db:
        trigger = await db.get_one(m.Trigger, daily)
        assert trigger.enabled and trigger.next_run_at is not None
        assert trigger.next_run_at > dt.datetime.now(tz=dt.UTC)
    await one.unblock()
    assert await _fire(one, daily) == "fired"
    [said] = await _turns(one)
    assert WORDS in said


async def test_words_nobody_can_place_wait_for_every_turn_that_may_have_written_them(
    app_session: AppSessionFactory,
) -> None:
    one = await closed_words(app_session)
    _, once = await _planned(one, text_by="nobody knows")
    async with one.app_session(one.tenant) as db:
        read = await db.get_one(m.AgentRun, one.run_id)
        duty = (await db.scalars(select(m.Responsibility))).one()
        duty.created_at = read.created_at
    await one.block()
    assert await _fire(one, once) == "system_blocked"


@pytest.mark.parametrize("candidate", ["hers", "nobody's", "none"])
@pytest.mark.parametrize("writer", ["gone", "nobody knows"])
async def test_where_the_writer_is_not_known(
    app_session: AppSessionFactory, writer: Writer, candidate: str
) -> None:
    one = await closed_words(app_session)
    duty_id, once = await _planned(one, title_by=writer)
    async with one.app_session(one.tenant) as db:
        duty = await db.get_one(m.Responsibility, duty_id)
        read = await db.get_one(m.AgentRun, one.run_id)
        duty.created_at = read.created_at
        if candidate == "nobody's":
            # Of a chat that was deleted, from before a run said whose it is.
            left = {k: v for k, v in read.context.items() if k != "for_member"}
            read.context = {**left, "chat_session_id": str(uuid.uuid4())}
        elif candidate == "none":
            for run in await db.scalars(select(m.AgentRun)):
                await db.delete(run)

    async def shown() -> tuple[str, str | None]:
        async with one.client() as http:
            [said] = (await http.get("/copilot/responsibilities")).json()
        return said["title"], said["hiddenBecause"]

    assert await shown() == (WORDS, None)
    await one.block()
    assert await shown() == ("", "blocked")
    assert await _fire(one, once) == "system_blocked"
    await one.unblock()
    assert await shown() == (WORDS, None)


async def test_a_known_writer_answers_alone(app_session: AppSessionFactory) -> None:
    """Not a run nobody can tell the member of, which may be a colleague's."""
    one = await closed_words(app_session)
    duty_id, once = await _planned(one)
    async with one.app_session(one.tenant) as db:
        read = await db.get_one(m.AgentRun, one.run_id)
        (await db.get_one(m.Responsibility, duty_id)).created_at = read.created_at
        left = {k: v for k, v in read.context.items() if k != "for_member"}
        read.context = {**left, "chat_session_id": str(uuid.uuid4())}
    await one.block()
    async with one.client() as http:
        [said] = (await http.get("/copilot/responsibilities")).json()
    assert (said["title"], said["hiddenBecause"]) == (WORDS, None)
    assert await _fire(one, once) == "fired"


async def test_it_cannot_be_pinned_or_found(app_session: AppSessionFactory) -> None:
    one = await closed_words(app_session)
    await _planned(one, title_by="closed")
    resolver = ResponsibilityResolver()

    async def found() -> tuple[int, bool]:
        async with one.app_session(one.tenant) as db:
            member = await db.get_one(m.OrgMember, one.office.admin.member_id)
            viewer = await viewer_for_member(db, member, token_role="org_admin")
            duty = (await db.scalars(select(m.Responsibility))).one()
            return (
                len(await resolver.search(db, viewer, "Meier", 5)),
                await resolver.authorize(db, viewer, duty),
            )

    assert await found() == (1, True)
    await one.block()
    assert await found() == (0, False)


@pytest.mark.parametrize(
    "ending", [{}, {"status": "waiting_for_input", "pending_questions": [_QUESTION]}]
)
async def test_a_messenger_gets_the_hint(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch, ending: dict[str, Any]
) -> None:
    """Of a turn that was at work when the block was set."""
    world = _World(app_session, monkeypatch)
    world.channel = _Channel("confidential")
    async with app_session(world.tenant) as db:
        db.add(m.Organization(id=world.tenant, name="ACME", slug=f"t-{world.tenant.hex[:12]}"))
        conn = m.McpConnection(
            tenant_id=world.tenant,
            name="zz_unknown",
            transport="streamable_http",
            server_url="https://zz.example/mcp",
            config={},
        )
        db.add(conn)
        await db.flush()
        system = system_key(conn)
    await world.open()
    async with app_session(world.tenant) as db:
        run = await db.get_one(m.AgentRun, world.run)
        run.context = {**run.context, "data_areas": [f"{system}:member:{world.member}"]}

    async def blocks() -> None:
        async with app_session(world.tenant) as db:
            await set_blocked_systems(db, tenant_id=world.tenant, tool_keys=["zz_unknown"])

    await world.runs(blocks, **{"output": WORDS, **ending})
    [(_, said)] = world.said
    assert WORDS not in said and world.link in said
