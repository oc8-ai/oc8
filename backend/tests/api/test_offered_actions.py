"""What the app may offer a reader, as the routes answer it: each flag is asked
of the server and then held against the door it stands for."""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import select, update

from oc8 import models as m
from oc8.api.v1.chat import _redacted_run
from oc8.api.v1.run import run_to_dto
from oc8.data_rights.touched import AREAS_KEY, UNASKED_KEY
from tests.api.test_oscar_chats_are_private import _http, _member
from tests.api.test_oscar_chats_belong_to_a_member_id import _as
from tests.api.test_runs_belong_to_a_member_id import (
    _KINDS,
    _PICK,
    _as_a_viewer,
    _colleagues_turn,
    _in_the_inbox,
    _insert,
    _park,
    _start,
    _World,
    _world,
)
from tests.conftest import AppSessionFactory

pytestmark = pytest.mark.asyncio


async def _get(c: AsyncClient, w: _World, path: str, who: str, role: str = "org_admin") -> Any:
    r = await c.get(f"/api/v1/{path}", headers=_as(w.tenant, who, role))
    assert r.status_code == 200, r.text
    return r.json()


async def _session_of(app_session: AppSessionFactory, w: _World, run_id: uuid.UUID) -> str:
    async with app_session(w.tenant) as db:
        return str((await db.get_one(m.AgentRun, run_id)).context["chat_session_id"])


_TRIGGER_FIELDS: dict[str, dict[str, Any]] = {
    "cron": {"cron_expression": "0 9 * * *"},
    "event": {"event_source": "src", "event_type": "changed"},
    "webhook": {"webhook_token": "token"},
}


async def _triggered(
    app_session: AppSessionFactory,
    w: _World,
    kind: str,
    creator: str | None,
    *,
    agreed: bool = False,
    on_behalf: bool = False,
    stamped: bool = True,
    elsewhere: bool = False,
) -> uuid.UUID:
    """A run of a `kind` trigger `creator` set up. `agreed`: they let it use
    their account. `on_behalf`: it names them, as a flow's stage run does.
    `stamped`: it holds what they saw of its agent. `elsewhere`: the trigger is
    another agent's, which handed the work to this one."""
    context = {"task": "t"}
    async with app_session(w.tenant) as db:
        member_id = (await _member(db, w.tenant, creator)).id if creator is not None else None
        owner = w.agent
        if elsewhere:
            other = m.Agent(tenant_id=w.tenant, department_id=w.department, name="Other")
            db.add(other)
            await db.flush()
            owner = other.id
        trigger = m.Trigger(
            tenant_id=w.tenant,
            agent_id=owner,
            kind=kind,
            task_text="t",
            created_by_member_id=member_id,
            acts_for_creator=agreed,
            access_fingerprint="seen" if stamped else None,
            **_TRIGGER_FIELDS[kind],
        )
        db.add(trigger)
        await db.flush()
        context["trigger_id"] = str(trigger.id)
    if on_behalf:
        context["on_behalf_of"] = str(member_id)
    return await _insert(app_session, w, kind, context)


async def _schedule_of(app_session: AppSessionFactory, w: _World, subject: str) -> uuid.UUID:
    """A run of a schedule `subject` created: it may use their account."""
    return await _triggered(app_session, w, "cron", subject)


# -- Stopping, apart from writing --------------------------------------------------


async def test_steering_says_who_may_stop_a_run_they_may_not_write_to(
    app_session: AppSessionFactory, redis_url: str
) -> None:
    async with _http() as c:
        w = await _world(app_session, c)
        own, theirs = await _colleagues_turn(app_session, c, w)
        async with app_session(w.tenant) as db:
            boss = await _member(db, w.tenant, "boss")
            db.add(
                m.RunInput(
                    tenant_id=w.tenant, run_id=theirs, author_member_id=boss.id, text="and pay it"
                )
            )
        mine = await _get(c, w, f"runs/{own}/steering", "mona")
        assert (mine["mayWrite"], mine["mayStop"]) == (True, True)
        seen = await _get(c, w, f"runs/{theirs}/steering", "mona")
        assert (seen["mayWrite"], seen["mayStop"]) == (False, True)
        # Nothing to write with, and not what the colleague wrote.
        assert (seen["acceptsInputs"], seen["inputs"]) == (False, [])
        stranger = await c.get(f"/api/v1/runs/{theirs}/steering", headers=_as(w.tenant, "root"))
        assert stranger.status_code == 404

        async with app_session(w.tenant) as db:
            (await db.get_one(m.AgentRun, own)).state = "done"
        over = await _get(c, w, f"runs/{own}/steering", "mona")
        assert (over["mayWrite"], over["mayStop"]) == (False, False)


# -- The run page: its answer box and its stop ---------------------------------------


@pytest.mark.parametrize("kind", [*_KINDS, "cron"])
async def test_a_run_says_who_may_answer_it(
    app_session: AppSessionFactory, redis_url: str, kind: str
) -> None:
    async with _http() as c:
        w = await _world(app_session, c)
        if kind == "cron":
            run_id = await _insert(app_session, w, "cron", {"task": "t"})
        else:
            run_id = await _start(app_session, c, w, "mona", kind)
        # Said before it asks: the app learns of a question from an event, not
        # from another read of the run.
        assert (await _get(c, w, f"runs/{run_id}", "mona"))["mayAnswer"] is True
        for who in ("boss", "mona"):
            await _park(app_session, w, run_id)
            offered = (await _get(c, w, f"runs/{run_id}", who))["mayAnswer"]
            assert offered is (who == "mona" or kind == "cron")
            r = await c.post(
                f"/api/v1/runs/{run_id}/answer", json={"answer": "a"}, headers=_as(w.tenant, who)
            )
            assert r.status_code == (200 if offered else 404), r.text
        async with app_session(w.tenant) as db:
            (await db.get_one(m.AgentRun, run_id)).state = "done"
        assert (await _get(c, w, f"runs/{run_id}", "mona"))["mayAnswer"] is False


async def test_a_run_says_through_which_door_its_reader_stops_it(
    app_session: AppSessionFactory, redis_url: str
) -> None:
    async with _http() as c:
        w = await _world(app_session, c)
        await _as_a_viewer(app_session, w)
        run_id = await _start(app_session, c, w, "mona", "chat")
        session = await _session_of(app_session, w, run_id)
        # A manager's emergency stop, of anybody's run.
        assert (await _get(c, w, f"runs/{run_id}", "boss"))["stopVia"] == "cancel"
        # Hers without `run:control`: the door of the run's own person.
        path = f"chat/sessions/{session}/runs/{run_id}"
        assert (await _get(c, w, path, "mona", "member"))["stopVia"] == "stop"
        headers = _as(w.tenant, "mona", "member")
        refused = await c.post(f"/api/v1/runs/{run_id}/cancel", headers=headers)
        assert refused.status_code == 403
        assert (await c.post(f"/api/v1/runs/{run_id}/stop", headers=headers)).status_code == 202
        async with app_session(w.tenant) as db:
            (await db.get_one(m.AgentRun, run_id)).state = "done"
        assert (await _get(c, w, f"runs/{run_id}", "boss"))["stopVia"] is None


async def test_both_run_routes_say_the_same(app_session: AppSessionFactory, redis_url: str) -> None:
    """They fill one cache entry in the app."""
    async with _http() as c:
        w = await _world(app_session, c)
        _own, theirs = await _colleagues_turn(app_session, c, w)
        run_id = await _start(app_session, c, w, "mona", "chat")
        for run, may in ((run_id, True), (theirs, False)):
            await _park(app_session, w, run)
            session = await _session_of(app_session, w, run)
            page = await _get(c, w, f"runs/{run}", "mona")
            chat = await _get(c, w, f"chat/sessions/{session}/runs/{run}", "mona")
            assert page["mayAnswer"] is chat["mayAnswer"] is may
            assert page["stopVia"] == chat["stopVia"] == "cancel"


# -- The question in the chat ----------------------------------------------------------


async def test_a_chat_says_whether_its_member_may_answer_the_question(
    app_session: AppSessionFactory, redis_url: str
) -> None:
    async with _http() as c:
        w = await _world(app_session, c)
        own, theirs = await _colleagues_turn(app_session, c, w)
        session = await _session_of(app_session, w, own)
        for run_id, may in ((theirs, False), (own, True)):
            question = await _park(app_session, w, run_id)
            pending = (await _get(c, w, f"chat/sessions/{session}", "mona"))["pendingQuestion"]
            assert pending["clarificationId"] == str(question)
            assert pending["mayAnswer"] is may
            assert pending["answeredInInbox"] is True
            r = await c.post(
                f"/api/v1/chat/sessions/{session}/questions/{question}/answer",
                json={"text": "all"},
                headers=_as(w.tenant, "mona"),
            )
            assert r.status_code == (200 if may else 404), r.text
            async with app_session(w.tenant) as db:
                (await db.get_one(m.AgentRun, run_id)).state = "done"


async def test_a_question_she_may_neither_see_nor_answer_keeps_its_words(
    app_session: AppSessionFactory, redis_url: str
) -> None:
    """Read for nobody's rights, in a turn somebody else wrote."""
    async with _http() as c:
        w = await _world(app_session, c)
        own, theirs = await _colleagues_turn(app_session, c, w)
        session = await _session_of(app_session, w, own)
        for run_id, hidden in ((theirs, True), (own, False)):
            await _park(app_session, w, run_id, [_PICK])
            async with app_session(w.tenant) as db:
                run = await db.get_one(m.AgentRun, run_id)
                read = {AREAS_KEY: [f"{uuid.uuid4()}:accounting"], UNASKED_KEY: True}
                run.context = {**run.context, **read}
            pending = (await _get(c, w, f"chat/sessions/{session}", "mona"))["pendingQuestion"]
            assert pending["runId"] == str(run_id)
            assert pending["contentHidden"] is hidden
            assert (pending["text"] == "", pending["questions"] == []) == (hidden, hidden)
            async with app_session(w.tenant) as db:
                (await db.get_one(m.AgentRun, run_id)).state = "done"


async def test_my_work_shows_a_viewer_the_questions_of_her_own_chat_only(
    app_session: AppSessionFactory, redis_url: str
) -> None:
    """Her seat answers nothing there; her chat lets her answer her own turn."""
    async with _http() as c:
        w = await _world(app_session, c)
        await _as_a_viewer(app_session, w)
        own, theirs = await _colleagues_turn(app_session, c, w)
        read = {AREAS_KEY: [f"{uuid.uuid4()}:accounting"], UNASKED_KEY: True}
        for run_id in (own, theirs):
            await _park(app_session, w, run_id, [_PICK])
            async with app_session(w.tenant) as db:
                run = await db.get_one(m.AgentRun, run_id)
                run.context = {**run.context, **read}
        rows = {r["runId"]: r for r in await _get(c, w, "clarifications", "mona", "member")}
        for run_id, hidden in ((own, False), (theirs, True)):
            row = rows[str(run_id)]
            assert row["contentHidden"] is hidden
            assert (row["question"], row["questions"] == []) == ("" if hidden else "Which?", hidden)


async def test_nobody_else_answers_what_a_private_agent_asks(
    app_session: AppSessionFactory, redis_url: str
) -> None:
    async with _http() as c:
        w = await _world(app_session, c)
        own = await _start(app_session, c, w, "mona", "chat")
        session = await _session_of(app_session, w, own)
        await _park(app_session, w, own)
        async with app_session(w.tenant) as db:
            # The organisation has one already.
            await db.execute(update(m.Agent).values(is_tenant_assistant=False))
            (await db.get_one(m.Agent, w.agent)).is_tenant_assistant = True
        pending = (await _get(c, w, f"chat/sessions/{session}", "mona"))["pendingQuestion"]
        assert pending["answeredInInbox"] is False


# -- Own words that end somebody's part (R61, R62) ----------------------------------------


async def _ends(c: AsyncClient, w: _World, run_id: uuid.UUID, who: str) -> bool:
    rows = await _get(c, w, "clarifications", who)
    (row,) = [r for r in rows if r["runId"] == str(run_id)]
    return bool(row["wordsEndAccount"])


@pytest.mark.parametrize("kind", _KINDS)
async def test_the_inbox_says_when_own_words_end_the_persons_part(
    app_session: AppSessionFactory, redis_url: str, kind: str
) -> None:
    async with _http() as c:
        w = await _world(app_session, c)
        run_id = await _start(app_session, c, w, "mona", kind)
        await _park(app_session, w, run_id)
        assert await _ends(c, w, run_id, "boss") is True
        assert await _ends(c, w, run_id, "mona") is False
        # Once they have, there is nothing left to end.
        async with app_session(w.tenant) as db:
            for row in (await db.execute(select(m.Clarification))).scalars():
                await db.delete(row)
        await _in_the_inbox(app_session, c, w, run_id, "boss", "plain")
        await _park(app_session, w, run_id)
        assert await _ends(c, w, run_id, "boss") is False


async def test_the_inbox_says_nothing_where_there_is_no_persons_part(
    app_session: AppSessionFactory, redis_url: str
) -> None:
    async with _http() as c:
        w = await _world(app_session, c)
        nobodys = await _insert(app_session, w, "cron", {"task": "t"})
        monas = await _schedule_of(app_session, w, "mona")
        _own, bosses = await _colleagues_turn(app_session, c, w)
        for run_id in (nobodys, monas, bosses):
            await _park(app_session, w, run_id)
        assert await _ends(c, w, nobodys, "boss") is False
        assert await _ends(c, w, monas, "boss") is True
        assert await _ends(c, w, bosses, "root") is False


async def _card(
    app_session: AppSessionFactory, w: _World, run_id: uuid.UUID, action_type: str
) -> uuid.UUID:
    async with app_session(w.tenant) as db:
        run = await db.get_one(m.AgentRun, run_id)
        if run.task_id is None:
            task = m.Task(tenant_id=w.tenant, department_id=w.department, title="t")
            db.add(task)
            await db.flush()
            run.task_id = task.id
        card = m.ApprovalRequest(
            tenant_id=w.tenant,
            agent_id=w.agent,
            department_id=w.department,
            task_id=run.task_id,
            action_type=action_type,
            title="?",
            status="pending",
            payload={"run_id": str(run_id), "tool": "x", "arguments": {}},
        )
        db.add(card)
        await db.flush()
        return card.id


@pytest.mark.parametrize("action_type", ["tool_send", "decision"])
async def test_a_card_says_when_a_comment_ends_the_persons_part(
    app_session: AppSessionFactory, redis_url: str, action_type: str
) -> None:
    async with _http() as c:
        w = await _world(app_session, c)
        monas = await _start(app_session, c, w, "mona", "hand")
        schedule = await _schedule_of(app_session, w, "mona")
        nobodys = await _insert(app_session, w, "cron", {"task": "t"})
        async with app_session(w.tenant) as db:
            mona = await _member(db, w.tenant, "mona")
            run = await db.get_one(m.AgentRun, monas)
            run.context = {**run.context, "on_behalf_of": str(mona.id)}
        cards = {
            str(await _card(app_session, w, run_id, action_type)): name
            for name, run_id in (("mona", monas), ("schedule", schedule), ("nobody", nobodys))
        }

        async def said(who: str) -> dict[str, str | None]:
            rows = await _get(c, w, "approvals", who)
            return {cards[r["id"]]: r["commentEndsAccount"] for r in rows if r["id"] in cards}

        assert await said("boss") == {"mona": "any", "schedule": "any", "nobody": None}
        assert await said("mona") == {"mona": None, "schedule": None, "nobody": None}


@pytest.mark.parametrize(
    ("kind", "creator", "terms", "ends"),
    [
        ("event", "mona", {}, False),
        ("webhook", "mona", {}, False),
        ("cron", None, {}, False),
        ("event", "mona", {"on_behalf": True}, False),
        ("event", "mona", {"agreed": True}, True),
        ("event", "mona", {"agreed": True, "on_behalf": True}, True),
        ("cron", "mona", {}, True),
        ("cron", "mona", {"elsewhere": True}, False),
        ("event", "mona", {"agreed": True, "elsewhere": True}, False),
        ("cron", "mona", {"stamped": False}, False),
        ("event", "mona", {"agreed": True, "stamped": False}, False),
    ],
    ids=[
        "event-not-agreed",
        "webhook-not-agreed",
        "schedule-without-owner",
        "flow-stage-not-agreed",
        "event-agreed",
        "flow-stage-agreed",
        "schedule",
        "delegated-to-another-agent",
        "event-agreed-another-agent",
        "schedule-without-a-fingerprint",
        "event-agreed-without-a-fingerprint",
    ],
)
async def test_own_words_end_only_an_account_the_trigger_lends_now(
    app_session: AppSessionFactory,
    redis_url: str,
    kind: str,
    creator: str | None,
    terms: dict[str, bool],
    ends: bool,
) -> None:
    """The question and both cards of one run say the same."""
    async with _http() as c:
        w = await _world(app_session, c)
        run_id = await _triggered(app_session, w, kind, creator, **terms)
        await _park(app_session, w, run_id)
        cards = {
            action: str(await _card(app_session, w, run_id, action))
            for action in ("tool_send", "decision")
        }
        rows = {r["id"]: r["commentEndsAccount"] for r in await _get(c, w, "approvals", "boss")}
        said = {action: rows[card] for action, card in cards.items()}
        assert (await _ends(c, w, run_id, "boss"), said) == (
            ends,
            dict.fromkeys(cards, "any" if ends else None),
        )


# -- Whose login a refusal asks for ---------------------------------------------------


async def test_only_the_person_who_asked_is_told_to_connect_their_login(
    app_session: AppSessionFactory, redis_url: str
) -> None:
    """The refusal names no person, and a colleague's login would change
    nothing: the run answers to whoever wrote the turn."""
    async with _http() as c:
        w = await _world(app_session, c)
        own, theirs = await _colleagues_turn(app_session, c, w)
        session = await _session_of(app_session, w, own)
        for run_id, yours in ((own, True), (theirs, False)):
            for state in ("running", "done"):
                async with app_session(w.tenant) as db:
                    run = await db.get_one(m.AgentRun, run_id)
                    run.state = state
                    run.context = {
                        **run.context,
                        "connection_required": {
                            "integration": "odoo",
                            "provider": None,
                            "label": "Odoo",
                            "reason": "own_login_needed",
                        },
                    }
                for path in (f"runs/{run_id}", f"chat/sessions/{session}/runs/{run_id}"):
                    read = await _get(c, w, path, "mona")
                    assert read["connectionRequired"]["reason"] == "own_login_needed"
                    assert read["loginIsYours"] is yours, (path, state)
        assert (await _get(c, w, f"runs/{own}", "boss"))["loginIsYours"] is False


async def test_a_refusal_without_a_login_to_connect_is_told_to_who_may_read_the_run(
    app_session: AppSessionFactory, redis_url: str
) -> None:
    async with _http() as c:
        w = await _world(app_session, c)
        own, theirs = await _colleagues_turn(app_session, c, w)
        session = await _session_of(app_session, w, own)
        paths = [
            (path, run_id)
            for run_id in (own, theirs)
            for path in (f"runs/{run_id}", f"chat/sessions/{session}/runs/{run_id}")
        ]
        for path, _run_id in paths:
            assert (await _get(c, w, path, "mona"))["accessRefused"] is False
        async with app_session(w.tenant) as db:
            for run_id in (own, theirs):
                run = await db.get_one(m.AgentRun, run_id)
                run.context = {**run.context, "access_refused": True}
        for path, run_id in paths:
            read = await _get(c, w, path, "mona")
            assert (read["accessRefused"], read["loginIsYours"]) == (True, run_id == own), path
        async with app_session(w.tenant) as db:
            run = await db.get_one(m.AgentRun, own)
            # Whoever reads somebody else's chat, or may not see the content.
            assert _redacted_run(run_to_dto(run)).access_refused is False
            assert run_to_dto(run, hidden=True).access_refused is False
