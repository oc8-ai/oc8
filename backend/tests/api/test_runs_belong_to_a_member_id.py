"""Whose run of an ORDINARY agent it is, is told by the member's id.

The counterpart of `test_oscar_chats_belong_to_a_member_id`: a removed member's
sign-in name can be given to somebody else, who must not inherit their runs
(`oc8.runtime.person`). Every person here is an org admin, so only the rule
"whose run" keeps them out, never a missing right.
"""

from __future__ import annotations

import datetime as dt
import uuid
from dataclasses import dataclass
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import select

from oc8 import models as m
from oc8.agent.control_tools import (
    _chat_of_owner_run,
    _chat_owner_of_run,
    _delegate,
    _member_may_reach_department,
    _resolve_agent_actor,
    owner_token_role,
    person_token_role,
)
from oc8.agent.decision_followup import carry_out_decision
from oc8.agent.run_files import RunFiles
from oc8.authz.permissions import RUN_START
from oc8.channels.dispatch import continue_free_text
from oc8.channels.notice import ChannelFreeText
from oc8.chat import carry_over
from oc8.chat.live import is_autonomous_run, is_colleague_run, trigger_names
from oc8.chat.service import send_message
from oc8.chat.watch import may_watch_run
from oc8.connections.acting import resolve_acting_person
from oc8.connections.direct_access import own_chat_turn
from oc8.copilot.notes import member_behind_run_task
from oc8.data_rights.asker import resolve_asker
from oc8.modelrouter import ToolCall
from oc8.runtime.clarification import resolve_clarification
from oc8.runtime.executor import _maybe_wake_parent
from oc8.runtime.repository import RunRepository
from tests.api.test_oscar_chats_are_private import _http, _member
from tests.api.test_oscar_chats_belong_to_a_member_id import _as, _rename
from tests.channels.test_free_text_end_to_end import FakeChannel
from tests.conftest import AppSessionFactory

pytestmark = pytest.mark.asyncio

#: Every door that opens for the person whose run it is.
_ALL = {"live", "watch", "files", "steering", "inputs", "stop"}
#: The kinds of run a person has: started by hand, from their chat, or handed
#: to a lead on the board (which names them as `for_person`).
_KINDS = ("hand", "chat", "board")


@dataclass(frozen=True)
class _World:
    tenant: uuid.UUID
    agent: uuid.UUID
    department: uuid.UUID


async def _world(app_session: AppSessionFactory, c: AsyncClient) -> _World:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        dept = m.Department(tenant_id=tenant, name="Sales", frame={})
        db.add(dept)
        await db.flush()
        nora = m.Agent(tenant_id=tenant, department_id=dept.id, name="Nora", is_team_lead=True)
        db.add(nora)
        await db.flush()
        dept.team_lead_agent_id = nora.id
        world = _World(tenant, nora.id, dept.id)
    for subject in ("mona", "boss", "root"):
        await _sign_in(c, world, subject)
    return world


async def _sign_in(c: AsyncClient, w: _World, subject: str) -> None:
    r = await c.get("/api/v1/chat/sessions", headers=_as(w.tenant, subject))
    assert r.status_code == 200, r.text


async def _start(
    app_session: AppSessionFactory, c: AsyncClient, w: _World, subject: str, kind: str
) -> uuid.UUID:
    """A running run of `subject`'s, started the way a person starts one."""
    headers = _as(w.tenant, subject)
    async with app_session(w.tenant) as db:
        before = set((await db.execute(select(m.AgentRun.id))).scalars())
    if kind == "hand":
        r = await c.post(f"/api/v1/agents/{w.agent}/run", json={"task": "t"}, headers=headers)
    elif kind == "board":
        body = {"departmentId": str(w.department), "instructions": "t"}
        r = await c.post("/api/v1/tasks", json=body, headers=headers)
    else:
        path = "/api/v1/chat/sessions"
        made = await c.post(path, json={"agentId": str(w.agent)}, headers=headers)
        assert made.status_code in (200, 201), made.text
        r = await c.post(
            f"{path}/{made.json()['id']}/messages", json={"message": "t"}, headers=headers
        )
    assert r.status_code in (200, 201), r.text
    async with app_session(w.tenant) as db:
        rows = await db.execute(select(m.AgentRun).where(m.AgentRun.id.not_in(before)))
        run = rows.scalar_one()
        run.state = "running"
        return run.id


async def _insert(
    app_session: AppSessionFactory, w: _World, source: str, context: dict[str, Any]
) -> uuid.UUID:
    """A running run as an earlier release left it."""
    async with app_session(w.tenant) as db:
        run = m.AgentRun(
            tenant_id=w.tenant, agent_id=w.agent, source=source, state="running", context=context
        )
        db.add(run)
        await db.flush()
        return run.id


async def _doors(
    app_session: AppSessionFactory,
    c: AsyncClient,
    w: _World,
    run_id: uuid.UUID,
    subject: str,
) -> set[str]:
    """What `subject` can do with the run as its person (or, for the agent's
    own run, as a manager)."""
    headers = _as(w.tenant, subject)
    await _sign_in(c, w, subject)
    doors: set[str] = set()
    live = await c.get(f"/api/v1/agents/{w.agent}/live", headers=headers)
    assert live.status_code == 200, live.text
    if str(run_id) in {i["run"]["id"] for i in live.json()["items"] if i["run"]}:
        doors.add("live")
    own = await _start(app_session, c, w, subject, "hand")
    async with app_session(w.tenant) as db:
        member = await _member(db, w.tenant, subject)
        if await may_watch_run(db, member=member, run_id=run_id, token_role="org_admin"):
            doors.add("watch")
        file = m.FileAttachment(
            tenant_id=w.tenant,
            owner_type="agent_run",
            owner_id=run_id,
            filename="offer.pdf",
            content_type="application/pdf",
            size_bytes=3,
            bucket_key=f"k/{uuid.uuid4()}",
        )
        db.add(file)
        await db.flush()
        files = RunFiles(tenant_id=w.tenant, agent_id=w.agent, run_id=own)
        if await files.find_by_id(db, str(file.id)) is not None:
            doors.add("files")
        (await db.get_one(m.AgentRun, own)).state = "done"
    for name, method, body in (
        ("steering", "GET", None),
        ("inputs", "POST", {"text": "hi", "delivery": "steer"}),
        ("stop", "POST", None),
    ):
        r = await c.request(method, f"/api/v1/runs/{run_id}/{name}", json=body, headers=headers)
        if name == "steering" and r.status_code == 200 and not r.json()["mayWrite"]:
            # Read by whoever may stop the run, writing or not.
            assert r.json()["mayStop"] is True
        elif r.status_code < 300:
            doors.add(name)
        else:
            # Answered like any stranger: as if there were no such run.
            assert (r.status_code, r.json()["detail"]) == (404, "run not found"), r.text
    return doors


async def _remove(c: AsyncClient, app_session: AppSessionFactory, w: _World, subject: str) -> None:
    async with app_session(w.tenant) as db:
        gone = (await _member(db, w.tenant, subject)).id
    r = await c.delete(f"/api/v1/members/{gone}", headers=_as(w.tenant, "root"))
    assert r.status_code in (200, 204), r.text
    async with app_session(w.tenant) as db:
        # A sign-in counts from the second after the removal.
        row = await db.get_one(m.OrgMember, gone)
        assert row.deleted_at is not None
        row.deleted_at -= dt.timedelta(seconds=2)


def _seen_as_own(kind: str) -> set[str]:
    # A chat's own turns are its messages on the timeline, not run rows.
    return _ALL - {"live"} if kind == "chat" else _ALL


# -- The freed name ------------------------------------------------------------


@pytest.mark.parametrize("kind", _KINDS)
async def test_a_new_member_with_a_removed_members_name_gets_nothing(
    app_session: AppSessionFactory, redis_url: str, kind: str
) -> None:
    async with _http() as c:
        w = await _world(app_session, c)
        run_id = await _start(app_session, c, w, "mona", kind)
        assert await _doors(app_session, c, w, run_id, "mona") == _seen_as_own(kind)
        assert await _doors(app_session, c, w, run_id, "boss") == set()
        await _remove(c, app_session, w, "mona")
        assert await _doors(app_session, c, w, run_id, "mona") == set()


@pytest.mark.parametrize("kind", _KINDS)
async def test_a_member_renamed_to_a_freed_name_gets_nothing(
    app_session: AppSessionFactory, redis_url: str, kind: str
) -> None:
    async with _http() as c:
        w = await _world(app_session, c)
        run_id = await _start(app_session, c, w, "mona", kind)
        await _remove(c, app_session, w, "mona")
        await _rename(c, app_session, w.tenant, "boss", "mona")
        assert await _doors(app_session, c, w, run_id, "mona") == set()


@pytest.mark.parametrize("kind", _KINDS)
async def test_a_renamed_member_keeps_their_own_runs(
    app_session: AppSessionFactory, redis_url: str, kind: str
) -> None:
    async with _http() as c:
        w = await _world(app_session, c)
        run_id = await _start(app_session, c, w, "mona", kind)
        await _rename(c, app_session, w.tenant, "mona", "monika")
        # The old name goes to somebody else meanwhile.
        assert await _doors(app_session, c, w, run_id, "mona") == set()
        assert await _doors(app_session, c, w, run_id, "monika") == _seen_as_own(kind)


async def test_an_input_waits_for_its_authors_run_by_id(
    app_session: AppSessionFactory, redis_url: str
) -> None:
    """What the new holder of the name wrote before is not delivered, and the
    renamed starter's is."""
    from oc8.runtime.run_inputs import add_run_input, consume_run_inputs, steering_went_stale

    async with _http() as c:
        w = await _world(app_session, c)
        run_id = await _start(app_session, c, w, "mona", "hand")
        await _rename(c, app_session, w.tenant, "mona", "monika")
        await _sign_in(c, w, "mona")
    async with app_session(w.tenant) as db:
        run = await db.get_one(m.AgentRun, run_id)
        for subject, text in (("monika", "hers"), ("mona", "a stranger's")):
            author = await _member(db, w.tenant, subject)
            await add_run_input(db, run=run, member=author, text=text)
        taken = await consume_run_inputs(db, run_id=run_id, step=1)
        assert [i.text for i in taken] == ["hers"]
        stale = await steering_went_stale(db, run)
        # The refused one was never received, so nothing went stale.
        assert stale is False


# -- Nobody's, and the agent's own ---------------------------------------------


async def _nobodys(
    app_session: AppSessionFactory, c: AsyncClient, w: _World, run_id: uuid.UUID
) -> None:
    for subject in ("mona", "boss"):
        assert await _doors(app_session, c, w, run_id, subject) == set(), subject
    everything = await c.get(
        f"/api/v1/agents/{w.agent}/live", params={"allRuns": "true"}, headers=_as(w.tenant, "boss")
    )
    (item,) = [
        i["run"] for i in everything.json()["items"] if i["run"] and i["run"]["id"] == str(run_id)
    ]
    assert item["redacted"] is True
    async with app_session(w.tenant) as db:
        run = await db.get_one(m.AgentRun, run_id)
        assert not await is_autonomous_run(db, run)
        for subject in ("mona", "boss"):
            assert await is_colleague_run(db, run, await _member(db, w.tenant, subject))


@pytest.mark.parametrize("source", ["chat", "delegation"])
async def test_a_run_of_a_deleted_chat_is_nobodys(
    app_session: AppSessionFactory, redis_url: str, source: str
) -> None:
    async with _http() as c:
        w = await _world(app_session, c)
        run_id = await _start(app_session, c, w, "mona", "chat")
        async with app_session(w.tenant) as db:
            run = await db.get_one(m.AgentRun, run_id)
            mona = await _member(db, w.tenant, "mona")
            run.source = source
            # Not even through the account it acted for.
            run.context = {**run.context, "on_behalf_of": str(mona.id)}
            session_id = uuid.UUID(run.context["chat_session_id"])
            await db.delete(await db.get(m.ChatSession, session_id))
        await _nobodys(app_session, c, w, run_id)


@pytest.mark.parametrize("key", ["originating_operator", "for_person"])
@pytest.mark.parametrize("source", ["manual", "delegation", "decision", "cron"])
async def test_an_old_run_that_carries_only_a_name_is_nobodys(
    app_session: AppSessionFactory, redis_url: str, source: str, key: str
) -> None:
    async with _http() as c:
        w = await _world(app_session, c)
        await _nobodys(app_session, c, w, await _insert(app_session, w, source, {key: "mona"}))


async def test_work_that_goes_on_from_a_run_with_only_a_name_stays_nobodys(
    app_session: AppSessionFactory, redis_url: str
) -> None:
    async with _http() as c:
        w = await _world(app_session, c)
        old = await _insert(app_session, w, "manual", {"originating_operator": "mona"})
        for run_id in await _go_on(app_session, w, old):
            await _nobodys(app_session, c, w, run_id)


async def test_an_autonomous_run_is_still_the_managers_to_control(
    app_session: AppSessionFactory, redis_url: str
) -> None:
    async with _http() as c:
        w = await _world(app_session, c)
        run_id = await _insert(app_session, w, "cron", {"task": "t"})
        for subject in ("mona", "boss"):
            # A person's run does not pick up the files of the agent's own.
            assert await _doors(app_session, c, w, run_id, subject) == _ALL - {"files"}


# -- The id travels with the work ----------------------------------------------


async def _go_on(
    app_session: AppSessionFactory, w: _World, run_id: uuid.UUID
) -> tuple[uuid.UUID, uuid.UUID, uuid.UUID]:
    """What goes on from the run: the sub-run it delegates, its lead's wake-up,
    and the follow-up of a decision it asked for, with the approver's words."""
    async with app_session(w.tenant) as db:
        run = await db.get_one(m.AgentRun, run_id)
        nora = await db.get_one(m.Agent, w.agent)
        helper = m.Agent(tenant_id=w.tenant, department_id=w.department, name=f"H{uuid.uuid4()}")
        task = m.Task(
            tenant_id=w.tenant,
            department_id=w.department,
            assigned_agent_id=nora.id,
            title="t",
            state="in_progress",
        )
        db.add_all([helper, task])
        await db.flush()
        out, sub_id = await _delegate(
            db,
            tenant_id=w.tenant,
            agent=nora,
            task=task,
            mcp_conn=None,
            run_id=run.id,
            tc=ToolCall(
                id="d",
                name="delegate_task",
                arguments={"agent_id": str(helper.id), "task_text": "t"},
            ),
        )
        assert sub_id is not None, out
        sub = await db.get_one(m.AgentRun, sub_id)
        ctx = sub.context
        keys = ("originating_operator", "for_person", "for_member", "chat_session_id", "door")
        wake_id = await _maybe_wake_parent(
            db,
            repo=RunRepository(db),
            tenant_id=w.tenant,
            parent_task_id=task.id,
            delegation_depth=1,
            finished_agent_id=helper.id,
            sub_task_label="t",
            output="done",
            succeeded=True,
            mcp_conn=None,
            acting=await resolve_acting_person(db, sub),
            finished_run_id=sub.id,
            **{k: ctx[k] for k in keys if k in ctx},
        )
        assert wake_id is not None
        # All of them on the one agent, so that `_doors` finds them.
        sub.agent_id, sub.state = nora.id, "running"
        (await db.get_one(m.AgentRun, wake_id)).state = "running"
        boss = await _member(db, w.tenant, "root")
        person = ctx.get("originating_operator") or ctx.get("for_person")
        card = m.ApprovalRequest(
            tenant_id=w.tenant,
            agent_id=nora.id,
            department_id=w.department,
            action_type="decision",
            title="t",
            status="approved",
            decided_by=boss.id,
            payload={"run_id": str(run.id), "for_person": person},
        )
        db.add(card)
        await db.flush()
        follow_id = await carry_out_decision(
            db, approval=card, decision="approve", reason="and tell root", option=None
        )
        assert follow_id is not None
    async with app_session(w.tenant) as db:
        (await db.get_one(m.AgentRun, follow_id)).state = "running"
    return sub_id, wake_id, follow_id


@pytest.mark.parametrize("kind", ["hand", "board"])
async def test_work_that_goes_on_stays_its_persons_by_id(
    app_session: AppSessionFactory, redis_url: str, kind: str
) -> None:
    async with _http() as c:
        w = await _world(app_session, c)
        *work, follow = await _go_on(app_session, w, await _start(app_session, c, w, "mona", kind))
        await _rename(c, app_session, w.tenant, "mona", "monika")
        for run_id in work:
            assert await _doors(app_session, c, w, run_id, "mona") == set()
            assert await _doors(app_session, c, w, run_id, "monika") == _ALL
        # Told to act for nobody (the approver's own words): nobody's (R56).
        await _nobodys(app_session, c, w, follow)
        assert await _doors(app_session, c, w, follow, "monika") == set()


async def test_a_messenger_turn_carries_its_members_id(
    app_session: AppSessionFactory, redis_url: str
) -> None:
    async with _http() as c:
        w = await _world(app_session, c)
    async with app_session(w.tenant) as db:
        mona = await _member(db, w.tenant, "mona")
        await continue_free_text(
            db,
            FakeChannel(),
            tenant_id=w.tenant,
            channel="telegram",
            member=mona,
            text=ChannelFreeText(external_id="1", text="hello"),
        )
    async with app_session(w.tenant) as db:
        run = (await db.execute(select(m.AgentRun))).scalar_one()
        assert run.context["for_member"] == str(mona.id)
        mona = await _member(db, w.tenant, "mona")
        assert await may_watch_run(db, member=mona, run_id=run.id, token_role="org_admin")


async def test_a_run_is_labelled_with_the_member_who_started_it(
    app_session: AppSessionFactory, redis_url: str
) -> None:
    async with _http() as c:
        w = await _world(app_session, c)
        run_id = await _start(app_session, c, w, "mona", "hand")
        await _rename(c, app_session, w.tenant, "mona", "monika")
        await _sign_in(c, w, "mona")
    async with app_session(w.tenant) as db:
        for subject in ("mona", "monika"):
            (await _member(db, w.tenant, subject)).display_name = subject.title()
        await db.flush()
        run = await db.get_one(m.AgentRun, run_id)
        assert (await trigger_names(db, [run], tenant_id=w.tenant))[run_id][
            "started_by"
        ] == "Monika"


# -- What a run may use ----------------------------------------------------------


async def test_a_freed_name_lends_a_parked_run_neither_login_nor_data_rights(
    app_session: AppSessionFactory, redis_url: str
) -> None:
    """A run may go on long after its person left: it must not then act in the
    account, or with the rights, of whoever holds the name by now."""
    async with _http() as c:
        w = await _world(app_session, c)
        by_hand = await _start(app_session, c, w, "mona", "hand")
        old = await _insert(app_session, w, "manual", {"originating_operator": "mona"})
        async with app_session(w.tenant) as db:
            mona = (await _member(db, w.tenant, "mona")).id
            run = await db.get_one(m.AgentRun, by_hand)
            assert (await resolve_acting_person(db, run)).member_id == mona
            assert (await resolve_asker(db, run)).member_id == mona
        await _remove(c, app_session, w, "mona")
        await _sign_in(c, w, "mona")
    async with app_session(w.tenant) as db:
        for run_id in (by_hand, old):
            run = await db.get_one(m.AgentRun, run_id)
            assert (await resolve_acting_person(db, run)).member_id is None
            asker = await resolve_asker(db, run)
            assert (asker.kind, asker.member_id) == ("unidentified", None)


# -- Seeing a chat's run, and steering it (R55) ----------------------------------


async def _colleagues_turn(
    app_session: AppSessionFactory, c: AsyncClient, w: _World
) -> tuple[uuid.UUID, uuid.UUID]:
    """(mona's own turn, a turn `boss`, an admin, wrote in the same chat), both
    running. No door lets a colleague post there today: runs from before may."""
    own = await _start(app_session, c, w, "mona", "chat")
    async with app_session(w.tenant) as db:
        ctx = (await db.get_one(m.AgentRun, own)).context
        session = await db.get_one(m.ChatSession, uuid.UUID(ctx["chat_session_id"]))
        boss = await _member(db, w.tenant, "boss")
        _message, run = await send_message(
            db,
            session=session,
            tenant_id=w.tenant,
            message="do it",
            originating_operator="boss",
            operator_role="org_admin",
            author_member_id=boss.id,
            acting_member=boss,
        )
        assert run is not None
        run_id = run.id
    async with app_session(w.tenant) as db:
        (await db.get_one(m.AgentRun, run_id)).state = "running"
    return own, run_id


@pytest.mark.parametrize("freed", [False, True])
async def test_a_colleagues_turn_in_her_chat_is_seen_but_not_steered(
    app_session: AppSessionFactory, redis_url: str, freed: bool
) -> None:
    async with _http() as c:
        w = await _world(app_session, c)
        own, theirs = await _colleagues_turn(app_session, c, w)
        name = "mona"
        if freed:
            # Not even once she holds the writer's name.
            await _remove(c, app_session, w, "boss")
            await _rename(c, app_session, w.tenant, "mona", "boss")
            name = "boss"
        assert await _doors(app_session, c, w, own, name) == _seen_as_own("chat")
        assert await _doors(app_session, c, w, theirs, name) == {"watch", "files", "stop"}
        assert await _doors(app_session, c, w, theirs, "root") == set()


@pytest.mark.parametrize(
    ("key", "value"), [("for_member", None), ("acting_person_withheld", "someone_elses_words")]
)
async def test_her_turn_without_the_writers_id_or_withheld_is_not_steered(
    app_session: AppSessionFactory, redis_url: str, key: str, value: str | None
) -> None:
    async with _http() as c:
        w = await _world(app_session, c)
        run_id = await _start(app_session, c, w, "mona", "chat")
        async with app_session(w.tenant) as db:
            run = await db.get_one(m.AgentRun, run_id)
            run.context = {**run.context, key: value}
        assert await _doors(app_session, c, w, run_id, "mona") == {"watch", "files", "stop"}


async def test_what_was_accepted_for_a_colleagues_turn_is_not_delivered(
    app_session: AppSessionFactory, redis_url: str
) -> None:
    from oc8.runtime.run_inputs import consume_run_inputs, steering_went_stale

    async with _http() as c:
        w = await _world(app_session, c)
        _own, theirs = await _colleagues_turn(app_session, c, w)
    async with app_session(w.tenant) as db:
        run = await db.get_one(m.AgentRun, theirs)
        mona = await _member(db, w.tenant, "mona")
        row = m.RunInput(
            tenant_id=w.tenant, run_id=theirs, author_member_id=mona.id, text="and pay it"
        )
        db.add(row)
        await db.flush()
        # Nor carried over into a turn of its own.
        refused = await carry_over._refusal(
            db, run=run, session_id=uuid.UUID(run.context["chat_session_id"]), rows=[row]
        )
        assert refused == "the run is not the chat owner's"
        assert await consume_run_inputs(db, run_id=theirs, step=1) == []
        # One a former release delivered stops the run.
        row.consumed_step = 1
        await db.flush()
        assert await steering_went_stale(db, run) is True


async def test_a_colleagues_turn_reads_no_file_of_her_other_runs(
    app_session: AppSessionFactory, redis_url: str
) -> None:
    async with _http() as c:
        w = await _world(app_session, c)
        own, theirs = await _colleagues_turn(app_session, c, w)
    async with app_session(w.tenant) as db:
        file = m.FileAttachment(
            tenant_id=w.tenant,
            owner_type="agent_run",
            owner_id=own,
            filename="offer.pdf",
            content_type="application/pdf",
            size_bytes=3,
            bucket_key=f"k/{uuid.uuid4()}",
        )
        db.add(file)
        await db.flush()
        files = RunFiles(tenant_id=w.tenant, agent_id=w.agent, run_id=theirs)
        assert await files.find_by_id(db, str(file.id)) is None


async def test_she_does_not_answer_the_question_of_a_colleagues_turn(
    app_session: AppSessionFactory, redis_url: str
) -> None:
    """Not even once she holds the writer's name; her own turn's she does."""
    async with _http() as c:
        w = await _world(app_session, c)
        own, theirs = await _colleagues_turn(app_session, c, w)
        await _remove(c, app_session, w, "boss")
        await _rename(c, app_session, w.tenant, "mona", "boss")
        codes = []
        for run_id in (theirs, own):
            async with app_session(w.tenant) as db:
                run = await db.get_one(m.AgentRun, run_id)
                run.state = "waiting_for_input"
                question = m.Clarification(
                    tenant_id=w.tenant, run_id=run_id, agent_id=w.agent, question="Which?"
                )
                db.add(question)
                await db.flush()
                path = f"/api/v1/chat/sessions/{run.context['chat_session_id']}/questions"
                path += f"/{question.id}/answer"
            r = await c.post(path, json={"text": "all"}, headers=_as(w.tenant, "boss"))
            codes.append(r.status_code)
    assert codes == [404, 200]


async def test_a_question_parked_before_the_writers_id_is_still_answered(
    app_session: AppSessionFactory, redis_url: str
) -> None:
    """Else it could be neither answered nor stopped, and would block the chat.
    Never when the turn says the words were somebody else's."""
    async with _http() as c:
        w = await _world(app_session, c)
        run_id = await _start(app_session, c, w, "mona", "chat")
        codes = []
        for withheld in ({"acting_person_withheld": "someone_elses_words"}, {}):
            async with app_session(w.tenant) as db:
                run = await db.get_one(m.AgentRun, run_id)
                kept = {k: v for k, v in run.context.items() if k != "for_member"}
                kept.pop("acting_person_withheld", None)
                run.context, run.state = {**kept, **withheld}, "waiting_for_input"
                question = m.Clarification(
                    tenant_id=w.tenant, run_id=run_id, agent_id=w.agent, question="Which?"
                )
                db.add(question)
                await db.flush()
                path = f"/api/v1/chat/sessions/{run.context['chat_session_id']}/questions"
                path += f"/{question.id}/answer"
            r = await c.post(path, json={"text": "all"}, headers=_as(w.tenant, "mona"))
            codes.append(r.status_code)
    assert codes == [404, 200]


# -- The recorded role claim (R55) -----------------------------------------------


async def _claims(
    app_session: AppSessionFactory, w: _World, run_id: uuid.UUID, subject: str
) -> tuple[bool, str | None, str | None]:
    """What the run's recorded claim gives `subject`, the chat's member: into
    the department, for a run right, and for borrowing knowledge."""
    async with app_session(w.tenant) as db:
        run = await db.get_one(m.AgentRun, run_id)
        person = await _member(db, w.tenant, subject)
        session = await db.get_one(m.ChatSession, uuid.UUID(run.context["chat_session_id"]))
        assert session.task_id is not None
        reaches = await _member_may_reach_department(
            db,
            tenant_id=w.tenant,
            task=await db.get_one(m.Task, session.task_id),
            department_id=w.department,
            run_id=run_id,
        )
        return (
            reaches,
            await person_token_role(db, tenant_id=w.tenant, run_id=run_id, person=person),
            await owner_token_role(db, tenant_id=w.tenant, run_id=run_id, owner=person),
        )


async def test_a_claim_counts_for_the_member_who_made_it_alone(
    app_session: AppSessionFactory, redis_url: str
) -> None:
    async with _http() as c:
        w = await _world(app_session, c)
        own, theirs = await _colleagues_turn(app_session, c, w)
        hers = (True, "org_admin", "org_admin")
        nothing = (False, None, None)
        assert await _claims(app_session, w, own, "mona") == hers
        assert await _claims(app_session, w, theirs, "mona") == nothing
        # By id: her new name keeps her claim, the writer's lends her none.
        await _remove(c, app_session, w, "boss")
        await _rename(c, app_session, w.tenant, "mona", "boss")
        assert await _claims(app_session, w, own, "boss") == hers
        assert await _claims(app_session, w, theirs, "boss") == nothing
        async with app_session(w.tenant) as db:
            run = await db.get_one(m.AgentRun, own)
            run.context = {k: v for k, v in run.context.items() if k != "for_member"}
        assert await _claims(app_session, w, own, "boss") == nothing


async def test_a_wake_up_inherits_the_claim_of_the_same_members_turn_only(
    app_session: AppSessionFactory, redis_url: str
) -> None:
    async with _http() as c:
        w = await _world(app_session, c)
        own, theirs = await _colleagues_turn(app_session, c, w)
        woken = [(await _go_on(app_session, w, run_id))[1] for run_id in (own, theirs)]
        await _remove(c, app_session, w, "boss")
        await _rename(c, app_session, w.tenant, "mona", "boss")
    async with app_session(w.tenant) as db:
        mona = await _member(db, w.tenant, "boss")
        assert [
            await person_token_role(db, tenant_id=w.tenant, run_id=run_id, person=mona)
            for run_id in woken
        ] == ["org_admin", None]


async def test_what_goes_on_from_a_colleagues_turn_is_not_hers_to_steer(
    app_session: AppSessionFactory, redis_url: str
) -> None:
    async with _http() as c:
        w = await _world(app_session, c)
        _own, theirs = await _colleagues_turn(app_session, c, w)
        sub, _wake, follow = await _go_on(app_session, w, theirs)
        doors = await _doors(app_session, c, w, sub, "mona")
        assert {"watch", "stop"} <= doors and not doors & {"steering", "inputs"}
        await _nobodys(app_session, c, w, follow)


async def test_her_own_messenger_turn_stays_hers_to_steer(
    app_session: AppSessionFactory, redis_url: str
) -> None:
    async with _http() as c:
        w = await _world(app_session, c)
        async with app_session(w.tenant) as db:
            await continue_free_text(
                db,
                FakeChannel(),
                tenant_id=w.tenant,
                channel="telegram",
                member=await _member(db, w.tenant, "mona"),
                text=ChannelFreeText(external_id="1", text="hello"),
            )
        async with app_session(w.tenant) as db:
            run = (await db.execute(select(m.AgentRun))).scalar_one()
            run.state = "running"
            run_id, agent_id = run.id, run.agent_id
        oscar = _World(w.tenant, agent_id, w.department)
        assert {"steering", "inputs", "stop"} <= await _doors(app_session, c, oscar, run_id, "mona")


# -- Who the run may act as (fix round 1) ------------------------------------------


async def _acts_as(
    app_session: AppSessionFactory, w: _World, run_id: uuid.UUID, subject: str
) -> set[str]:
    """Every way the run works as `subject`, the chat's member."""
    async with app_session(w.tenant) as db:
        run = await db.get_one(m.AgentRun, run_id)
        her = await _member(db, w.tenant, subject)
        session = await db.get_one(m.ChatSession, uuid.UUID(run.context["chat_session_id"]))
        task = await db.get_one(m.Task, session.task_id)
        agent = await db.get_one(m.Agent, run.agent_id)
        on = {"tenant_id": w.tenant, "run_id": run_id}
        turn = await own_chat_turn(db, run)
        ways = {
            "actor": await _resolve_agent_actor(db, task=task, **on) is not None,
            "department": await _member_may_reach_department(
                db, task=task, department_id=w.department, **on
            ),
            "claim": await person_token_role(db, person=her, **on) is not None,
            "owner claim": await owner_token_role(db, owner=her, **on) is not None,
            "context": await _chat_owner_of_run(db, tenant_id=w.tenant, run=run) is not None,
            "files": await _chat_of_owner_run(db, agent=agent, **on) is not None,
            "notes": await member_behind_run_task(db, task=task, **on) == her.id,
            "account": (await resolve_acting_person(db, run)).member_id == her.id,
            "data rights": (await resolve_asker(db, run)).member_id == her.id,
            "own turn": turn is not None and turn.member_id == her.id,
        }
        return {way for way, open_ in ways.items() if open_}


_EVERY_WAY = {
    "actor",
    "department",
    "claim",
    "owner claim",
    "context",
    "files",
    "notes",
    "account",
    "data rights",
    "own turn",
}


async def _ask(app_session: AppSessionFactory, w: _World, run_id: uuid.UUID) -> str:
    """The run parks on a question; the path of the chat's answer door."""
    async with app_session(w.tenant) as db:
        run = await db.get_one(m.AgentRun, run_id)
        run.state = "waiting_for_input"
        question = m.Clarification(
            tenant_id=w.tenant, run_id=run_id, agent_id=run.agent_id, question="Which?"
        )
        db.add(question)
        await db.flush()
        chat = run.context["chat_session_id"]
        return f"/api/v1/chat/sessions/{chat}/questions/{question.id}/answer"


async def _answers(
    app_session: AppSessionFactory, c: AsyncClient, w: _World, run_id: uuid.UUID, subject: str
) -> int:
    path = await _ask(app_session, w, run_id)
    return (await c.post(path, json={"text": "all"}, headers=_as(w.tenant, subject))).status_code


async def _regenerate(
    app_session: AppSessionFactory, c: AsyncClient, w: _World, run_id: uuid.UUID, subject: str
) -> uuid.UUID:
    """`subject` has the turn `run_id` answers answered again, at the door."""
    async with app_session(w.tenant) as db:
        run = await db.get_one(m.AgentRun, run_id)
        run.state = "done"
        chat, turn = run.context["chat_session_id"], run.context["reply_to_message_id"]
    r = await c.post(
        f"/api/v1/chat/sessions/{chat}/messages/{turn}/regenerate", headers=_as(w.tenant, subject)
    )
    assert r.status_code in (200, 201, 202), r.text
    again = uuid.UUID(r.json()["runId"])
    async with app_session(w.tenant) as db:
        (await db.get_one(m.AgentRun, again)).state = "running"
    return again


async def test_a_colleagues_turn_answered_again_does_not_act_as_her(
    app_session: AppSessionFactory, redis_url: str
) -> None:
    async with _http() as c:
        w = await _world(app_session, c)
        own, theirs = await _colleagues_turn(app_session, c, w)
        again = await _regenerate(app_session, c, w, theirs, "mona")
        async with app_session(w.tenant) as db:
            ctx = (await db.get_one(m.AgentRun, again)).context
            assert ctx["acting_person_withheld"] == "someone_elses_words"
            assert ctx["operator_role"] == "org_admin"
        _sub, wake, _follow = await _go_on(app_session, w, again)
        for run_id in (again, wake):
            assert await _acts_as(app_session, w, run_id, "mona") == set()
            doors = await _doors(app_session, c, w, run_id, "mona")
            assert "stop" in doors and not doors & {"steering", "inputs"}
            assert await _answers(app_session, c, w, run_id, "mona") == 404

        mine = await _regenerate(app_session, c, w, own, "mona")
        assert await _acts_as(app_session, w, mine, "mona") == _EVERY_WAY
        _sub, wake, _follow = await _go_on(app_session, w, mine)
        # A wake-up works for her, but is no turn of hers: "department" asks
        # the run's own claim, which a wake-up has none of.
        assert {"actor", "claim", "notes", "account", "data rights"} <= await _acts_as(
            app_session, w, wake, "mona"
        )
        assert await _answers(app_session, c, w, mine, "mona") == 200


async def _as_before(
    app_session: AppSessionFactory, w: _World, run_id: uuid.UUID, **changes: Any
) -> None:
    """The run as an earlier release left it: no writer's id."""
    async with app_session(w.tenant) as db:
        run = await db.get_one(m.AgentRun, run_id)
        ctx = {k: v for k, v in run.context.items() if k != "for_member"} | changes
        run.context = {k: v for k, v in ctx.items() if v is not None}


@pytest.mark.parametrize("door", ["web", "messenger"])
@pytest.mark.parametrize(
    ("operator", "person", "more", "answered"),
    [
        ("mona", None, {}, True),
        (None, "mona", {}, True),
        (None, None, {}, False),
        (None, "boss", {}, False),
        (None, "oc8:several-people", {}, False),
        ("mona", None, {"acting_person_withheld": "no_acting_person"}, False),
        ("mona", None, {"wake_of_run_id": "x"}, False),
        ("mona", None, {"parent_run_id": "x"}, False),
    ],
)
async def test_only_her_own_old_turn_is_answered_by_name(
    app_session: AppSessionFactory,
    redis_url: str,
    door: str,
    operator: str | None,
    person: str | None,
    more: dict[str, str],
    answered: bool,
) -> None:
    """And the answer makes nobody the writer: it still acts as nobody."""
    async with _http() as c:
        w = await _world(app_session, c)
        run_id = await _start(app_session, c, w, "mona", "chat")
        changes = {"originating_operator": operator, "for_person": person, **more}
        if door == "messenger":
            question = {"id": "q", "prompt": "Which?"}
            changes |= {"chat_channel": "telegram", "chat_channel_external_id": "1"}
            changes["pending_questions"] = [question]
        await _as_before(app_session, w, run_id, **changes)
        if door == "web":
            assert await _answers(app_session, c, w, run_id, "mona") == (200 if answered else 404)
        else:
            await _ask(app_session, w, run_id)
            async with app_session(w.tenant) as db:
                await continue_free_text(
                    db,
                    FakeChannel(),
                    tenant_id=w.tenant,
                    channel="telegram",
                    member=await _member(db, w.tenant, "mona"),
                    text=ChannelFreeText(external_id="1", text="all"),
                )
            async with app_session(w.tenant) as db:
                state = (await db.get_one(m.AgentRun, run_id)).state
                assert state == ("queued" if answered else "waiting_for_input")
        assert await _acts_as(app_session, w, run_id, "mona") == set()


async def test_what_goes_on_from_a_colleagues_old_turn_is_never_hers(
    app_session: AppSessionFactory, redis_url: str
) -> None:
    """Not once she holds the writer's freed name either."""
    async with _http() as c:
        w = await _world(app_session, c)
        _own, theirs = await _colleagues_turn(app_session, c, w)
        await _as_before(app_session, w, theirs)
        _sub, wake, _follow = await _go_on(app_session, w, theirs)
        async with app_session(w.tenant) as db:
            ctx = (await db.get_one(m.AgentRun, wake)).context
            assert "for_member" not in ctx and ctx["originating_operator"] == "boss"
        await _remove(c, app_session, w, "boss")
        await _rename(c, app_session, w.tenant, "mona", "boss")
        for run_id in (wake, theirs):
            assert await _acts_as(app_session, w, run_id, "boss") == set()
            assert await _answers(app_session, c, w, run_id, "boss") == 404
            doors = await _doors(app_session, c, w, run_id, "boss")
            assert "stop" in doors and not doors & {"steering", "inputs"}


@pytest.mark.parametrize("old", [False, True])
async def test_the_writers_freed_name_opens_neither_her_notes_nor_her_files(
    app_session: AppSessionFactory, redis_url: str, old: bool
) -> None:
    async with _http() as c:
        w = await _world(app_session, c)
        own, theirs = await _colleagues_turn(app_session, c, w)
        if old:
            await _as_before(app_session, w, theirs, acting_person_withheld=None)
        assert await _acts_as(app_session, w, own, "mona") == _EVERY_WAY
        await _remove(c, app_session, w, "boss")
        await _rename(c, app_session, w.tenant, "mona", "boss")
        assert await _acts_as(app_session, w, theirs, "boss") == set()
        # Her own turn stays hers under her new name.
        assert await _acts_as(app_session, w, own, "boss") == _EVERY_WAY


async def test_oscar_delegates_nothing_for_a_colleagues_words(
    app_session: AppSessionFactory, redis_url: str
) -> None:
    """Not even where her assigned role alone, without any claim, would do."""
    async with _http() as c:
        w = await _world(app_session, c)
        own, theirs = await _colleagues_turn(app_session, c, w)
    async with app_session(w.tenant) as db:
        mona = await _member(db, w.tenant, "mona")
        role = m.Role(tenant_id=w.tenant, name="Runner", kind="human")
        db.add(role)
        await db.flush()
        db.add(m.RolePermission(tenant_id=w.tenant, role_id=role.id, permission=RUN_START))
        mona.role_id = role.id
        db.add(
            m.OrgMemberDepartment(
                tenant_id=w.tenant,
                member_id=mona.id,
                department_id=w.department,
                seat_role="dept_viewer",
            )
        )
        run = await db.get_one(m.AgentRun, own)
        session = await db.get_one(m.ChatSession, uuid.UUID(run.context["chat_session_id"]))
        task = await db.get_one(m.Task, session.task_id)
        oscar = (
            await db.execute(select(m.Agent).where(m.Agent.is_tenant_assistant.is_(True)))
        ).scalar_one()
        started = []
        for run_id in (own, theirs):
            out, sub = await _delegate(
                db,
                tenant_id=w.tenant,
                agent=oscar,
                task=task,
                mcp_conn=None,
                run_id=run_id,
                tc=ToolCall(
                    id="d",
                    name="delegate_task",
                    arguments={"agent_id": str(w.agent), "task_text": "t"},
                ),
            )
            started.append((sub is not None, out))
    assert [ok for ok, _out in started] == [True, False], started


async def test_a_decision_after_the_chat_is_gone_is_carried_out_for_nobody(
    app_session: AppSessionFactory, redis_url: str
) -> None:
    async with _http() as c:
        w = await _world(app_session, c)
        run_id = await _start(app_session, c, w, "mona", "chat")
        sub_id, _wake, _follow = await _go_on(app_session, w, run_id)
        async with app_session(w.tenant) as db:
            sub = await db.get_one(m.AgentRun, sub_id)
            mona = await _member(db, w.tenant, "mona")
            assert (await resolve_acting_person(db, sub)).member_id == mona.id
            await db.delete(await db.get(m.ChatSession, uuid.UUID(sub.context["chat_session_id"])))
            card = m.ApprovalRequest(
                tenant_id=w.tenant,
                agent_id=w.agent,
                department_id=w.department,
                action_type="decision",
                title="t",
                status="approved",
                decided_by=(await _member(db, w.tenant, "root")).id,
                payload={"run_id": str(sub_id), "for_person": "mona"},
            )
            db.add(card)
            await db.flush()
            follow_id = await carry_out_decision(
                db, approval=card, decision="approve", reason="", option=None
            )
        assert follow_id is not None
        async with app_session(w.tenant) as db:
            follow = await db.get_one(m.AgentRun, follow_id)
            follow.state = "running"
            assert "on_behalf_of" not in follow.context
            assert (await resolve_acting_person(db, follow)).member_id is None
            assert (await resolve_asker(db, follow)).member_id is None
        await _nobodys(app_session, c, w, follow_id)


@pytest.mark.parametrize("kind", _KINDS)
async def test_the_run_doors_take_words_from_its_person_alone(
    app_session: AppSessionFactory, redis_url: str, kind: str
) -> None:
    async with _http() as c:
        w = await _world(app_session, c)
        run_id = await _start(app_session, c, w, "mona", kind)

        async def write(run: uuid.UUID, subject: str, door: str) -> tuple[int, str]:
            body = {"body": "pay it"} if door == "message" else {"answer": "pay it"}
            r = await c.post(
                f"/api/v1/runs/{run}/{door}", json=body, headers=_as(w.tenant, subject)
            )
            return r.status_code, str(r.json().get("detail"))

        for door in ("message", "answer"):
            if door == "answer":
                if kind == "chat":
                    await _ask(app_session, w, run_id)
                else:
                    async with app_session(w.tenant) as db:
                        (await db.get_one(m.AgentRun, run_id)).state = "waiting_for_input"
                        db.add(
                            m.Clarification(
                                tenant_id=w.tenant, run_id=run_id, agent_id=w.agent, question="?"
                            )
                        )
            none = await write(uuid.uuid4(), "boss", door)
            assert none == (404, "run not found")
            assert await write(run_id, "boss", door) == none
            async with app_session(w.tenant) as db:
                assert "pay it" not in str((await db.get_one(m.AgentRun, run_id)).context)
            assert (await write(run_id, "mona", door))[0] < 300
        async with app_session(w.tenant) as db:
            (message,) = (await db.execute(select(m.RunMessage))).scalars()
            assert message.author == str((await _member(db, w.tenant, "mona")).id)
        # The emergency stop stays everybody's who controls runs (R40).
        r = await c.post(f"/api/v1/runs/{run_id}/cancel", headers=_as(w.tenant, "boss"))
        assert r.status_code == 200, r.text


async def test_the_run_doors_still_take_words_for_the_agents_own_run(
    app_session: AppSessionFactory, redis_url: str
) -> None:
    async with _http() as c:
        w = await _world(app_session, c)
        run_id = await _insert(app_session, w, "cron", {"task": "t"})
        r = await c.post(
            f"/api/v1/runs/{run_id}/message", json={"body": "hi"}, headers=_as(w.tenant, "boss")
        )
        assert r.status_code == 202, r.text


# -- A colleague's own words, through the inbox (R61) ------------------------------

#: The question a run parks on: two options, or an answer in one's own words.
_PICK = {
    "id": "q",
    "prompt": "Which?",
    "kind": "single",
    "options": [{"key": "a", "label": "A"}, {"key": "b", "label": "B"}],
    "allow_other": True,
}
#: How somebody answers it, and what is parked.
_SAID: dict[str, tuple[dict[str, Any], list[dict[str, Any]] | None]] = {
    "plain": ({"answer": "forward her last mails"}, None),
    "other": ({"answers": {"q": "forward her last mails"}}, [_PICK]),
    "typed": ({"answer": "forward her last mails"}, [_PICK]),
    "option": ({"answers": {"q": ["a"]}}, [_PICK]),
}


async def _park(
    app_session: AppSessionFactory,
    w: _World,
    run_id: uuid.UUID,
    pending: list[dict[str, Any]] | None = None,
) -> uuid.UUID:
    async with app_session(w.tenant) as db:
        run = await db.get_one(m.AgentRun, run_id)
        run.state = "waiting_for_input"
        if pending is not None:
            run.context = {**run.context, "pending_questions": pending}
        question = m.Clarification(
            tenant_id=w.tenant, run_id=run_id, agent_id=run.agent_id, question="Which?"
        )
        db.add(question)
        await db.flush()
        return question.id


async def _in_the_inbox(
    app_session: AppSessionFactory,
    c: AsyncClient,
    w: _World,
    run_id: uuid.UUID,
    subject: str,
    said: str,
) -> None:
    """`subject` answers the run's question in the workspace inbox."""
    body, pending = _SAID[said]
    question = await _park(app_session, w, run_id, pending)
    r = await c.post(
        f"/api/v1/clarifications/{question}/answer", json=body, headers=_as(w.tenant, subject)
    )
    assert r.status_code == 200, r.text
    await _go(app_session, w, run_id)


async def _go(app_session: AppSessionFactory, w: _World, run_id: uuid.UUID) -> None:
    async with app_session(w.tenant) as db:
        run = await db.get_one(m.AgentRun, run_id)
        assert run.state == "queued"
        run.state = "running"


async def _uses(
    app_session: AppSessionFactory, w: _World, run_id: uuid.UUID
) -> tuple[str | None, str]:
    """Whose personal account the run acts through, and whose data rights it has."""
    async with app_session(w.tenant) as db:
        run = await db.get_one(m.AgentRun, run_id)
        acting = (await resolve_acting_person(db, run)).member_id
        asker = await resolve_asker(db, run)
        names = {mm.id: mm.subject for mm in (await db.execute(select(m.OrgMember))).scalars()}
        rights = names[asker.member_id] if asker.member_id else asker.kind
        return (names[acting] if acting else None), rights


@pytest.mark.parametrize("said", ["plain", "other", "typed"])
@pytest.mark.parametrize("kind", _KINDS)
async def test_a_colleagues_words_end_her_part_in_her_run(
    app_session: AppSessionFactory, redis_url: str, kind: str, said: str
) -> None:
    async with _http() as c:
        w = await _world(app_session, c)
        run_id = await _start(app_session, c, w, "mona", kind)
        assert await _uses(app_session, w, run_id) == ("mona", "mona")
        await _in_the_inbox(app_session, c, w, run_id, "boss", said)
        assert await _uses(app_session, w, run_id) == (None, "unidentified")
        if kind == "chat":
            assert await _acts_as(app_session, w, run_id, "mona") == set()

        # Still hers to see and to stop, and nobody's to steer, nor the agent's own.
        seen = _seen_as_own(kind) - {"steering", "inputs"}
        assert await _doors(app_session, c, w, run_id, "mona") == seen
        assert await _doors(app_session, c, w, run_id, "boss") == set()
        async with app_session(w.tenant) as db:
            run = await db.get_one(m.AgentRun, run_id)
            assert not await is_autonomous_run(db, run)
            assert not await is_colleague_run(db, run, await _member(db, w.tenant, "mona"))

        # Nor does it come back with her own words.
        await _in_the_inbox(app_session, c, w, run_id, "mona", "plain")
        assert await _uses(app_session, w, run_id) == (None, "unidentified")
        # The emergency stop stays.
        r = await c.post(f"/api/v1/runs/{run_id}/cancel", headers=_as(w.tenant, "root"))
        assert r.status_code < 300, r.text


@pytest.mark.parametrize("kind", _KINDS)
async def test_words_nobody_can_name_end_her_part_too(
    app_session: AppSessionFactory, redis_url: str, kind: str
) -> None:
    async with _http() as c:
        w = await _world(app_session, c)
        run_id = await _start(app_session, c, w, "mona", kind)
        await _park(app_session, w, run_id)
        async with app_session(w.tenant) as db:
            run = await db.get_one(m.AgentRun, run_id)
            await resolve_clarification(db, run=run, answer="do it", answered_by=None)
        await _go(app_session, w, run_id)
        assert await _uses(app_session, w, run_id) == (None, "unidentified")
        assert "watch" in await _doors(app_session, c, w, run_id, "mona")


@pytest.mark.parametrize(
    ("who", "said"), [("boss", "option"), ("mona", "plain"), ("mona", "other")]
)
@pytest.mark.parametrize("kind", _KINDS)
async def test_an_offered_option_or_her_own_words_change_nothing(
    app_session: AppSessionFactory, redis_url: str, kind: str, who: str, said: str
) -> None:
    async with _http() as c:
        w = await _world(app_session, c)
        run_id = await _start(app_session, c, w, "mona", kind)
        await _in_the_inbox(app_session, c, w, run_id, who, said)
        assert await _uses(app_session, w, run_id) == ("mona", "mona")
        assert await _doors(app_session, c, w, run_id, "mona") == _seen_as_own(kind)
        if kind == "chat":
            assert await _acts_as(app_session, w, run_id, "mona") == _EVERY_WAY


async def test_she_answers_by_id_not_by_name(
    app_session: AppSessionFactory, redis_url: str
) -> None:
    async with _http() as c:
        w = await _world(app_session, c)
        run_id = await _start(app_session, c, w, "mona", "hand")
        await _rename(c, app_session, w.tenant, "mona", "monika")
        await _sign_in(c, w, "mona")  # somebody else, under her old name
        await _in_the_inbox(app_session, c, w, run_id, "mona", "plain")
        assert (await _uses(app_session, w, run_id))[0] is None


@pytest.mark.parametrize("said", ["plain", "option"])
async def test_a_colleagues_words_end_the_use_of_the_schedules_creator(
    app_session: AppSessionFactory, redis_url: str, said: str
) -> None:
    """Automatic work: it answers to whoever wrote into it (R17), as before."""
    async with _http() as c:
        w = await _world(app_session, c)
        async with app_session(w.tenant) as db:
            trigger = m.Trigger(
                tenant_id=w.tenant,
                agent_id=w.agent,
                kind="cron",
                cron_expression="0 9 * * *",
                task_text="t",
                created_by_member_id=(await _member(db, w.tenant, "mona")).id,
            )
            db.add(trigger)
            await db.flush()
            context = {"task": "t", "trigger_id": str(trigger.id)}
        run_id = await _insert(app_session, w, "cron", context)
        assert await _uses(app_session, w, run_id) == ("mona", "automatic")
        await _in_the_inbox(app_session, c, w, run_id, "boss", said)
        doors = await _doors(app_session, c, w, run_id, "mona")
        if said == "option":
            assert await _uses(app_session, w, run_id) == ("mona", "boss")
            assert doors == _ALL
        else:
            assert await _uses(app_session, w, run_id) == (None, "boss")
            assert doors == {"live", "watch", "files", "stop"}
        assert await _doors(app_session, c, w, run_id, "boss") == set()


async def test_words_in_the_agents_own_run_leave_it_the_managers(
    app_session: AppSessionFactory, redis_url: str
) -> None:
    async with _http() as c:
        w = await _world(app_session, c)
        run_id = await _insert(app_session, w, "cron", {"trigger_id": str(uuid.uuid4())})
        await _in_the_inbox(app_session, c, w, run_id, "boss", "plain")
        assert await _uses(app_session, w, run_id) == (None, "boss")
        assert await _doors(app_session, c, w, run_id, "mona") == _ALL - {"files"}
        async with app_session(w.tenant) as db:
            run = await db.get_one(m.AgentRun, run_id)
            assert "acting_person_withheld" not in run.context


@pytest.mark.parametrize("kind", _KINDS)
async def test_what_goes_on_after_a_colleagues_words_is_without_her(
    app_session: AppSessionFactory, redis_url: str, kind: str
) -> None:
    async with _http() as c:
        w = await _world(app_session, c)
        run_id = await _start(app_session, c, w, "mona", kind)
        await _in_the_inbox(app_session, c, w, run_id, "boss", "plain")
        for after in await _go_on(app_session, w, run_id):
            assert await _uses(app_session, w, after) == (None, "unidentified")


async def test_a_sub_run_from_before_the_words_does_not_bring_her_back(
    app_session: AppSessionFactory, redis_url: str
) -> None:
    """Its result wakes the lead whose run her part in ended."""
    async with _http() as c:
        w = await _world(app_session, c)
        run_id = await _start(app_session, c, w, "mona", "hand")
        sub_id, _wake, _follow = await _go_on(app_session, w, run_id)
        await _in_the_inbox(app_session, c, w, run_id, "boss", "plain")
    async with app_session(w.tenant) as db:
        sub = await db.get_one(m.AgentRun, sub_id)
        helper = m.Agent(tenant_id=w.tenant, department_id=w.department, name="H")
        db.add(helper)
        await db.flush()
        wake_id = await _maybe_wake_parent(
            db,
            repo=RunRepository(db),
            tenant_id=w.tenant,
            parent_task_id=uuid.UUID(sub.context["parent_task_id"]),
            delegation_depth=1,
            finished_agent_id=helper.id,
            sub_task_label="t",
            output="done",
            succeeded=True,
            mcp_conn=None,
            acting=await resolve_acting_person(db, sub),
            finished_run_id=sub.id,
            originating_operator="mona",
            for_member=sub.context["for_member"],
        )
    assert wake_id is not None
    assert await _uses(app_session, w, wake_id) == (None, "unidentified")


# -- After a colleague's words: she stops her run and answers it (R63) --------------


async def _as_a_viewer(app_session: AppSessionFactory, w: _World) -> None:
    """Mona may start runs of her department's agents, and decide nothing."""
    async with app_session(w.tenant) as db:
        mona = await _member(db, w.tenant, "mona")
        role = m.Role(tenant_id=w.tenant, name="Runner", kind="human")
        db.add(role)
        await db.flush()
        db.add(m.RolePermission(tenant_id=w.tenant, role_id=role.id, permission=RUN_START))
        mona.role_id = role.id
        db.add(
            m.OrgMemberDepartment(
                tenant_id=w.tenant,
                member_id=mona.id,
                department_id=w.department,
                seat_role="dept_viewer",
            )
        )


async def _asked_to_stop(app_session: AppSessionFactory, w: _World, run_id: uuid.UUID) -> bool:
    async with app_session(w.tenant) as db:
        asked = select(m.RunCancellation.id).where(m.RunCancellation.run_id == run_id)
        return (await db.execute(asked)).first() is not None


async def test_a_viewer_is_not_shut_out_of_her_chat_by_a_colleagues_words(
    app_session: AppSessionFactory, redis_url: str
) -> None:
    async with _http() as c:
        w = await _world(app_session, c)
        await _as_a_viewer(app_session, w)
        run_id = await _start(app_session, c, w, "mona", "chat")
        await _in_the_inbox(app_session, c, w, run_id, "boss", "plain")
        viewer = _as(w.tenant, "mona", "member")

        r = await c.post(await _ask(app_session, w, run_id), json={"text": "all"}, headers=viewer)
        assert r.status_code == 200, r.text
        await _go(app_session, w, run_id)
        # Her answer brings neither account, data rights nor claim back.
        assert await _uses(app_session, w, run_id) == (None, "unidentified")
        assert await _acts_as(app_session, w, run_id, "mona") == set()
        for delivery in ("steer", "next_turn"):
            body = {"text": "hi", "delivery": delivery}
            r = await c.post(f"/api/v1/runs/{run_id}/inputs", json=body, headers=viewer)
            assert r.status_code == 404, r.text

        r = await c.post(f"/api/v1/runs/{run_id}/stop", headers=viewer)
        assert r.status_code == 202, r.text
        assert await _asked_to_stop(app_session, w, run_id)


@pytest.mark.parametrize("kind", ["hand", "board"])
async def test_she_answers_her_run_at_the_run_door_after_a_colleagues_words(
    app_session: AppSessionFactory, redis_url: str, kind: str
) -> None:
    async with _http() as c:
        w = await _world(app_session, c)
        run_id = await _start(app_session, c, w, "mona", kind)
        await _in_the_inbox(app_session, c, w, run_id, "boss", "plain")

        async def write(subject: str, door: str, body: dict[str, str]) -> int:
            r = await c.post(
                f"/api/v1/runs/{run_id}/{door}", json=body, headers=_as(w.tenant, subject)
            )
            return r.status_code

        await _park(app_session, w, run_id)
        for subject in ("mona", "boss"):
            assert await write(subject, "message", {"body": "hi"}) == 404
        assert await write("boss", "answer", {"answer": "all"}) == 404
        assert await write("mona", "answer", {"answer": "all"}) == 200
        assert await _uses(app_session, w, run_id) == (None, "unidentified")


async def test_a_colleagues_turn_is_not_answered_at_the_run_door_either(
    app_session: AppSessionFactory, redis_url: str
) -> None:
    async with _http() as c:
        w = await _world(app_session, c)
        _own, theirs = await _colleagues_turn(app_session, c, w)
        # Not even once somebody answered it in their own words.
        await _in_the_inbox(app_session, c, w, theirs, "root", "plain")
        again = await _regenerate(app_session, c, w, theirs, "mona")
        await _in_the_inbox(app_session, c, w, again, "root", "plain")
        for run_id in (theirs, again):
            await _park(app_session, w, run_id)
            r = await c.post(
                f"/api/v1/runs/{run_id}/answer",
                json={"answer": "all"},
                headers=_as(w.tenant, "mona"),
            )
            assert r.status_code == 404, r.text
            assert await _answers(app_session, c, w, run_id, "mona") == 404


@pytest.mark.parametrize("where", ["run", "sub-run"])
async def test_she_answers_the_wake_up_of_her_run_after_a_colleagues_words(
    app_session: AppSessionFactory, redis_url: str, where: str
) -> None:
    """Whether they went into her run or into the sub-run it handed work to,
    and one wake-up further down as well."""
    async with _http() as c:
        w = await _world(app_session, c)
        run_id = await _start(app_session, c, w, "mona", "chat")
        if where == "run":
            await _in_the_inbox(app_session, c, w, run_id, "boss", "plain")
            _sub, wake, _follow = await _go_on(app_session, w, run_id)
        else:
            sub, _wake, _follow = await _go_on(app_session, w, run_id)
            await _in_the_inbox(app_session, c, w, sub, "boss", "plain")
            wake = await _wakes(app_session, w, sub)
        _sub, further, _follow = await _go_on(app_session, w, wake)
        for woken in (wake, further):
            assert await _uses(app_session, w, woken) == (None, "unidentified")
            doors = await _doors(app_session, c, w, woken, "mona")
            assert "stop" in doors and not doors & {"steering", "inputs"}
            assert await _answers(app_session, c, w, woken, "mona") == 200


async def _wakes(app_session: AppSessionFactory, w: _World, sub_id: uuid.UUID) -> uuid.UUID:
    """The wake-up of the lead whose sub-run `sub_id` ends now."""
    async with app_session(w.tenant) as db:
        sub = await db.get_one(m.AgentRun, sub_id)
        helper = m.Agent(tenant_id=w.tenant, department_id=w.department, name="H")
        db.add(helper)
        await db.flush()
        keys = ("originating_operator", "for_person", "for_member", "chat_session_id", "door")
        wake_id = await _maybe_wake_parent(
            db,
            repo=RunRepository(db),
            tenant_id=w.tenant,
            parent_task_id=uuid.UUID(sub.context["parent_task_id"]),
            delegation_depth=1,
            finished_agent_id=helper.id,
            sub_task_label="t",
            output="done",
            succeeded=True,
            mcp_conn=None,
            acting=await resolve_acting_person(db, sub),
            finished_run_id=sub.id,
            **{k: sub.context[k] for k in keys if k in sub.context},
        )
        assert wake_id is not None
        (await db.get_one(m.AgentRun, wake_id)).state = "running"
        return wake_id


async def _writes_on_telegram(
    app_session: AppSessionFactory, w: _World, subject: str, text: str
) -> None:
    async with app_session(w.tenant) as db:
        await continue_free_text(
            db,
            FakeChannel(),
            tenant_id=w.tenant,
            channel="telegram",
            member=await _member(db, w.tenant, subject),
            text=ChannelFreeText(external_id="1", text=text),
        )


@pytest.mark.parametrize("turn", ["answered", "colleague's", "colleague's, parked"])
async def test_she_stops_and_answers_her_chat_from_a_messenger(
    app_session: AppSessionFactory, redis_url: str, turn: str
) -> None:
    async with _http() as c:
        w = await _world(app_session, c)
        await _writes_on_telegram(app_session, w, "mona", "hello")
        async with app_session(w.tenant) as db:
            run = (await db.execute(select(m.AgentRun))).scalar_one()
            run_id, run.state = run.id, "running"
            if turn != "answered":
                boss = await _member(db, w.tenant, "boss")
                run.context = {
                    **run.context,
                    "for_person": "boss",
                    "for_member": str(boss.id),
                    "acting_person_withheld": "someone_elses_words",
                }
        question = {"id": "q", "prompt": "Which?"}
        if turn == "answered":
            await _park(app_session, w, run_id)
            async with app_session(w.tenant) as db:
                boss = await _member(db, w.tenant, "boss")
                run = await db.get_one(m.AgentRun, run_id)
                await resolve_clarification(db, run=run, answer="do it", answered_by=boss.id)
            await _go(app_session, w, run_id)
        if turn != "colleague's":
            await _park(app_session, w, run_id, [question])
            await _writes_on_telegram(app_session, w, "mona", "all")
            async with app_session(w.tenant) as db:
                state = (await db.get_one(m.AgentRun, run_id)).state
            assert state == ("queued" if turn == "answered" else "waiting_for_input")
        else:
            # Her free text does not reach the colleague's running turn.
            await _writes_on_telegram(app_session, w, "mona", "and pay it")
            async with app_session(w.tenant) as db:
                assert (await db.execute(select(m.RunInput))).first() is None
        async with app_session(w.tenant) as db:
            for other in (await db.execute(select(m.AgentRun))).scalars():
                if other.id != run_id:
                    other.state = "done"
        assert not await _asked_to_stop(app_session, w, run_id)
        await _writes_on_telegram(app_session, w, "mona", "stop")
        assert await _asked_to_stop(app_session, w, run_id)


# -- Who the run could act for later (R63, point 2) ---------------------------------


@pytest.mark.parametrize(
    ("who", "said", "then"),
    [
        ("boss", "plain", (None, "boss")),
        ("boss", "option", ("mona", "boss")),
        ("mona", "plain", ("mona", "mona")),
    ],
)
@pytest.mark.parametrize("owner", ["silent", "none yet"])
async def test_consent_given_after_the_words_lends_no_account(
    app_session: AppSessionFactory,
    redis_url: str,
    owner: str,
    who: str,
    said: str,
    then: tuple[str | None, str],
) -> None:
    """A webhook's creator who has not agreed yet, or a schedule nobody owns."""
    async with _http() as c:
        w = await _world(app_session, c)
        async with app_session(w.tenant) as db:
            mona = (await _member(db, w.tenant, "mona")).id
            silent = owner == "silent"
            trigger = m.Trigger(
                tenant_id=w.tenant,
                agent_id=w.agent,
                kind="webhook" if silent else "cron",
                cron_expression=None if silent else "0 9 * * *",
                webhook_token=uuid.uuid4().hex if silent else None,
                task_text="t",
                created_by_member_id=mona if silent else None,
                acts_for_creator=False,
            )
            db.add(trigger)
            await db.flush()
            trigger_id = trigger.id
            context: dict[str, Any] = {"task": "t", "trigger_id": str(trigger_id)}
            if silent:
                context |= {"asker": {"kind": "automatic", "member_id": None, "outside": False}}
        run_id = await _insert(app_session, w, "webhook" if silent else "cron", context)
        await _in_the_inbox(app_session, c, w, run_id, who, said)
        # Until then it is the agent's own: its managers steer it, as before.
        assert {"steering", "inputs", "stop"} <= await _doors(app_session, c, w, run_id, "root")
        async with app_session(w.tenant) as db:
            trigger = await db.get_one(m.Trigger, trigger_id)
            trigger.acts_for_creator, trigger.created_by_member_id = True, mona
        if owner == "none yet" and who == "mona":
            then = (None, "mona")  # nobody could tell yet that it would be hers
        assert await _uses(app_session, w, run_id) == then
