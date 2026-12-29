"""Push for a new approval and for a new question: configurable, and only to
the people who may act on it.

Driven through the funnels (`raise_approval`, `request_clarification`) and the
real `deliver`, with only the transport (`push._send_one`) and the realtime bus
faked, so the recipients asserted here are the ones a subscribed device would
have been sent to.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Iterator
from typing import Any

import pytest
from sqlalchemy import func, select

from oc8 import models as m
from oc8.approvals.service import publish_created, raise_approval
from oc8.authz.permissions import SEAT_APPROVER, SEAT_VIEWER
from oc8.authz.scope import subject_uuid_for
from oc8.data_rights.touched import AREAS_KEY, UNASKED_KEY
from oc8.notifications import delivery, push, service
from oc8.runtime.clarification import request_clarification
from oc8.runtime.states import RunState
from tests.conftest import AppSessionFactory
from tests.factories import with_person_id

pytestmark = pytest.mark.asyncio


@pytest.fixture(autouse=True)
def _vapid(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    from oc8.config import get_settings

    monkeypatch.setenv("OC8_VAPID_PUBLIC_KEY", "pub")
    monkeypatch.setenv("OC8_VAPID_PRIVATE_KEY", "priv")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


class _Bus:
    """Records nothing: realtime is not what these tests are about."""

    async def publish_member_event(self, *args: Any, **kwargs: Any) -> None:
        return None

    async def publish_event(self, *args: Any, **kwargs: Any) -> None:
        return None


@pytest.fixture
def pushes(monkeypatch: pytest.MonkeyPatch) -> list[tuple[uuid.UUID, dict[str, Any]]]:
    """Every push the transport was asked to send: (member, payload)."""
    sent: list[tuple[uuid.UUID, dict[str, Any]]] = []

    async def _send_one(sub: m.PushSubscription, payload: dict[str, Any]) -> None:
        sent.append((sub.member_id, payload))

    async def _no_channels(db: Any, *, tenant_id: uuid.UUID) -> dict[str, Any]:
        return {}

    monkeypatch.setattr(push, "_send_one", _send_one)
    monkeypatch.setattr(delivery, "get_event_bus", lambda: _Bus())
    monkeypatch.setattr("oc8.channels.registry.channels_for_tenant", _no_channels)
    # Approvals are also announced on messengers and to the realtime socket:
    # not what is under test.
    monkeypatch.setattr("oc8.approvals.service._announce", _noop)
    monkeypatch.setattr("oc8.realtime.bus.get_event_bus", lambda: _Bus())
    return sent


async def _noop(*args: Any, **kwargs: Any) -> None:
    return None


async def _drain() -> None:
    while service._background_tasks:
        await asyncio.gather(*list(service._background_tasks), return_exceptions=True)


class _World:
    tenant: uuid.UUID
    agent: m.Agent
    #: Approver in the agent's department.
    approver: uuid.UUID
    #: A viewer seat in the same department: sees, may not decide.
    viewer: uuid.UUID
    #: An approver in ANOTHER department.
    outsider: uuid.UUID
    #: Decides everywhere (`all_departments`).
    boss: uuid.UUID
    #: No seat anywhere.
    seatless: uuid.UUID


async def _member(
    db: Any,
    tenant: uuid.UUID,
    *,
    seat_in: uuid.UUID | None = None,
    seat_role: str = SEAT_APPROVER,
    all_departments: bool = False,
) -> uuid.UUID:
    subject = f"u-{uuid.uuid4().hex}"
    member = m.OrgMember(
        tenant_id=tenant,
        subject=subject,
        subject_uuid=subject_uuid_for(subject),
        display_name="x",
        all_departments=all_departments,
    )
    db.add(member)
    await db.flush()
    if seat_in is not None:
        db.add(
            m.OrgMemberDepartment(
                tenant_id=tenant,
                member_id=member.id,
                department_id=seat_in,
                seat_role=seat_role,
                agent_manage=False,
            )
        )
    # Each one has a device, so a push to anybody shows up.
    db.add(
        m.PushSubscription(
            tenant_id=tenant,
            member_id=member.id,
            endpoint=f"https://push.example.com/v1/{uuid.uuid4().hex}",
            p256dh="p",
            auth="a",
        )
    )
    await db.flush()
    return member.id


async def _world(app_session: AppSessionFactory) -> _World:
    w = _World()
    w.tenant = uuid.uuid4()
    async with app_session(w.tenant) as db:
        sales = m.Department(tenant_id=w.tenant, name="Vertrieb")
        other = m.Department(tenant_id=w.tenant, name="Technik")
        db.add_all([sales, other])
        await db.flush()
        w.agent = m.Agent(
            tenant_id=w.tenant,
            department_id=sales.id,
            name="Nora",
            status="idle",
            definition={},
            presentation={},
        )
        db.add(w.agent)
        await db.flush()
        w.approver = await _member(db, w.tenant, seat_in=sales.id)
        w.viewer = await _member(db, w.tenant, seat_in=sales.id, seat_role=SEAT_VIEWER)
        w.outsider = await _member(db, w.tenant, seat_in=other.id)
        w.boss = await _member(db, w.tenant, all_departments=True)
        w.seatless = await _member(db, w.tenant)
    return w


async def _raise(
    app_session: AppSessionFactory, w: _World, *, department: Any = ..., also_publish: bool = False
) -> uuid.UUID:
    async with app_session(w.tenant) as db:
        kwargs: dict[str, Any] = {}
        if department is not ...:
            kwargs["department_id"] = department
        approval = await raise_approval(
            db,
            tenant_id=w.tenant,
            agent_id=w.agent.id,
            action_type="tool_send",
            title="Angebot senden",
            detail="Betrag über 3000 EUR",
            **kwargs,
        )
        if also_publish:
            # The tenant-wide realtime announcement, as the engine sends it.
            await publish_created(db, approval)
        approval_id = approval.id
    await _drain()
    return approval_id


async def _rows(app_session: AppSessionFactory, w: _World, kind: str) -> list[m.MemberNotification]:
    async with app_session(w.tenant) as db:
        return list(
            (
                await db.execute(
                    select(m.MemberNotification).where(m.MemberNotification.kind == kind)
                )
            ).scalars()
        )


async def test_a_new_approval_is_pushed_only_to_the_members_who_may_decide_it(
    app_session: AppSessionFactory, pushes: list[Any]
) -> None:
    w = await _world(app_session)
    approval_id = await _raise(app_session, w)
    assert sorted(mid for mid, _ in pushes) == sorted([w.approver, w.boss])
    # The link opens that approval.
    assert {p["url"] for _, p in pushes} == {f"/approvals?approval={approval_id}"}
    rows = await _rows(app_session, w, "approval.created")
    assert sorted(r.member_id for r in rows) == sorted([w.approver, w.boss])
    assert {r.subject_id for r in rows} == {approval_id}


async def test_a_card_without_a_department_goes_to_those_who_decide_everywhere_only(
    app_session: AppSessionFactory, pushes: list[Any]
) -> None:
    """The formerly tenant-wide case: the budget incident has no department."""
    w = await _world(app_session)
    await _raise(app_session, w, department=None)
    assert [mid for mid, _ in pushes] == [w.boss]


async def test_the_push_follows_the_members_setting(
    app_session: AppSessionFactory, pushes: list[Any]
) -> None:
    w = await _world(app_session)
    async with app_session(w.tenant) as db:
        db.add(
            m.MemberNotificationSetting(
                tenant_id=w.tenant,
                member_id=w.approver,
                kind="approval.created",
                push_enabled=False,
            )
        )
        # An opt-out of another kind changes nothing for the boss.
        db.add(
            m.MemberNotificationSetting(
                tenant_id=w.tenant, member_id=w.boss, kind="run.failed", push_enabled=False
            )
        )
    await _raise(app_session, w)
    assert [mid for mid, _ in pushes] == [w.boss]
    # The bell row is still written for the one who turned push off.
    rows = await _rows(app_session, w, "approval.created")
    assert w.approver in {r.member_id for r in rows}


async def test_an_approval_never_produces_two_pushes(
    app_session: AppSessionFactory, pushes: list[Any]
) -> None:
    w = await _world(app_session)
    await _raise(app_session, w, also_publish=True)
    members = [mid for mid, _ in pushes]
    assert sorted(members) == sorted([w.approver, w.boss])
    assert len(members) == len(set(members))


async def test_the_push_text_follows_the_classification(
    app_session: AppSessionFactory, pushes: list[Any]
) -> None:
    w = await _world(app_session)
    async with app_session(w.tenant) as db:
        await raise_approval(
            db,
            tenant_id=w.tenant,
            agent_id=w.agent.id,
            action_type="tool_send",
            title="Gehalt von Max erhöhen",
            detail="auf 9000 EUR",
            payload={"classification": "restricted"},
        )
    await _drain()
    assert pushes
    for _, payload in pushes:
        assert payload["title"] == "Neue Freigabe angefordert"
        assert payload["body"] == ""
        assert "Max" not in str(payload)


async def _park(
    app_session: AppSessionFactory,
    w: _World,
    context: dict[str, Any],
    *,
    source: str = "manual",
) -> uuid.UUID:
    async with app_session(w.tenant) as db:
        run = m.AgentRun(
            tenant_id=w.tenant,
            agent_id=w.agent.id,
            state=RunState.RUNNING.value,
            context=await with_person_id(db, w.tenant, context),
            source=source,
        )
        db.add(run)
        await db.flush()
        clar = await request_clarification(db, run=run, question="Welche Preisliste?")
        clar_id = clar.id
    await _drain()
    return clar_id


async def test_a_question_goes_to_the_person_it_is_addressed_to_with_a_link_that_opens_it(
    app_session: AppSessionFactory, pushes: list[Any]
) -> None:
    w = await _world(app_session)
    async with app_session(w.tenant) as db:
        subject = (await db.get(m.OrgMember, w.approver)).subject  # type: ignore[union-attr]
    clar_id = await _park(app_session, w, {"originating_operator": subject})
    assert [mid for mid, _ in pushes] == [w.approver]
    assert pushes[0][1]["url"] == f"/approvals?question={clar_id}"
    # Questions can quote anything the agent read: push carries neutral words.
    assert pushes[0][1]["title"] == "Neue Rückfrage an dich"
    assert pushes[0][1]["body"] == ""
    rows = await _rows(app_session, w, "clarification.created")
    assert [(r.member_id, r.subject_id) for r in rows] == [(w.approver, clar_id)]


@pytest.mark.parametrize("restricted", [False, True])
async def test_a_question_over_restricted_material_is_never_quoted_on_a_messenger(
    app_session: AppSessionFactory,
    pushes: list[Any],
    monkeypatch: pytest.MonkeyPatch,
    restricted: bool,
) -> None:
    w = await _world(app_session)
    said: list[str] = []

    class _Cleared(_Messenger):
        def capabilities(self) -> Any:
            from oc8.channels.notice import ChannelCapabilities

            return ChannelCapabilities(max_classification="restricted")

        async def say(self, external_id: str, text: str) -> None:
            said.append(text)

    async def _channels(db: Any, *, tenant_id: uuid.UUID) -> dict[str, Any]:
        return {"telegram": _Cleared()}

    monkeypatch.setattr("oc8.channels.registry.channels_for_tenant", _channels)
    async with app_session(w.tenant) as db:
        subject = (await db.get(m.OrgMember, w.approver)).subject  # type: ignore[union-attr]
        db.add(
            m.ApprovalChannelBinding(
                tenant_id=w.tenant,
                channel="telegram",
                user_id=uuid.uuid4(),
                member_id=w.approver,
                external_id="ext-approver",
            )
        )
    context: dict[str, Any] = {"originating_operator": subject}
    if restricted:
        context["contains_restricted"] = True
    await _park(app_session, w, context)
    [text] = said
    assert ("Preisliste" in text) is not restricted


async def test_a_question_addressed_to_someone_who_may_not_answer_falls_back_to_who_may(
    app_session: AppSessionFactory, pushes: list[Any]
) -> None:
    w = await _world(app_session)
    for who in (w.viewer, w.outsider, w.seatless):
        pushes.clear()
        async with app_session(w.tenant) as db:
            subject = (await db.get(m.OrgMember, who)).subject  # type: ignore[union-attr]
        await _park(app_session, w, {"originating_operator": subject})
        # Never to the one who may not answer; never undelivered.
        assert sorted(mid for mid, _ in pushes) == sorted([w.approver, w.boss])


async def test_a_question_with_no_person_goes_to_those_who_may_answer_it(
    app_session: AppSessionFactory, pushes: list[Any]
) -> None:
    w = await _world(app_session)
    await _park(app_session, w, {})
    assert sorted(mid for mid, _ in pushes) == sorted([w.approver, w.boss])


async def _chat_of(app_session: AppSessionFactory, w: _World, member: uuid.UUID) -> uuid.UUID:
    async with app_session(w.tenant) as db:
        session = m.ChatSession(tenant_id=w.tenant, agent_id=w.agent.id, member_id=member)
        db.add(session)
        await db.flush()
        return session.id


async def test_a_question_asked_in_a_chat_goes_to_that_chats_member_alone_and_links_to_it(
    app_session: AppSessionFactory, pushes: list[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    told: list[Any] = []

    async def _messenger(*args: Any, **kwargs: Any) -> None:
        told.append(kwargs.get("member_ids"))

    monkeypatch.setattr(delivery, "_send_messenger", _messenger)
    w = await _world(app_session)
    async with app_session(w.tenant) as db:
        subject = (await db.get(m.OrgMember, w.seatless)).subject  # type: ignore[union-attr]
    session_id = await _chat_of(app_session, w, w.seatless)
    clar_id = await _park(
        app_session,
        w,
        {"chat_session_id": str(session_id), "originating_operator": subject},
        source="chat",
    )
    # The asker, with no seat to decide anything, is told -- and only them:
    # their chat's question never reaches the department's approvers or admins.
    assert [mid for mid, _ in pushes] == [w.seatless]
    assert pushes[0][1]["url"] == f"/oscar?session={session_id}"
    rows = await _rows(app_session, w, "clarification.created")
    assert [(r.member_id, r.subject_id, r.link) for r in rows] == [
        (w.seatless, clar_id, f"/oscar?session={session_id}")
    ]
    # The chat's own door carries the question; no generic messenger line.
    assert told == []


@pytest.mark.parametrize(
    ("writer", "read", "hidden"),
    [("boss", True, True), ("boss", False, False), ("seatless", True, False)],
    ids=["a-colleagues-turn", "nothing-read", "her-own-turn"],
)
async def test_a_chats_member_is_told_of_a_question_without_what_she_may_not_see(
    app_session: AppSessionFactory,
    pushes: list[Any],
    writer: str,
    read: bool,
    hidden: bool,
) -> None:
    """R58, R94: a colleague's turn asks in her chat. She is told that it asks,
    and may neither answer it nor see what it read."""
    w = await _world(app_session)
    session_id = await _chat_of(app_session, w, w.seatless)
    context: dict[str, Any] = {
        "chat_session_id": str(session_id),
        "for_member": str(getattr(w, writer)),
    }
    if read:
        context |= {AREAS_KEY: [f"{uuid.uuid4()}:accounting"], UNASKED_KEY: True}
    clar_id = await _park(app_session, w, context, source="chat")
    [row] = await _rows(app_session, w, "clarification.created")
    assert (row.member_id, row.subject_id) == (w.seatless, clar_id)
    assert row.link == f"/oscar?session={session_id}"
    assert row.title["en"] == "Question from 'Nora'"
    assert row.body == (
        {
            "en": "This content isn't shared with you.",
            "de": "Dieser Inhalt ist für dich nicht freigegeben.",
        }
        if hidden
        else {"en": "Welche Preisliste?", "de": "Welche Preisliste?"}
    )
    assert "Preisliste" not in str(pushes)


async def test_oscar_asks_his_member_without_what_they_may_not_see(
    app_session: AppSessionFactory, pushes: list[Any]
) -> None:
    """Outside a chat turn too: a run that goes on for them, and read for nobody."""
    w = await _world(app_session)
    async with app_session(w.tenant) as db:
        (await db.get_one(m.Agent, w.agent.id)).is_tenant_assistant = True
    read = {AREAS_KEY: [f"{uuid.uuid4()}:accounting"], UNASKED_KEY: True}
    told = {}
    for who in (w.viewer, w.approver):
        await _park(app_session, w, {"on_behalf_of": str(who), **read}, source="decision")
    for row in await _rows(app_session, w, "clarification.created"):
        told[row.member_id] = row.body["en"]
    assert told == {
        w.viewer: "This content isn't shared with you.",
        w.approver: "Welche Preisliste?",
    }


async def test_nobody_hears_of_a_chat_question_once_its_member_is_offboarded(
    app_session: AppSessionFactory, pushes: list[Any]
) -> None:
    w = await _world(app_session)
    session_id = await _chat_of(app_session, w, w.seatless)
    async with app_session(w.tenant) as db:
        member = await db.get(m.OrgMember, w.seatless)
        assert member is not None
        member.deleted_at = func.now()
    await _park(app_session, w, {"chat_session_id": str(session_id)}, source="chat")
    assert pushes == []
    assert await _rows(app_session, w, "clarification.created") == []


async def test_a_question_push_follows_the_members_setting(
    app_session: AppSessionFactory, pushes: list[Any]
) -> None:
    w = await _world(app_session)
    async with app_session(w.tenant) as db:
        db.add(
            m.MemberNotificationSetting(
                tenant_id=w.tenant,
                member_id=w.approver,
                kind="clarification.created",
                push_enabled=False,
            )
        )
    await _park(app_session, w, {})
    assert [mid for mid, _ in pushes] == [w.boss]


class _Messenger:
    channel_id = "telegram"

    def __init__(self) -> None:
        self.told: list[str] = []

    def is_direct(self, external_id: str) -> bool:
        return True

    def capabilities(self) -> Any:
        from oc8.channels.notice import ChannelCapabilities

        return ChannelCapabilities(max_classification="internal")

    async def deliver(self, notice: Any, *, external_id: str) -> str | None:
        self.told.append(external_id)
        return None


async def test_a_new_approval_sends_one_messenger_message_and_the_toggle_governs_it(
    app_session: AppSessionFactory, pushes: list[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    from oc8.channels import dispatch

    w = await _world(app_session)
    chan = _Messenger()
    generic: list[Any] = []

    async def _say(*args: Any, **kwargs: Any) -> None:
        generic.append(args)

    monkeypatch.setattr(dispatch, "tell_sender_gated", _say)
    async with app_session(w.tenant) as db:
        for mid, ext in ((w.approver, "ext-approver"), (w.boss, "ext-boss")):
            db.add(
                m.ApprovalChannelBinding(
                    tenant_id=w.tenant,
                    channel="telegram",
                    user_id=uuid.uuid4(),
                    member_id=mid,
                    external_id=ext,
                )
            )
        db.add(
            m.MemberNotificationSetting(
                tenant_id=w.tenant,
                member_id=w.boss,
                kind="approval.created",
                messenger_enabled=False,
            )
        )
    async with app_session(w.tenant) as db:
        approval = await raise_approval(
            db,
            tenant_id=w.tenant,
            agent_id=w.agent.id,
            action_type="tool_send",
            title="Angebot",
            detail="x",
        )
        # The interactive announcement, as `_announce` sends it.
        await dispatch.announce(db, approval, channels={"telegram": chan})
    await _drain()
    # Exactly the one who kept messenger on, once -- and no generic line.
    assert chan.told == ["ext-approver"]
    assert generic == []


# --- private cards: only their owner is ever told ------------------------------


async def _private_world(
    app_session: AppSessionFactory,
) -> tuple[_World, uuid.UUID, uuid.UUID, m.Agent]:
    """The shared world plus a personal department with its owner (a seat, and
    a device), an administrator who holds `approval:decide_any` through a token
    role, and a personal agent. Returns (world, owner, admin, personal agent)."""
    from oc8.authz.permissions import ORG_ADMIN

    w = await _world(app_session)
    async with app_session(w.tenant) as db:
        owner = await _member(db, w.tenant)
        admin = await _member(db, w.tenant)
        (await db.get(m.OrgMember, admin)).last_token_role = ORG_ADMIN  # type: ignore[union-attr]
        personal = m.Department(
            tenant_id=w.tenant,
            name="Privat",
            frame={"closed": True},
            kind="personal",
            owner_member_id=owner,
        )
        db.add(personal)
        await db.flush()
        db.add(
            m.OrgMemberDepartment(
                tenant_id=w.tenant,
                member_id=owner,
                department_id=personal.id,
                seat_role=SEAT_APPROVER,
                agent_manage=True,
            )
        )
        agent = m.Agent(
            tenant_id=w.tenant,
            department_id=personal.id,
            name="Pia",
            status="idle",
            definition={},
            presentation={},
        )
        db.add(agent)
        await db.flush()
    return w, owner, admin, agent


async def _raise_for(
    app_session: AppSessionFactory, w: _World, agent: m.Agent, action_type: str = "tool_send"
) -> uuid.UUID:
    async with app_session(w.tenant) as db:
        approval = await raise_approval(
            db,
            tenant_id=w.tenant,
            agent_id=agent.id,
            action_type=action_type,
            title="Mail an die Bank senden",
            detail="Kontostand",
        )
        approval_id = approval.id
    await _drain()
    return approval_id


async def test_a_personal_agents_card_is_pushed_to_its_owner_alone(
    app_session: AppSessionFactory, pushes: list[Any]
) -> None:
    w, owner, admin, pia = await _private_world(app_session)
    await _raise_for(app_session, w, pia)
    # Not boss (decides everywhere), not the administrator, not the approver.
    assert [mid for mid, _ in pushes] == [owner]
    assert [r.member_id for r in await _rows(app_session, w, "approval.created")] == [owner]
    assert admin not in {mid for mid, _ in pushes}


async def test_nobody_hears_of_a_personal_card_once_its_owner_is_offboarded(
    app_session: AppSessionFactory, pushes: list[Any]
) -> None:
    import datetime as dt

    w, owner, _admin, pia = await _private_world(app_session)
    async with app_session(w.tenant) as db:
        (await db.get(m.OrgMember, owner)).deleted_at = dt.datetime.now(dt.UTC)  # type: ignore[union-attr]
    await _raise_for(app_session, w, pia)
    assert pushes == []
    assert await _rows(app_session, w, "approval.created") == []


async def test_a_member_owned_card_is_pushed_to_that_member_alone(
    app_session: AppSessionFactory, pushes: list[Any]
) -> None:
    w, owner, _admin, _pia = await _private_world(app_session)
    async with app_session(w.tenant) as db:
        await raise_approval(
            db,
            tenant_id=w.tenant,
            agent_id=w.agent.id,
            action_type="tool_send",
            title="Copilot on behalf of Anna wants to call update_record",
            detail="privater Zweck",
            payload={"direct_access": {"member_id": str(owner), "decider": "member"}},
            department_id=None,
            announce_to_member=owner,
        )
    await _drain()
    assert [mid for mid, _ in pushes] == [owner]
    assert [r.member_id for r in await _rows(app_session, w, "approval.created")] == [owner]


async def test_a_blast_radius_alarm_goes_to_the_owner_and_exactly_those_who_may_decide_it(
    app_session: AppSessionFactory, pushes: list[Any]
) -> None:
    """`OWNER_DECIDES_TOO`: filed in a personal department it is not private
    (`is_personal_card` is False for it), the owner applies it there, and so
    does anybody holding `approval:decide_any`. Nobody else."""
    from oc8.approvals.service import decision_refusal
    from oc8.authz.scope import HumanActor, scope_for_member

    w, owner, admin, pia = await _private_world(app_session)
    approval_id = await _raise_for(app_session, w, pia, action_type="blast_radius")
    told = {mid for mid, _ in pushes}
    async with app_session(w.tenant) as db:
        approval = await db.get(m.ApprovalRequest, approval_id)
        assert approval is not None
        from oc8.auth.principal import Principal

        may: set[uuid.UUID] = set()
        for mid in (w.approver, w.viewer, w.outsider, w.boss, w.seatless, owner, admin):
            member = await db.get(m.OrgMember, mid)
            assert member is not None
            actor = HumanActor(
                principal=Principal(
                    subject=member.subject,
                    tenant_id=w.tenant,
                    role=member.last_token_role or "",
                ),
                member=member,
                scope=await scope_for_member(db, member, token_role=member.last_token_role),
            )
            if await decision_refusal(db, approval, actor=actor) is None:
                may.add(mid)
    assert owner in told and w.approver not in told and w.viewer not in told
    assert told == may


# --- settled rows ---------------------------------------------------------------


async def test_deciding_an_approval_marks_its_bell_rows_read_for_everyone(
    app_session: AppSessionFactory, pushes: list[Any]
) -> None:
    from oc8.approvals import decide_approval
    from oc8.auth.principal import Principal
    from oc8.authz.scope import HumanActor, scope_for_principal

    w = await _world(app_session)
    approval_id = await _raise(app_session, w)
    assert all(r.read_at is None for r in await _rows(app_session, w, "approval.created"))
    async with app_session(w.tenant) as db:
        member = await db.get(m.OrgMember, w.approver)
        assert member is not None
        principal = Principal(subject=member.subject, tenant_id=w.tenant, role="member")
        resolved, scope = await scope_for_principal(db, principal)
        assert resolved is not None
        approval = await db.get(m.ApprovalRequest, approval_id)
        assert approval is not None
        await decide_approval(
            db,
            approval,
            decision="reject",
            tenant_id=w.tenant,
            actor=HumanActor(principal=principal, member=resolved, scope=scope),
        )
    rows = await _rows(app_session, w, "approval.created")
    assert len(rows) == 2 and all(r.read_at is not None for r in rows)


async def test_answering_a_question_marks_its_bell_rows_read(
    app_session: AppSessionFactory, pushes: list[Any]
) -> None:
    from oc8.runtime.clarification import resolve_clarification

    w = await _world(app_session)
    async with app_session(w.tenant) as db:
        run = m.AgentRun(
            tenant_id=w.tenant,
            agent_id=w.agent.id,
            state=RunState.RUNNING.value,
            context={},
            source="manual",
        )
        db.add(run)
        await db.flush()
        await request_clarification(db, run=run, question="Welche Preisliste?")
        run_id = run.id
    await _drain()
    rows = await _rows(app_session, w, "clarification.created")
    assert rows and all(r.read_at is None for r in rows)
    async with app_session(w.tenant) as db:
        run = await db.get(m.AgentRun, run_id)
        assert run is not None
        await resolve_clarification(db, run=run, answer="Liste A", answered_by=None)
    rows = await _rows(app_session, w, "clarification.created")
    assert rows and all(r.read_at is not None for r in rows)


# --- the pre-filter, when every member has a token role on record ---------------


async def _every_member_has_a_token_role(
    app_session: AppSessionFactory,
) -> tuple[_World, dict[str, uuid.UUID]]:
    """Everybody has `last_token_role` set, as in production. Returns the world
    and named extra members, each with the authority its name says."""
    from oc8.authz.permissions import APPROVAL_DECIDE_ANY, MEMBER_ROLE, ORG_ADMIN

    w = await _world(app_session)
    named: dict[str, uuid.UUID] = {}
    async with app_session(w.tenant) as db:
        admin_role = m.Role(tenant_id=w.tenant, name=ORG_ADMIN, builtin=True, kind="human")
        member_role = m.Role(tenant_id=w.tenant, name=MEMBER_ROLE, builtin=True, kind="human")
        custom = m.Role(tenant_id=w.tenant, name="Freigeber", builtin=False, kind="human")
        plain_custom = m.Role(tenant_id=w.tenant, name="Leser", builtin=False, kind="human")
        db.add_all([admin_role, member_role, custom, plain_custom])
        await db.flush()
        db.add(
            m.RolePermission(tenant_id=w.tenant, role_id=custom.id, permission=APPROVAL_DECIDE_ANY)
        )
        for name, role_id, token in (
            ("token_admin", None, ORG_ADMIN),
            ("token_member", None, MEMBER_ROLE),
            ("assigned_admin", admin_role.id, MEMBER_ROLE),
            ("assigned_custom", custom.id, MEMBER_ROLE),
            # An assigned role replaces the token: this one is NOT a decider.
            ("assigned_member_with_admin_token", member_role.id, ORG_ADMIN),
            ("assigned_plain_custom_with_admin_token", plain_custom.id, ORG_ADMIN),
        ):
            mid = await _member(db, w.tenant)
            member = await db.get(m.OrgMember, mid)
            assert member is not None
            member.role_id = role_id
            member.last_token_role = token
            named[name] = mid
        for mid in (w.approver, w.viewer, w.outsider, w.boss, w.seatless):
            member = await db.get(m.OrgMember, mid)
            assert member is not None
            member.last_token_role = MEMBER_ROLE
    return w, named


async def test_the_prefilter_narrows_when_everybody_has_a_token_role_and_keeps_every_decider(
    app_session: AppSessionFactory, pushes: list[Any]
) -> None:
    from oc8.notifications.events import _candidates

    w, n = await _every_member_has_a_token_role(app_session)
    async with app_session(w.tenant) as db:
        sales = w.agent.department_id
        candidates = {c.id for c in await _candidates(db, w.tenant, department_id=sales)}
    deciders = {
        w.approver,  # a seat
        w.boss,  # all_departments
        n["token_admin"],  # decide_any through the token
        n["assigned_admin"],  # decide_any through an assigned built-in role
    }
    assert deciders <= candidates
    # Not candidates: no seat here, no decide_any from the authority that counts.
    for nobody in (
        w.outsider,
        w.seatless,
        n["token_member"],
        n["assigned_member_with_admin_token"],
        n["assigned_plain_custom_with_admin_token"],
        # `approval:decide_any` is not delegable to a tenant-defined role, so
        # this grant counts for nothing (`authority._role_and_permissions`).
        n["assigned_custom"],
    ):
        assert nobody not in candidates
    await _raise(app_session, w)
    # The viewer is a candidate (a seat) but fails the full predicate.
    told = {mid for mid, _ in pushes}
    assert told == deciders, [k for k, v in n.items() if v in deciders - told]


async def test_cancelling_a_run_parked_on_a_question_marks_its_bell_rows_read(
    app_session: AppSessionFactory, pushes: list[Any]
) -> None:
    from oc8.runtime.cancellation import wake_input_wait

    w = await _world(app_session)
    async with app_session(w.tenant) as db:
        run = m.AgentRun(
            tenant_id=w.tenant,
            agent_id=w.agent.id,
            state=RunState.RUNNING.value,
            context={},
            source="manual",
        )
        db.add(run)
        await db.flush()
        await request_clarification(db, run=run, question="Welche Preisliste?")
        run_id = run.id
    await _drain()
    rows = await _rows(app_session, w, "clarification.created")
    assert rows and all(r.read_at is None for r in rows)
    async with app_session(w.tenant) as db:
        run = await db.get(m.AgentRun, run_id)
        assert run is not None
        assert await wake_input_wait(db, run) is True
    rows = await _rows(app_session, w, "clarification.created")
    assert rows and all(r.read_at is not None for r in rows)
