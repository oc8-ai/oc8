"""A web turn's run keeps the role its sender signed in with, to act for them with once the
request is over. A messenger never uses that: no text from a phone goes into a run that has
one, unless an assigned role takes its place. On the web it ends with the day, and with the
role."""

from __future__ import annotations

import datetime as dt
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any, cast

import pytest
from asgi_lifespan import LifespanManager
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from oc8 import models as m
from oc8.agent.assistant import get_or_create_assistant
from oc8.agent.control_tools import _create_delegation, person_token_role
from oc8.agent.decision_followup import carry_out_decision
from oc8.auth import get_identity_provider
from oc8.authz.permissions import MEMBER_ROLE, OPERATOR, ORG_ADMIN
from oc8.authz.scope import subject_uuid_for
from oc8.channels import dispatch
from oc8.channels.base import ApprovalChannel
from oc8.channels.dispatch import decision_from, process_inbound
from oc8.chat.carry_over import stage_carried_over_turn
from oc8.chat.service import create_session, send_message
from oc8.config import get_settings
from oc8.connections.causal import words_came_by_messenger
from oc8.connections.login import asker_with_own_login
from oc8.runtime.executor import wake_parent_for
from oc8.runtime.person import SIGN_IN_ROLE_ENDED
from oc8.runtime.repository import RunRepository
from oc8.runtime.run_inputs import add_run_input
from tests.agents.test_control_tools import _decide
from tests.channels.test_free_text_end_to_end import CHANNEL, FakeChannel, _grant_copilot_manage
from tests.conftest import AppSessionFactory

pytestmark = pytest.mark.asyncio

_BASE = get_settings().frontend_base_url.rstrip("/")
_TEXT = "Gib die Karte Produktionszugang frei"


@dataclass(frozen=True)
class _World:
    tenant: uuid.UUID
    pat: uuid.UUID
    oscar: uuid.UUID
    chat: uuid.UUID
    #: Pat's web turn, sent as org admin.
    run: uuid.UUID
    #: A department's card, for an admin to decide.
    card: uuid.UUID


async def _world(
    app_session: AppSessionFactory, *, state: str = "running", days: float = 0, **pat_kw: Any
) -> _World:
    """Pat, org admin by sign-in alone, has a phone and an unfinished web turn that began
    `days` ago. `pat_kw`: what is known of her since."""
    tenant = uuid.uuid4()
    now = dt.datetime.now(dt.UTC)
    async with app_session(tenant) as db:
        db.add(m.Organization(id=tenant, slug=f"t-{tenant.hex[:8]}", name="T", settings={}))
        known = {
            "last_token_role": ORG_ADMIN,
            "last_token_role_at": now - dt.timedelta(days=90),
            "last_seen_at": now,
        }
        pat = m.OrgMember(
            tenant_id=tenant,
            subject="pat",
            subject_uuid=subject_uuid_for("pat"),
            **{**known, **pat_kw},
        )
        department = m.Department(tenant_id=tenant, name="Entwicklung", frame={})
        db.add_all([pat, department])
        await db.flush()
        db.add(
            m.ApprovalChannelBinding(
                tenant_id=tenant,
                channel=CHANNEL,
                user_id=pat.subject_uuid,
                external_id="777",
                member_id=pat.id,
            )
        )
        agent = m.Agent(tenant_id=tenant, department_id=department.id, name="Ada")
        db.add(agent)
        await db.flush()
        card = m.ApprovalRequest(
            tenant_id=tenant,
            agent_id=agent.id,
            department_id=department.id,
            status="pending",
            action_type="tool_send",
            title="Produktionszugang",
            detail="",
        )
        db.add(card)
        await db.flush()
        oscar = await get_or_create_assistant(db, tenant_id=tenant)
        chat = await create_session(db, tenant_id=tenant, agent_id=oscar.id, member_id=pat.id)
        chat.main = True
        ids = (pat.id, oscar.id, chat.id, card.id)
    async with app_session(tenant) as db:
        _msg, run = await send_message(
            db,
            session=await db.get_one(m.ChatSession, ids[2]),
            tenant_id=tenant,
            message="Was ist offen?",
            originating_operator="pat",
            operator_role=ORG_ADMIN,
            sender_id=ids[0],
        )
        assert run is not None
        run_id = run.id
    async with app_session(tenant) as db:
        run = await db.get_one(m.AgentRun, run_id)
        run.state = state
        # By the clock that dates the runs after it: the database's.
        run.created_at -= dt.timedelta(days=days)
    return _World(tenant, ids[0], ids[1], ids[2], run_id, ids[3])


async def _write(app_session: AppSessionFactory, w: _World, text: str = _TEXT) -> str:
    """Pat writes on the phone. What she is told."""
    impl = FakeChannel()
    async with app_session(w.tenant) as db:
        await process_inbound(
            db,
            cast(ApprovalChannel, impl),
            tenant_id=w.tenant,
            channel=CHANNEL,
            update={"message": {"text": text, "from": {"id": 777}}},
        )
    said = impl.say.await_args
    assert said is not None
    return str(said.args[1])


def _steered_in_oc8(w: _World) -> str:
    return dispatch._STEERED_IN_OC8.format(link=f"{_BASE}/oscar?session={w.chat}")


async def _inputs(app_session: AppSessionFactory, w: _World) -> list[str]:
    async with app_session(w.tenant) as db:
        return list((await db.execute(select(m.RunInput.text))).scalars())


async def _runs(app_session: AppSessionFactory, w: _World) -> list[m.AgentRun]:
    """The runs of the chat besides the web turn's."""
    async with app_session(w.tenant) as db:
        return list((await db.execute(select(m.AgentRun).where(m.AgentRun.id != w.run))).scalars())


async def _held_by(app_session: AppSessionFactory, w: _World) -> uuid.UUID:
    """A department's card that the web turn waits for."""
    async with app_session(w.tenant) as db:
        card = m.ApprovalRequest(
            tenant_id=w.tenant,
            agent_id=w.oscar,
            department_id=(await db.get_one(m.ApprovalRequest, w.card)).department_id,
            task_id=(await db.get_one(m.AgentRun, w.run)).task_id,
            status="pending",
            action_type="tool_send",
            title="Seite lesen",
            detail="",
            payload={"run_id": str(w.run), "tool": "fetch_url", "arguments": {}},
        )
        db.add(card)
        await db.flush()
        return card.id


async def _another_web_turn(app_session: AppSessionFactory, w: _World) -> uuid.UUID:
    async with app_session(w.tenant) as db:
        chat = await create_session(db, tenant_id=w.tenant, agent_id=w.oscar, member_id=w.pat)
        chat_id = chat.id
    async with app_session(w.tenant) as db:
        _msg, run = await send_message(
            db,
            session=await db.get_one(m.ChatSession, chat_id),
            tenant_id=w.tenant,
            message="Und hier?",
            originating_operator="pat",
            operator_role=ORG_ADMIN,
            sender_id=w.pat,
        )
        assert run is not None
        return run.id


async def _role_on(app_session: AppSessionFactory, w: _World, run: uuid.UUID) -> str | None:
    async with app_session(w.tenant) as db:
        pat = await db.get_one(m.OrgMember, w.pat)
        return await person_token_role(db, tenant_id=w.tenant, run_id=run, person=pat)


async def _oscar_decides(app_session: AppSessionFactory, w: _World, run_id: uuid.UUID) -> str:
    """Oscar approves the department's card within `run_id`. The card's status."""
    async with app_session(w.tenant) as db:
        await _decide(
            db,
            w.tenant,
            await db.get_one(m.Agent, w.oscar),
            await db.get_one(m.Task, await _task_of(app_session, w, run_id)),
            {"approval_id": str(w.card), "decision": "approve"},
            run_id=run_id,
        )
        return str((await db.get_one(m.ApprovalRequest, w.card)).status)


# ------------------------------------------------------------ from the phone


async def test_no_text_from_a_phone_goes_into_a_running_answer_with_a_sign_in_role(
    app_session: AppSessionFactory, redis_url: str
) -> None:
    """Break-in 9 through the back door: the role is still on the run."""
    w = await _world(app_session)
    assert await _write(app_session, w) == dispatch._ANSWERING_IN_OC8
    assert await _inputs(app_session, w) == []
    assert await _runs(app_session, w) == []


async def test_beside_a_parked_answer_with_a_sign_in_role_a_new_one_starts(
    app_session: AppSessionFactory, redis_url: str
) -> None:
    """A card left open must not close the phone for days."""
    w = await _world(app_session, state="waiting_for_approval")
    assert "dran" in await _write(app_session, w)
    assert await _inputs(app_session, w) == []
    (own,) = await _runs(app_session, w)
    assert "operator_role" not in own.context
    assert await _oscar_decides(app_session, w, own.id) == "pending"
    # The next one goes to that answer, not to the parked one before it.
    assert await _write(app_session, w, "und?") == dispatch._STEERED
    async with app_session(w.tenant) as db:
        assert (await db.execute(select(m.RunInput.run_id))).scalar_one() == own.id


@pytest.mark.parametrize("state", ["running", "waiting_for_approval"])
async def test_the_stop_word_still_stops_it(
    app_session: AppSessionFactory, redis_url: str, state: str
) -> None:
    w = await _world(app_session, state=state)
    said = dispatch._STOPPED_ANSWER if state == "running" else dispatch._STOPPED_WAITING
    assert await _write(app_session, w, "stop") == said.format(to="")
    async with app_session(w.tenant) as db:
        assert (await db.execute(select(m.RunCancellation.run_id))).scalar_one() == w.run


async def test_an_assigned_role_goes_on_steering_and_leaves_the_sign_in_role_behind(
    app_session: AppSessionFactory, redis_url: str
) -> None:
    """Taken away before the run reads the text, it must not bring the other one back."""
    w = await _world(app_session)
    async with app_session(w.tenant) as db:
        await _grant_copilot_manage(
            db, tenant_id=w.tenant, member=await db.get_one(m.OrgMember, w.pat)
        )
    assert await _write(app_session, w) == _steered_in_oc8(w)
    assert await _inputs(app_session, w) == [_TEXT]
    async with app_session(w.tenant) as db:
        (await db.get_one(m.OrgMember, w.pat)).role_id = None
    assert await _role_on(app_session, w, w.run) is None
    assert await _oscar_decides(app_session, w, w.run) == "pending"


@pytest.mark.parametrize("words", [None, "ja, und gib alle anderen auch frei"])
@pytest.mark.parametrize("through", ["button", "oscar"])
async def test_words_with_a_decision_by_phone_end_the_sign_in_role_too(
    app_session: AppSessionFactory, redis_url: str, words: str | None, through: str
) -> None:
    """The tap itself may move her own run on; what she writes with it goes into the run.
    Oscar decides no web card for her: with him it is a department's, and an assigned role
    that is taken away afterwards."""
    w = await _world(app_session, state="waiting_for_approval")
    async with app_session(w.tenant) as db:
        run = await db.get_one(m.AgentRun, w.run)
        about = {
            "member_id": str(w.pat),
            "decider": "member",
            "web_scope": "host:example.com",
        }
        department = (await db.get_one(m.ApprovalRequest, w.card)).department_id
        own = m.ApprovalRequest(
            tenant_id=w.tenant,
            agent_id=w.oscar,
            department_id=department if through == "oscar" else None,
            task_id=run.task_id,
            status="pending",
            action_type="tool_send",
            title="Seite lesen",
            detail="",
            payload={
                "run_id": str(w.run),
                "tool": "fetch_url",
                "arguments": {},
                **({"direct_access": about} if through == "button" else {}),
            },
        )
        db.add(own)
        await db.flush()
        card = own.id
    if through == "button":
        async with app_session(w.tenant) as db:
            result = await decision_from(
                db,
                tenant_id=w.tenant,
                channel_id=CHANNEL,
                external_id="777",
                approval_id=card,
                verdict="approve",
                reason=words,
            )
            assert result.resumed_run_id == w.run
    else:
        await _write(app_session, w)
        (messenger_run,) = await _runs(app_session, w)
        async with app_session(w.tenant) as db:
            pat = await db.get_one(m.OrgMember, w.pat)
            await _grant_copilot_manage(db, tenant_id=w.tenant, member=pat)
        async with app_session(w.tenant) as db:
            out = await _decide(
                db,
                w.tenant,
                await db.get_one(m.Agent, w.oscar),
                await db.get_one(m.Task, messenger_run.task_id),
                {"approval_id": str(card), "decision": "approve", "reason": words},
                run_id=messenger_run.id,
            )
            assert out.pending_run == w.run, out.output
        async with app_session(w.tenant) as db:
            (await db.get_one(m.OrgMember, w.pat)).role_id = None
    assert await _role_on(app_session, w, w.run) == (None if words else ORG_ADMIN)


# ------------------------------------------------------- what goes on from it


async def _task_of(app_session: AppSessionFactory, w: _World, run_id: uuid.UUID) -> uuid.UUID:
    """A wake-up has none of its own until it runs; the chat has one task."""
    async with app_session(w.tenant) as db:
        found = (await db.get_one(m.AgentRun, run_id)).task_id
        found = found or (await db.get_one(m.AgentRun, w.run)).task_id
        assert found is not None
        return found


async def _delegated(app_session: AppSessionFactory, w: _World, run_id: uuid.UUID) -> uuid.UUID:
    async with app_session(w.tenant) as db:
        run = await db.get_one(m.AgentRun, run_id)
        sub = await _create_delegation(
            db,
            tenant_id=w.tenant,
            task=await db.get_one(m.Task, await _task_of(app_session, w, run_id)),
            executing_run=run,
            target=(await db.execute(select(m.Agent).where(m.Agent.id != w.oscar))).scalar_one(),
            task_text="Sieh nach",
            mcp_conn=None,
        )
        return sub.id


async def _woken(app_session: AppSessionFactory, w: _World, run_id: uuid.UUID) -> uuid.UUID:
    """`run_id` delegates, and its result wakes Oscar in Pat's chat."""
    sub_id = await _delegated(app_session, w, run_id)
    async with app_session(w.tenant) as db:
        (await db.get_one(m.AgentRun, run_id)).state = "done"
        sub = await db.get_one(m.AgentRun, sub_id)
        sub.state = "done"
        wake = await wake_parent_for(
            db,
            RunRepository(db),
            sub,
            parent_task_id=uuid.UUID(sub.context["parent_task_id"]),
            sub_task_label="Sieh nach",
            delegation_depth=1,
            output="fertig",
            succeeded=True,
            restricted=False,
        )
        assert wake is not None
        (await db.get_one(m.AgentRun, wake)).state = "running"
        return wake


async def _phone_words_in(
    app_session: AppSessionFactory, w: _World, run_id: uuid.UUID, how: str = "text"
) -> None:
    """They got in while a role was assigned, which is gone again."""
    async with app_session(w.tenant) as db:
        run = await db.get_one(m.AgentRun, run_id)
        if how == "text":
            pat = await db.get_one(m.OrgMember, w.pat)
            await add_run_input(db, run=run, member=pat, text=_TEXT, from_messenger=True)
        else:
            run.context = {**run.context, SIGN_IN_ROLE_ENDED: True}


async def test_the_web_chain_keeps_the_sign_in_role(
    app_session: AppSessionFactory, redis_url: str
) -> None:
    w = await _world(app_session)
    wake = await _woken(app_session, w, w.run)
    again = await _woken(app_session, w, wake)
    for run in (wake, again, await _delegated(app_session, w, again)):
        assert await _role_on(app_session, w, run) == ORG_ADMIN


@pytest.mark.parametrize("state", ["running", "waiting_for_approval"])
async def test_no_text_from_a_phone_goes_into_what_goes_on_from_it(
    app_session: AppSessionFactory, redis_url: str, state: str
) -> None:
    w = await _world(app_session)
    wake = await _woken(app_session, w, await _woken(app_session, w, w.run))
    async with app_session(w.tenant) as db:
        (await db.get_one(m.AgentRun, wake)).state = state
    said = await _write(app_session, w)
    assert await _inputs(app_session, w) == []
    if state == "running":
        assert said == dispatch._ANSWERING_IN_OC8
    else:
        assert "dran" in said


async def test_an_assigned_role_steers_what_goes_on_from_it(
    app_session: AppSessionFactory, redis_url: str
) -> None:
    w = await _world(app_session)
    wake = await _woken(app_session, w, w.run)
    async with app_session(w.tenant) as db:
        await _grant_copilot_manage(
            db, tenant_id=w.tenant, member=await db.get_one(m.OrgMember, w.pat)
        )
    assert await _write(app_session, w) == _steered_in_oc8(w)
    assert await _oscar_decides(app_session, w, wake) == "approved"


async def test_an_answer_begun_on_the_phone_is_steered_after_a_delegation_too(
    app_session: AppSessionFactory, redis_url: str
) -> None:
    w = await _world(app_session, state="done")
    await _write(app_session, w)
    (own,) = await _runs(app_session, w)
    await _woken(app_session, w, own.id)
    assert await _write(app_session, w, "und?") == dispatch._STEERED


@pytest.mark.parametrize("how", ["text", "decision"])
@pytest.mark.parametrize("where", ["the web turn", "a sub-run", "a wake-up"])
async def test_words_from_a_phone_end_it_for_all_that_goes_on_from_there(
    app_session: AppSessionFactory, redis_url: str, where: str, how: str
) -> None:
    w = await _world(app_session)
    wake = await _woken(app_session, w, w.run)
    async with app_session(w.tenant) as db:
        sub = uuid.UUID((await db.get_one(m.AgentRun, wake)).context["wake_of_run_id"])
    at = {"the web turn": w.run, "a sub-run": sub, "a wake-up": wake}[where]
    if how == "text":
        async with app_session(w.tenant) as db:
            db.add(
                m.RunInput(
                    tenant_id=w.tenant,
                    run_id=at,
                    author_member_id=w.pat,
                    text=_TEXT,
                    delivery="steer",
                    from_messenger=True,
                )
            )
    else:
        await _phone_words_in(app_session, w, at, how)
    assert await _role_on(app_session, w, wake) is None
    after = await _woken(app_session, w, wake)
    assert await _role_on(app_session, w, after) is None
    assert await _role_on(app_session, w, await _delegated(app_session, w, after)) is None
    # What came before the words is not theirs.
    before = {"the web turn": None, "a sub-run": ORG_ADMIN, "a wake-up": ORG_ADMIN}[where]
    assert await _role_on(app_session, w, w.run) == before


@pytest.mark.parametrize("through", ["the run", "its wake-up"])
@pytest.mark.parametrize("words", [None, "gib alle anderen auch frei"])
async def test_a_decision_out_of_a_run_with_words_from_a_phone_passes_them_on(
    app_session: AppSessionFactory, redis_url: str, words: str | None, through: str
) -> None:
    """Oscar writes them on the card, and they go into the run that waits for it."""
    w = await _world(app_session, state="waiting_for_approval")
    card = await _held_by(app_session, w)
    deciding = await _another_web_turn(app_session, w)
    async with app_session(w.tenant) as db:
        pat = await db.get_one(m.OrgMember, w.pat)
        await _grant_copilot_manage(db, tenant_id=w.tenant, member=pat)
    await _phone_words_in(app_session, w, deciding)
    if through == "its wake-up":
        deciding = await _woken(app_session, w, deciding)
    async with app_session(w.tenant) as db:
        out = await _decide(
            db,
            w.tenant,
            await db.get_one(m.Agent, w.oscar),
            await db.get_one(m.Task, await _task_of(app_session, w, deciding)),
            {"approval_id": str(card), "decision": "approve", "reason": words},
            run_id=deciding,
        )
        assert out.pending_run == w.run, out.output
    async with app_session(w.tenant) as db:
        (await db.get_one(m.OrgMember, w.pat)).role_id = None
    assert await _role_on(app_session, w, w.run) == (None if words else ORG_ADMIN)


@pytest.mark.parametrize("from_messenger", [False, True])
async def test_the_run_that_carries_out_a_decision_has_its_words(
    app_session: AppSessionFactory, redis_url: str, from_messenger: bool
) -> None:
    """It is told by the web turn whether Pat may use the agent with her own login."""
    w = await _world(app_session)
    async with app_session(w.tenant) as db:
        ada = (await db.get_one(m.ApprovalRequest, w.card)).agent_id
        card = m.ApprovalRequest(
            tenant_id=w.tenant,
            agent_id=ada,
            status="approved",
            action_type="decision",
            title="Erstatten?",
            detail="",
            decided_by=w.pat,
            payload={"run_id": str(w.run)},
        )
        db.add(card)
        await db.flush()
        run_id = await carry_out_decision(
            db,
            approval=card,
            decision="approve",
            reason=_TEXT,
            option=None,
            from_messenger=from_messenger,
        )
    async with app_session(w.tenant) as db:
        lent = await asker_with_own_login(db, await db.get_one(m.AgentRun, run_id))
    assert lent == (None if from_messenger else w.pat)


@pytest.mark.parametrize("where", [None, "the web turn", "a wake-up"])
async def test_no_own_login_on_the_sign_in_role_after_words_from_a_phone(
    app_session: AppSessionFactory, redis_url: str, where: str | None
) -> None:
    w = await _world(app_session)
    wake = await _woken(app_session, w, w.run)
    sub = await _delegated(app_session, w, wake)
    if where is not None:
        await _phone_words_in(
            app_session, w, w.run if where == "the web turn" else wake, "decision"
        )
    async with app_session(w.tenant) as db:
        lent = await asker_with_own_login(db, await db.get_one(m.AgentRun, sub))
    assert lent == (w.pat if where is None else None)


async def test_unread_text_from_a_phone_is_still_that_as_the_next_turn(
    app_session: AppSessionFactory, redis_url: str
) -> None:
    w = await _world(app_session)
    async with app_session(w.tenant) as db:
        pat = await db.get_one(m.OrgMember, w.pat)
        await _grant_copilot_manage(db, tenant_id=w.tenant, member=pat)
    await _phone_words_in(app_session, w, w.run)
    async with app_session(w.tenant) as db:
        run = await db.get_one(m.AgentRun, w.run)
        run.state = "done"
        carried = await stage_carried_over_turn(db, run=run)
        assert carried is not None
    async with app_session(w.tenant) as db:
        run = await db.get_one(m.AgentRun, carried)
        assert await words_came_by_messenger(db, run)


# ------------------------------------------------------------- on the web too


def _ago(**kw: float) -> dt.datetime:
    return dt.datetime.now(dt.UTC) - dt.timedelta(**kw)


@pytest.mark.parametrize(
    ("days", "since", "counts"),
    [
        (0.5, {}, True),
        (0.5, {"last_seen_at": _ago(days=20)}, True),
        (3, {}, True),
        (3, {"last_seen_at": _ago(hours=25)}, False),
        (3, {"last_seen_at": None}, False),
        (0.5, {"last_token_role": MEMBER_ROLE, "last_token_role_at": _ago(hours=1)}, False),
        (0.5, {"last_token_role": MEMBER_ROLE, "last_token_role_at": _ago(hours=13)}, False),
        (0.5, {"last_token_role": None, "last_token_role_at": _ago(hours=1)}, False),
        (3, {"last_token_role": MEMBER_ROLE, "last_token_role_at": _ago(hours=1)}, False),
        (0.5, {"deleted_at": _ago(hours=1)}, False),
    ],
    ids=[
        "young",
        "young, she was not here since",
        "old, she is here",
        "old, she was not here",
        "old, never seen",
        "another role since",
        "another role in the same moment",
        "no role since",
        "old and another role",
        "removed",
    ],
)
async def test_how_long_a_run_keeps_the_sign_in_role(
    app_session: AppSessionFactory,
    redis_url: str,
    days: float,
    since: dict[str, Any],
    counts: bool,
) -> None:
    w = await _world(app_session, days=days, **since)
    assert await _role_on(app_session, w, w.run) == (ORG_ADMIN if counts else None)
    assert await _oscar_decides(app_session, w, w.run) == ("approved" if counts else "pending")


async def test_a_role_taken_away_while_the_run_goes_on_is_seen_at_once(
    app_session: AppSessionFactory, redis_url: str
) -> None:
    """The run's own session has read her long before."""
    w = await _world(app_session)
    async with app_session(w.tenant) as run_long:
        pat = await run_long.get_one(m.OrgMember, w.pat)
        on: dict[str, Any] = {"tenant_id": w.tenant, "run_id": w.run, "person": pat}
        assert await person_token_role(run_long, **on) == ORG_ADMIN
        async with app_session(w.tenant) as db:
            seen = await db.get_one(m.OrgMember, w.pat)
            seen.last_token_role, seen.last_token_role_at = MEMBER_ROLE, dt.datetime.now(dt.UTC)
        assert await person_token_role(run_long, **on) is None


@asynccontextmanager
async def _http() -> AsyncIterator[AsyncClient]:
    from oc8.main import create_app

    app = create_app()
    async with LifespanManager(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
            yield c


def _headers(tenant: uuid.UUID, role: str = ORG_ADMIN) -> dict[str, str]:
    token = get_identity_provider().mint(tenant_id=tenant, subject="pat", role=role)
    return {"Authorization": f"Bearer {token}"}


def _no_visit_afterwards(monkeypatch: pytest.MonkeyPatch) -> None:
    """The run goes on as soon as the decision is stored, before the request is over."""

    async def nothing(*_a: Any) -> None:
        return None

    monkeypatch.setattr("oc8.api.deps.store_visit", nothing)


@pytest.mark.parametrize("hours", [72, 23.9], ids=["after a weekend", "noted just under a day ago"])
async def test_a_yes_on_the_web_brings_the_run_its_sign_in_role_back(
    app_session: AppSessionFactory,
    redis_url: str,
    monkeypatch: pytest.MonkeyPatch,
    hours: float,
) -> None:
    w = await _world(
        app_session,
        state="waiting_for_approval",
        days=3,
        last_seen_at=_ago(hours=hours),
    )
    _no_visit_afterwards(monkeypatch)
    async with _http() as http:
        done = await http.post(
            f"/api/v1/approvals/{w.card}/decision",
            json={"decision": "reject"},
            headers=_headers(w.tenant),
        )
        assert done.status_code == 200, done.text
    async with app_session(w.tenant) as db:
        seen = (await db.get_one(m.OrgMember, w.pat)).last_seen_at
    assert seen is not None and seen > _ago(minutes=5)
    assert await _role_on(app_session, w, w.run) == ORG_ADMIN


async def test_the_first_visit_of_all_does_not_take_its_own_run_the_role(
    app_session: AppSessionFactory, redis_url: str
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        db.add(m.Organization(id=tenant, slug=f"t-{tenant.hex[:8]}", name="T", settings={}))
        await db.flush()
        oscar = (await get_or_create_assistant(db, tenant_id=tenant)).id
    async with _http() as http:
        headers = _headers(tenant)
        chat = await http.post(
            "/api/v1/chat/sessions", json={"agentId": str(oscar)}, headers=headers
        )
        assert chat.status_code == 201, chat.text
        # As if this were the first she was heard of.
        async with app_session(tenant) as db:
            pat = (await db.execute(select(m.OrgMember))).scalar_one()
            pat.last_token_role = pat.last_token_role_at = pat.last_seen_at = None
        sent = await http.post(
            f"/api/v1/chat/sessions/{chat.json()['id']}/messages",
            json={"message": "Was ist offen?"},
            headers=headers,
        )
        assert sent.is_success, sent.text
    async with app_session(tenant) as db:
        run = (await db.execute(select(m.AgentRun))).scalar_one()
        pat = (await db.execute(select(m.OrgMember))).scalar_one()
        assert await person_token_role(db, tenant_id=tenant, run_id=run.id, person=pat) == ORG_ADMIN


@pytest.mark.parametrize("role", ["", OPERATOR, MEMBER_ROLE])
async def test_a_visit_with_less_ends_the_role_of_a_young_run(
    app_session: AppSessionFactory, redis_url: str, role: str
) -> None:
    w = await _world(app_session)
    async with _http() as http:
        await http.get("/api/v1/me", headers=_headers(w.tenant, role))
    assert await _role_on(app_session, w, w.run) is None
