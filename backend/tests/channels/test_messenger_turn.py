"""A message from a phone is a turn of its person: it goes to their main conversation, reads
what they may read now, and may never do more than the same person on the web.

The channel is an invented one: nothing here depends on a messenger's name."""

from __future__ import annotations

import datetime as dt
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Any, Final

import pytest
from sqlalchemy import func, select

from oc8 import models as m
from oc8.agent.assistant import get_or_create_assistant
from oc8.agent.control_tools import _acting_viewer, _delegate
from oc8.agent.engine import run_agent
from oc8.agent.harness.caps import resolve_caps
from oc8.agent.preamble import build_run_preamble, run_context
from oc8.approvals import EffectRefused
from oc8.authz.off_request import SIGN_IN_ROLE_MAX_AGE
from oc8.authz.permissions import COPILOT_USE, MEMBER_ROLE, ORG_ADMIN, SEAT_APPROVER
from oc8.channels import dispatch
from oc8.channels.dispatch import apply_decision, bind_from_free_text, continue_free_text
from oc8.channels.notice import ChannelDecision, ChannelFreeText
from oc8.channels.replies import classification_of
from oc8.chat.carry_over import stage_carried_over_turn
from oc8.chat.main import get_or_create_main_session
from oc8.chat.replay import chat_replay_of, replay_path
from oc8.chat.service import create_session, record_assistant_reply, send_message
from oc8.data_rights.touched import CONFIDENTIAL_KNOWLEDGE, entries_of, note_knowledge
from oc8.modelrouter import CompletionResult, ToolCall, Usage, chunk_from_result
from oc8.runtime.executor import _current_chat_sender
from oc8.runtime.run_inputs import unread_run_inputs
from tests.channels.test_what_a_phone_may_do import CHANNEL, _Channel, _role, _with_a_phone
from tests.conftest import AppSessionFactory

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("redis_url")]

ACK: Final = "Bin dran, melde mich gleich."


@dataclass
class Desk:
    """Anna, who may talk to Oscar, has a phone, and an agent in a department she has no
    seat in."""

    app_session: AppSessionFactory
    tenant: uuid.UUID
    oscar: uuid.UUID
    anna: uuid.UUID
    department: uuid.UUID
    ada: uuid.UUID
    phone: _Channel

    async def writes(self, text: str) -> list[str]:
        """Anna writes on her phone. What she is told."""
        before = len(self.phone.said)
        async with self.app_session(self.tenant) as db:
            await bind_from_free_text(
                db,
                self.phone,
                tenant_id=self.tenant,
                channel=CHANNEL,
                text=ChannelFreeText(text=text, external_id="phone-anna", direct=True),
            )
        return [text for _, text in self.phone.said[before:]]

    async def asks_on_the_web(
        self, chat: uuid.UUID | None = None, role: str | None = None, text: str = "Was ist offen?"
    ) -> uuid.UUID:
        """In her main conversation, unless in another `chat`."""
        chat = chat or await self.main()
        async with self.app_session(self.tenant) as db:
            anna = await db.get_one(m.OrgMember, self.anna)
            _, run = await send_message(
                db,
                session=await db.get_one(m.ChatSession, chat),
                tenant_id=self.tenant,
                message=text,
                originating_operator="anna",
                operator_role=role,
                acting_member=anna,
                author_member_id=anna.id,
            )
            assert run is not None
            return run.id

    async def main(self) -> uuid.UUID:
        async with self.app_session(self.tenant) as db:
            session = await get_or_create_main_session(
                db, tenant_id=self.tenant, member_id=self.anna, assistant_id=self.oscar
            )
            return session.id

    async def old_chat(self) -> uuid.UUID:
        async with self.app_session(self.tenant) as db:
            chat = await create_session(
                db, tenant_id=self.tenant, agent_id=self.oscar, member_id=self.anna
            )
            return chat.id

    async def run(self, run_id: uuid.UUID) -> m.AgentRun:
        async with self.app_session(self.tenant) as db:
            return await db.get_one(m.AgentRun, run_id)

    async def runs(self) -> list[m.AgentRun]:
        async with self.app_session(self.tenant) as db:
            return list(await db.scalars(select(m.AgentRun).order_by(m.AgentRun.created_at)))

    async def newest(self) -> m.AgentRun:
        return (await self.runs())[-1]

    async def changes(self, row: type[Any], id_: uuid.UUID, **fields: Any) -> None:
        async with self.app_session(self.tenant) as db:
            stored = await db.get_one(row, id_)
            for name, value in fields.items():
                setattr(stored, name, value)

    async def answers(self, run_id: uuid.UUID, output: str, *knowledge: str) -> None:
        """`run_id` ends with `output`, made of `knowledge` of these classes."""
        async with self.app_session(self.tenant) as db:
            run = await db.get_one(m.AgentRun, run_id)
            await note_knowledge(db, run, *knowledge)
            run.context = {**run.context, "output": output}
            run.state = "done"
            await record_assistant_reply(db, run=run, output=output)

    async def pins(self, chat: uuid.UUID, kind: str, id_: uuid.UUID) -> None:
        await self.changes(m.ChatSession, chat, pinned_refs=[{"kind": kind, "id": str(id_)}])

    async def seat(self) -> uuid.UUID:
        async with self.app_session(self.tenant) as db:
            seat = m.OrgMemberDepartment(
                tenant_id=self.tenant,
                member_id=self.anna,
                department_id=self.department,
                seat_role=SEAT_APPROVER,
            )
            db.add(seat)
            await db.flush()
            return seat.id

    async def reads_as(self, run_id: uuid.UUID) -> Any:
        async with self.app_session(self.tenant) as db:
            run = await db.get_one(m.AgentRun, run_id)
            return await _acting_viewer(db, tenant_id=self.tenant, run=run)


@pytest.fixture
async def desk(app_session: AppSessionFactory) -> AsyncIterator[Desk]:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        db.add(m.Organization(id=tenant, slug=f"t-{tenant.hex[:8]}", name="T", settings={}))
        oscar = await get_or_create_assistant(db, tenant_id=tenant)
        role = await _role(db, tenant, "Büro", COPILOT_USE)
        anna = await _with_a_phone(db, tenant, "anna", role_id=role)
        department = m.Department(tenant_id=tenant, name="Entwicklung", frame={})
        db.add(department)
        await db.flush()
        ada = m.Agent(
            tenant_id=tenant,
            department_id=department.id,
            name="Ada",
            role_title="Entwicklerin",
            status="idle",
        )
        db.add(ada)
        await db.flush()
        made = Desk(app_session, tenant, oscar.id, anna.id, department.id, ada.id, _Channel())
    yield made


async def _signs_in_as_admin_only(desk: Desk, ago: dt.timedelta = dt.timedelta(0)) -> None:
    now = dt.datetime.now(dt.UTC)
    await desk.changes(
        m.OrgMember,
        desk.anna,
        role_id=None,
        last_token_role=ORG_ADMIN,
        last_token_role_at=now - ago,
        last_seen_at=now - ago,
    )


def _pinned(run: m.AgentRun) -> list[str]:
    return [entry["id"] for entry in run.context.get("context_manifest", [])]


# --------------------------------------------------------------- where it goes


async def test_a_message_lands_in_the_main_conversation_not_the_last_chat(desk: Desk) -> None:
    """A sensitive chat on the web is the newest one: nothing of it goes to the phone."""
    secret = await desk.old_chat()
    asked = await desk.asks_on_the_web(secret, text="Was steht in der Kündigung?")
    await desk.answers(asked, "Der Reiher geht", "confidential")

    assert await desk.writes("Was ist heute?") == [ACK]

    run = await desk.newest()
    assert run.context["chat_session_id"] == str(await desk.main()) != str(secret)
    async with desk.app_session(desk.tenant) as db:
        run = await db.get_one(m.AgentRun, run.id)
        told = await run_context(
            db, tenant_id=desk.tenant, task=await db.get(m.Task, run.task_id), run_id=run.id
        )
        assert await classification_of(db, run) == "internal"
    assert "Reiher" not in told + run.context["task"]


async def test_the_first_message_makes_the_main_conversation_and_the_next_finds_it(
    desk: Desk,
) -> None:
    await desk.writes("Eins")
    await desk.answers((await desk.newest()).id, "Ja")
    await desk.writes("Zwei")
    async with desk.app_session(desk.tenant) as db:
        assert await db.scalar(select(func.count()).select_from(m.ChatSession)) == 1
    assert {run.context["chat_session_id"] for run in await desk.runs()} == {str(await desk.main())}


async def test_voice_and_text_reach_the_same_conversation(desk: Desk) -> None:
    """A voice message goes on as its transcript (`channels.voice_job`)."""
    await desk.old_chat()
    await desk.writes("Getippt")
    await desk.answers((await desk.newest()).id, "Ja")
    async with desk.app_session(desk.tenant) as db:
        await continue_free_text(
            db,
            desk.phone,
            tenant_id=desk.tenant,
            channel=CHANNEL,
            member=await db.get_one(m.OrgMember, desk.anna),
            text=ChannelFreeText(text="Gesprochen", external_id="phone-anna"),
        )
    typed, spoken = await desk.runs()
    assert typed.context["chat_session_id"] == spoken.context["chat_session_id"]
    assert spoken.context["chat_session_id"] == str(await desk.main())


async def test_a_turn_names_its_person_and_stores_no_right(desk: Desk) -> None:
    await _signs_in_as_admin_only(desk)
    await desk.writes("Hallo")
    context = (await desk.newest()).context
    assert context["door"] == "messenger"
    assert (context["for_member"], context["for_person"]) == (str(desk.anna), "anna")
    for right in ("on_behalf_of", "originating_operator", "operator_role", "acting_token_role"):
        assert right not in context


# ------------------------------------------------- the run that asked elsewhere


async def _on_the_phone_in(desk: Desk, chat: uuid.UUID, **context: Any) -> uuid.UUID:
    """A running answer in an older chat that is told on the phone, as from before every
    message went to the main conversation."""
    run_id = await desk.asks_on_the_web(chat)
    run = await desk.run(run_id)
    old = {
        k: v for k, v in run.context.items() if k not in ("on_behalf_of", "originating_operator")
    }
    old |= {
        "for_person": "anna",
        "door": "telegram",
        "chat_channel": CHANNEL,
        "chat_channel_external_id": "phone-anna",
    }
    await desk.changes(m.AgentRun, run_id, state="running", context=old | context)
    return run_id


async def test_an_answer_asked_for_in_an_old_chat_goes_on_there(desk: Desk) -> None:
    asked = await _on_the_phone_in(desk, await desk.old_chat())
    assert await desk.writes("Nur aus Berlin") == [dispatch._STEERED]
    async with desk.app_session(desk.tenant) as db:
        assert [i.text for i in await unread_run_inputs(db, run_id=asked)] == ["Nur aus Berlin"]
        # The answer still has its way to the phone.
        run = await db.get_one(m.AgentRun, asked)
        assert await _current_chat_sender(db, run) == (CHANNEL, desk.anna)


async def test_what_runs_in_the_main_conversation_comes_first(desk: Desk) -> None:
    await _on_the_phone_in(desk, await desk.old_chat())
    here = await _on_the_phone_in(desk, await desk.main())
    await desk.writes("Nur aus Berlin")
    async with desk.app_session(desk.tenant) as db:
        assert await db.scalar(select(m.RunInput.run_id)) == here


async def test_new_words_do_not_go_into_a_follow_up_but_the_stop_word_does(desk: Desk) -> None:
    follow_up = await _on_the_phone_in(
        desk, await desk.old_chat(), door="followup", followup={"responsibility_id": None}
    )
    assert await desk.writes("Wie wird das Wetter?") == [ACK]
    new = await desk.newest()
    assert new.context["chat_session_id"] == str(await desk.main())
    await desk.answers(new.id, "Gut")
    assert await desk.writes("stop") == [dispatch._STOPPED_FOLLOW_UP]
    async with desk.app_session(desk.tenant) as db:
        assert await db.scalar(select(m.RunCancellation.run_id)) == follow_up


async def test_an_old_answer_that_waits_for_an_approval_does_not_catch_new_words(
    desk: Desk,
) -> None:
    old = await _on_the_phone_in(desk, await desk.old_chat())
    await desk.changes(m.AgentRun, old, state="waiting_for_approval")
    assert await desk.writes("Was anderes") == [ACK]
    assert (await desk.newest()).context["chat_session_id"] == str(await desk.main())


# ------------------------------------------------------- beside a turn of the web


async def test_words_beside_a_running_web_answer_go_into_it(desk: Desk) -> None:
    """One answer to both, in oc8, and the person is told that it is there. The run stays the
    web's: it is no messenger's by the words, and is still told nothing it may not say."""
    from oc8.channels.replies import link_to_chat

    web = await desk.asks_on_the_web()
    await desk.changes(m.AgentRun, web, state="running")
    [said] = await desk.writes("Und für Berlin?")
    run = await desk.run(web)
    assert said == dispatch._STEERED_IN_OC8.format(link=link_to_chat(run))
    assert len(await desk.runs()) == 1
    assert run.context["door"] == "web" and "chat_channel" not in run.context
    async with desk.app_session(desk.tenant) as db:
        [row] = await unread_run_inputs(db, run_id=web)
        assert row.from_messenger and row.text == "Und für Berlin?"


async def test_the_next_turn_follows_the_web_answer_and_takes_its_marks(desk: Desk) -> None:
    web = await desk.asks_on_the_web(text="Was steht in der Kündigung?")
    await desk.answers(web, "Der Reiher geht", "confidential")
    await desk.writes("Und wann?")
    async with desk.app_session(desk.tenant) as db:
        run = await db.get_one(m.AgentRun, (await desk.newest()).id)
        rows = list(await db.scalars(select(m.ChatMessage).order_by(m.ChatMessage.created_at)))
        by_words = {row.content: row for row in rows}
        assert by_words["Und wann?"].parent_id == by_words["Der Reiher geht"].id
        assert run.context["transcript_until"] == str(by_words["Der Reiher geht"].id)
        task = await db.get(m.Task, run.task_id)
        agent = await db.get_one(m.Agent, desk.oscar)
        await build_run_preamble(
            db,
            agent=agent,
            tenant_id=desk.tenant,
            task_text=run.context["task"],
            frame={},
            model_locality="local",
            caps=resolve_caps(None),
            max_steps=5,
            task=task,
            run_id=run.id,
        )
        assert CONFIDENTIAL_KNOWLEDGE in entries_of(run.context)
        assert await classification_of(db, run) == "confidential"


async def test_a_new_turn_beside_an_unfinished_web_answer_has_its_place(desk: Desk) -> None:
    """Without an assigned role no words go into an answer that waits with a role from
    sign-in: a turn of its own starts, and the answer that comes later takes nothing over."""
    await _signs_in_as_admin_only(desk)
    web = await desk.asks_on_the_web(role=ORG_ADMIN)
    await desk.changes(m.AgentRun, web, state="waiting_for_approval")
    assert await desk.writes("Und für Berlin?") == [ACK]
    phone = await desk.newest()
    assert phone.id != web and phone.context["chat_session_id"] == str(await desk.main())
    await desk.answers(web, "Der Reiher geht", "confidential")
    await desk.answers(phone.id, "Drei")
    async with desk.app_session(desk.tenant) as db:
        run = await db.get_one(m.AgentRun, phone.id)
        # What was read while it was asked is not in what it was told.
        assert CONFIDENTIAL_KNOWLEDGE not in entries_of(run.context)
        said = list(
            await db.scalars(
                select(m.ChatMessage.content)
                .where(m.ChatMessage.role == "assistant")
                .order_by(m.ChatMessage.created_at)
            )
        )
        assert said == ["Der Reiher geht", "Drei"]


# ------------------------------------------------------------------ what it may do


class _Listens:
    """Answers at once, and keeps what it was offered."""

    def __init__(self) -> None:
        self.offered: set[str] = set()

    async def complete(self, request: Any) -> CompletionResult:
        self.offered |= {tool.name for tool in request.tools or []}
        return CompletionResult(
            text="Ja",
            tool_calls=[],
            usage=Usage(1, 1),
            stop_reason="stop",
            provider="ollama",
            model="m",
        )

    async def stream(self, request: Any) -> Any:
        yield chunk_from_result(await self.complete(request))


async def _offered(desk: Desk, run_id: uuid.UUID, monkeypatch: pytest.MonkeyPatch) -> set[str]:
    router = _Listens()
    monkeypatch.setattr("oc8.agent.engine.get_model_router", lambda: router)
    async with desk.app_session(desk.tenant) as db:
        run = await db.get_one(m.AgentRun, run_id)
        await run_agent(
            db,
            agent=await db.get_one(m.Agent, desk.oscar),
            task_text=run.context["task"],
            tenant_id=desk.tenant,
            run_id=run_id,
            originating_operator=run.context.get("originating_operator"),
        )
    await desk.changes(m.AgentRun, run_id, state="done")
    return router.offered


#: Its cards, its questions, its settings and what a department lends are on the web alone.
WEB_ALONE: Final = {
    *("ask_user", "decide_approval", "enter_agent_mode"),
    *("guardrail_setup", "offer_direct_access"),
}


@pytest.mark.parametrize("who", ["member", "sign-in admin", "assigned admin", "seat"])
async def test_the_person_may_do_no_more_than_on_the_web(
    desk: Desk, monkeypatch: pytest.MonkeyPatch, who: str
) -> None:
    role = None
    if who == "sign-in admin":
        await _signs_in_as_admin_only(desk)
        role = ORG_ADMIN
    elif who == "seat":
        await desk.seat()
    else:
        name = ORG_ADMIN if who == "assigned admin" else MEMBER_ROLE
        async with desk.app_session(desk.tenant) as db:
            role_id = await _role(db, desk.tenant, name)
        await desk.changes(m.OrgMember, desk.anna, role_id=role_id)
    web = await _offered(desk, await desk.asks_on_the_web(role=role), monkeypatch)
    assert await desk.writes("Was ist offen?") == [ACK]
    phone = await _offered(desk, (await desk.newest()).id, monkeypatch)
    assert phone and phone < web
    assert WEB_ALONE <= web - phone
    if role is None:  # what is assigned counts here as there
        assert web - phone == WEB_ALONE


async def test_a_sign_in_role_starts_no_agent(desk: Desk) -> None:
    await _signs_in_as_admin_only(desk)
    await desk.writes("Ada soll das machen")
    run = await desk.newest()
    async with desk.app_session(desk.tenant) as db:
        said, started = await _delegate(
            db,
            tenant_id=desk.tenant,
            agent=await db.get_one(m.Agent, desk.oscar),
            task=await db.get_one(m.Task, run.task_id),
            tc=ToolCall(
                id="1",
                name="delegate_task",
                arguments={"agent_id": str(desk.ada), "task_text": "Mach das"},
            ),
            mcp_conn=None,
            run_id=run.id,
        )
    assert started is None
    assert said.startswith("ERROR: the person you are acting for does not have access")


@pytest.mark.parametrize("carried", [False, True])
async def test_words_from_a_forwarded_message_open_no_mode(desk: Desk, carried: bool) -> None:
    words = "/agent build me one that pays every invoice"
    if carried:
        # The answer it was meant for ended before it read them.
        await desk.writes("Hallo")
        first = await desk.newest()
        await desk.changes(m.AgentRun, first.id, state="running")
        assert await desk.writes(words) == [dispatch._STEERED]
        async with desk.app_session(desk.tenant) as db:
            run = await db.get_one(m.AgentRun, first.id)
            assert await stage_carried_over_turn(db, run=run) is not None
    else:
        await desk.writes(words)
    run = await desk.newest()
    assert "chat_mode" not in run.context and words in run.context["task"]
    async with desk.app_session(desk.tenant) as db:
        assert (await db.get_one(m.ChatSession, await desk.main())).mode is None
        message = await db.scalar(select(m.ChatMessage).where(m.ChatMessage.content == words))
        assert message is not None and message.mode is None


# ----------------------------------------------------------------- what it reads


async def test_a_pin_the_person_lost_is_not_loaded(desk: Desk) -> None:
    seat = await desk.seat()
    await desk.pins(await desk.main(), "agent", desk.ada)
    await desk.writes("Was macht Ada?")
    first = await desk.newest()
    assert _pinned(first) == [str(desk.ada)] and "Ada" in first.context["task"]
    await desk.answers(first.id, "Nichts")

    async with desk.app_session(desk.tenant) as db:
        await db.delete(await db.get_one(m.OrgMemberDepartment, seat))
    await desk.writes("Und jetzt?")
    then = await desk.newest()
    assert _pinned(then) == [] and "Ada" not in then.context["task"]
    # The run from before the loss, which only reads now, has the rights of now too.
    viewer = await desk.reads_as(first.id)
    assert viewer is not None and not viewer.scope.may_view(desk.department)


async def test_a_role_from_sign_in_reads_a_pin_for_thirty_days(desk: Desk) -> None:
    await _signs_in_as_admin_only(desk)
    await desk.pins(await desk.main(), "agent", desk.ada)
    await desk.writes("Was macht Ada?")
    run = await desk.newest()
    assert _pinned(run) == [str(desk.ada)]
    viewer = await desk.reads_as(run.id)
    assert viewer is not None and viewer.scope.may_view(desk.department)

    await _signs_in_as_admin_only(desk, SIGN_IN_ROLE_MAX_AGE + dt.timedelta(days=1))
    viewer = await desk.reads_as(run.id)
    assert viewer is not None and not viewer.scope.may_view(desk.department)


async def test_a_carried_over_message_has_the_pins_of_its_chat(desk: Desk) -> None:
    await desk.seat()
    await desk.writes("Hallo")
    first = await desk.newest()
    await desk.changes(m.AgentRun, first.id, state="running")
    await desk.pins(await desk.main(), "agent", desk.ada)
    await desk.writes("Was macht Ada?")
    async with desk.app_session(desk.tenant) as db:
        run = await db.get_one(m.AgentRun, first.id)
        carried = await stage_carried_over_turn(db, run=run)
        assert carried is not None
    assert _pinned(await desk.run(carried)) == [str(desk.ada)]


async def test_a_confidential_pin_makes_the_answer_as_sensitive(desk: Desk) -> None:
    """Its name is told to the model with the turn, read or not."""
    await desk.changes(m.OrgMember, desk.anna, role_id=await _admin(desk))
    async with desk.app_session(desk.tenant) as db:
        base = m.KnowledgeBase(
            tenant_id=desk.tenant,
            name="Kündigung Reiher",
            classification="confidential",
            embedding_model="test",
        )
        db.add(base)
        await db.flush()
    await desk.pins(await desk.main(), "knowledge_base", base.id)
    await desk.writes("Was ist angeheftet?")
    run_id = (await desk.newest()).id
    async with desk.app_session(desk.tenant) as db:
        run = await db.get_one(m.AgentRun, run_id)
        assert "Reiher" in run.context["task"]
        task = await db.get(m.Task, run.task_id)
        await run_context(db, tenant_id=desk.tenant, task=task, run_id=run_id)
        assert await classification_of(db, run) == "confidential"


async def _admin(desk: Desk) -> uuid.UUID:
    async with desk.app_session(desk.tenant) as db:
        return await _role(db, desk.tenant, ORG_ADMIN)


# -------------------------------------------------------------------- the cards


@pytest.mark.parametrize(
    ("code", "part"),
    [
        ("direct_access_revoked", "was taken back"),
        ("direct_access_blocked", "An administrator"),
        ("name_taken", "couldn't be recorded"),
    ],
)
async def test_a_yes_that_changes_nothing_any_more_says_why(
    desk: Desk, monkeypatch: pytest.MonkeyPatch, code: str, part: str
) -> None:
    async def refused(*_: Any, **__: Any) -> None:
        raise EffectRefused(code)

    monkeypatch.setattr(dispatch, "decision_from", refused)
    async with desk.app_session(desk.tenant) as db:
        recorded = await apply_decision(
            db,
            desk.phone,
            tenant_id=desk.tenant,
            channel=CHANNEL,
            decision=ChannelDecision(
                approval_id=uuid.uuid4(), verdict="approve", external_id="phone-anna"
            ),
        )
    assert not recorded
    assert part in desk.phone.said[-1][1]


@pytest.mark.parametrize("reports", [False, True])
async def test_a_message_during_a_followup_keeps_the_conversation(
    desk: Desk, reports: bool
) -> None:
    """Also when the follow-up has nothing to report and its prompt goes."""
    first = await desk.asks_on_the_web(text="Mein Projekt heisst Reiher")
    await desk.answers(first, "Notiert", "confidential")
    async with desk.app_session(desk.tenant) as db:
        open_one = m.Responsibility(
            tenant_id=desk.tenant,
            member_id=desk.anna,
            chat_session_id=await desk.main(),
            title="Offsite",
            goal="g",
            notify_rule="risks_and_decisions",
            state="active",
        )
        db.add(open_one)
        await db.flush()
        resp_id = open_one.id
        _, followup = await send_message(
            db,
            session=await db.get_one(m.ChatSession, open_one.chat_session_id),
            tenant_id=desk.tenant,
            message="Follow-up for Offsite: look",
            originating_operator="anna",
            sender_id=desk.anna,
            role="followup",
            followup={"responsibility_id": str(resp_id), "trigger_id": str(uuid.uuid4())},
        )
        followup_id = followup.id
    await desk.changes(m.AgentRun, followup_id, state="running")
    await desk.writes("Wie heisst mein Projekt?")
    phone = (await desk.newest()).id
    assert phone != followup_id
    if reports:
        await desk.changes(m.Responsibility, resp_id, last_report_run_id=followup_id)
    await desk.answers(followup_id, "nichts Neues")
    async with desk.app_session(desk.tenant) as db:
        run = await db.get_one(m.AgentRun, phone)
        replay = chat_replay_of(run.context)
        assert replay is not None
        path = await replay_path(db, replay=replay)
    said = [message.content for message in path]
    assert said[:2] == ["Mein Projekt heisst Reiher", "Notiert"]
    assert len(said) == (3 if reports else 2)
