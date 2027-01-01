"""A messenger never has more rights than its person has now: what a phone is told and may
do comes from the stored role, the seats and `all_departments`, asked each time.

The channel is an invented one: nothing here depends on a messenger's name.
"""

from __future__ import annotations

import datetime as dt
import uuid
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any, cast

import pytest

from oc8 import models as m
from oc8.authz.permissions import (
    AUDITOR,
    COPILOT_USE,
    MEMBER_ROLE,
    ORG_ADMIN,
    SEAT_APPROVER,
    SEAT_VIEWER,
)
from oc8.authz.scope import subject_uuid_for
from oc8.channels import ChannelCapabilities
from oc8.channels.base import ApprovalChannel
from oc8.channels.dispatch import REFUSED, announce, authorized_member, decision_from
from oc8.channels.notice import ApprovalNotice
from tests.channels.linking import mark_of
from tests.conftest import AppSessionFactory

pytestmark = pytest.mark.asyncio

CHANNEL = "zz_unknown"


@dataclass
class _Channel:
    channel_id: str = CHANNEL
    delivered: list[str] = field(default_factory=list)
    said: list[tuple[str, str]] = field(default_factory=list)

    def is_direct(self, external_id: str) -> bool:
        return True

    def capabilities(self) -> ChannelCapabilities:
        return ChannelCapabilities(max_classification="confidential")

    async def deliver(self, notice: ApprovalNotice, *, external_id: str) -> str | None:
        self.delivered.append(external_id)
        return f"msg-{external_id}"

    async def withdraw(self, *a: Any, **k: Any) -> None:
        return None

    async def say(self, external_id: str, text: str) -> None:
        self.said.append((external_id, text))


async def _role(db: Any, tenant: uuid.UUID, name: str, *permissions: str) -> uuid.UUID:
    role = m.Role(tenant_id=tenant, name=name, builtin=not permissions, kind="human")
    db.add(role)
    await db.flush()
    db.add_all(
        m.RolePermission(tenant_id=tenant, role_id=role.id, permission=p) for p in permissions
    )
    await db.flush()
    return role.id


async def _with_a_phone(db: Any, tenant: uuid.UUID, subject: str, **kw: Any) -> m.OrgMember:
    member = m.OrgMember(
        tenant_id=tenant, subject=subject, subject_uuid=subject_uuid_for(subject), **kw
    )
    db.add(member)
    await db.flush()
    db.add(
        m.ApprovalChannelBinding(
            tenant_id=tenant,
            channel=CHANNEL,
            user_id=member.subject_uuid,
            external_id=f"phone-{subject}",
            member_id=member.id,
        )
    )
    await db.flush()
    return member


async def _held_call(db: Any, tenant: uuid.UUID, **kw: Any) -> m.ApprovalRequest:
    """A department's card nobody here has a seat for."""
    department = m.Department(tenant_id=tenant, name="Entwicklung")
    db.add(department)
    await db.flush()
    agent = m.Agent(tenant_id=tenant, department_id=department.id, name="Ada")
    db.add(agent)
    await db.flush()
    card = m.ApprovalRequest(
        tenant_id=tenant,
        agent_id=agent.id,
        status="pending",
        title="Produktionszugang",
        detail="",
        **{"department_id": department.id, "action_type": "tool_send", **kw},
    )
    db.add(card)
    await db.flush()
    return card


async def _told(db: Any, card: m.ApprovalRequest) -> list[str]:
    channel = _Channel()
    await announce(db, card, channels={CHANNEL: cast(ApprovalChannel, channel)})
    return sorted(channel.delivered)


async def _tap(app_session: AppSessionFactory, card: m.ApprovalRequest, phone: str) -> str:
    """The card's status after an approve tapped on `phone`, or the refusal."""
    async with app_session(card.tenant_id) as db:
        try:
            result = await decision_from(
                db,
                tenant_id=card.tenant_id,
                channel_id=CHANNEL,
                external_id=phone,
                approval_id=card.id,
                verdict="approve",
                mark=await mark_of(db, card.id),
            )
        except PermissionError as exc:
            await db.rollback()
            return str(exc)
        return str(result.approval.status)


# ----------------------------------------------------- cards of a department


async def test_an_assigned_decider_is_told_and_decides_without_the_flag(
    app_session: AppSessionFactory,
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        admin = await _role(db, tenant, ORG_ADMIN)
        boss = await _with_a_phone(db, tenant, "boss", role_id=admin)
        assert boss.all_departments is False
        card = await _held_call(db, tenant)
        assert await _told(db, card) == ["phone-boss"]
    assert await _tap(app_session, card, "phone-boss") == "approved"


async def test_a_card_of_the_whole_organisation_reaches_an_assigned_decider(
    app_session: AppSessionFactory,
) -> None:
    """Told as before, and still not decided by phone: no phone holds `budget:manage`."""
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        await _with_a_phone(db, tenant, "boss", role_id=await _role(db, tenant, ORG_ADMIN))
        await _with_a_phone(db, tenant, "pat")
        card = await _held_call(db, tenant, department_id=None, action_type="budget_incident")
        assert await _told(db, card) == ["phone-boss"]
    assert await _tap(app_session, card, "phone-boss") == REFUSED


async def test_who_may_only_look_everywhere_is_told_and_decides_nothing(
    app_session: AppSessionFactory,
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        await _with_a_phone(db, tenant, "rev", role_id=await _role(db, tenant, AUDITOR))
        card = await _held_call(db, tenant)
        assert await _told(db, card) == ["phone-rev"]
    assert await _tap(app_session, card, "phone-rev") == REFUSED


async def test_a_role_that_only_bears_the_name_reaches_nothing(
    app_session: AppSessionFactory,
) -> None:
    """A tenant's own role called like a built-in one, even with the row written by hand;
    and a built-in one that was deleted."""
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        named = await _role(db, tenant, ORG_ADMIN, "approval:decide_any", "approval:view_any")
        await _with_a_phone(db, tenant, "named", role_id=named)
        gone = await _role(db, tenant, AUDITOR)
        (await db.get_one(m.Role, gone)).deleted_at = dt.datetime.now(dt.UTC)
        await _with_a_phone(db, tenant, "gone", role_id=gone)
        card = await _held_call(db, tenant)
        assert await _told(db, card) == []
    for phone in ("phone-named", "phone-gone"):
        assert await _tap(app_session, card, phone) == REFUSED


async def test_a_role_taken_away_stops_the_next_tap(app_session: AppSessionFactory) -> None:
    """The button is on the phone already."""
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        admin = await _role(db, tenant, ORG_ADMIN)
        boss = await _with_a_phone(db, tenant, "boss", role_id=admin)
        card = await _held_call(db, tenant)
        assert await _told(db, card) == ["phone-boss"]
    async with app_session(tenant) as db:
        (await db.get_one(m.OrgMember, boss.id)).role_id = await _role(
            db, tenant, "Praktikant", COPILOT_USE
        )
    assert await _tap(app_session, card, "phone-boss") == REFUSED
    async with app_session(tenant) as db:
        row = await db.get_one(m.ApprovalRequest, card.id)
        assert (row.status, row.decided_by) == ("pending", None)
        assert await _told(db, row) == []


async def test_a_removed_member_writes_and_taps_in_vain(app_session: AppSessionFactory) -> None:
    """Even while the link is still there: removing them ends it in the same commit."""
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        admin = await _role(db, tenant, ORG_ADMIN)
        boss = await _with_a_phone(db, tenant, "boss", role_id=admin, all_departments=True)
        card = await _held_call(db, tenant)
        assert await _told(db, card) == ["phone-boss"]
        boss.deleted_at = dt.datetime.now(dt.UTC)
    assert await _tap(app_session, card, "phone-boss") == REFUSED
    impl = _Channel()
    async with app_session(tenant) as db:
        row = await db.get_one(m.ApprovalRequest, card.id)
        assert (row.status, await _told(db, row)) == ("pending", [])
        assert not await authorized_member(
            db, impl, tenant_id=tenant, channel=CHANNEL, external_id="phone-boss"
        )
    assert impl.said == [("phone-boss", REFUSED)]


async def test_a_sign_in_admin_decides_no_department_card_by_phone(
    app_session: AppSessionFactory,
) -> None:
    """The identity provider may have taken the role away since."""
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        await _with_a_phone(
            db, tenant, "boss", last_token_role=ORG_ADMIN, last_seen_at=dt.datetime.now(dt.UTC)
        )
        card = await _held_call(db, tenant)
        assert await _told(db, card) == []
    assert await _tap(app_session, card, "phone-boss") == REFUSED


@pytest.mark.parametrize("seat", [SEAT_VIEWER, SEAT_APPROVER])
async def test_a_sign_in_role_opens_no_withheld_card(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch, seat: str
) -> None:
    """Whoever decides a card may read what it says. On a phone that is who decides it
    there, not who could with the role of an earlier sign-in."""
    from oc8.channels.dispatch import WAITS, _may_not_read

    async def withheld(_db: Any, cards: list[m.ApprovalRequest], **_kw: Any) -> set[uuid.UUID]:
        return {card.id for card in cards}

    monkeypatch.setattr("oc8.approvals.content.withheld_from", withheld)
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        pat = await _with_a_phone(
            db, tenant, "pat", last_token_role=ORG_ADMIN, last_seen_at=dt.datetime.now(dt.UTC)
        )
        card = await _held_call(db, tenant)
        assert card.department_id is not None
        db.add(
            m.OrgMemberDepartment(
                tenant_id=tenant,
                member_id=pat.id,
                department_id=card.department_id,
                seat_role=seat,
            )
        )
        await db.flush()
        from oc8.channels.binding import resolve

        phone = await resolve(db, tenant_id=tenant, channel=CHANNEL, external_id="phone-pat")
        assert phone is not None
        unread = await _may_not_read(db, card, [phone])
    assert unread == ({phone.id: WAITS} if seat == SEAT_VIEWER else {})


# ------------------------------------------------------------ one's own card


@pytest.mark.parametrize(
    ("days", "answered"), [(1, True), (31, False), (None, False)], ids=["here", "long ago", "never"]
)
async def test_who_may_chat_decides_their_own_card(
    app_session: AppSessionFactory, days: int | None, answered: bool
) -> None:
    """Also with a role from sign-in alone, for as long as that lets them chat."""
    tenant = uuid.uuid4()
    seen = None if days is None else dt.datetime.now(dt.UTC) - dt.timedelta(days=days)
    async with app_session(tenant) as db:
        pat = await _with_a_phone(db, tenant, "pat", last_token_role=MEMBER_ROLE, last_seen_at=seen)
        await _with_a_phone(db, tenant, "boss", all_departments=True)
        card = await _held_call(
            db,
            tenant,
            department_id=None,
            payload={
                "tool": "web_fetch",
                "arguments": {},
                "direct_access": {
                    "member_id": str(pat.id),
                    "decider": "member",
                    "web_scope": "host:example.com",
                },
            },
        )
        assert await _told(db, card) == (["phone-pat"] if answered else [])
    assert await _tap(app_session, card, "phone-boss") == REFUSED
    assert await _tap(app_session, card, "phone-pat") == ("approved" if answered else REFUSED)


# ------------------------------------------------------------- who may chat


async def test_carry_over_and_dispatch_refuse_the_same_people(
    app_session: AppSessionFactory,
) -> None:
    from oc8.chat.carry_over import _refusal
    from tests.runtime.test_carried_over_inputs import _world

    now = dt.datetime.now(dt.UTC)
    old = now - dt.timedelta(days=31)
    nobody: dict[str, Any] = {"role_id": None, "last_token_role": None, "last_seen_at": None}
    world = await _world(app_session, messenger=True)
    async with app_session(world.tenant) as db:
        oscar = await _role(db, world.tenant, "Praktikant", COPILOT_USE)
        without = await _role(db, world.tenant, "Leser", "agent:view")
    people: dict[str, tuple[dict[str, Any], bool]] = {
        "assigned": ({"role_id": oscar}, True),
        "assigned without Oscar": (
            {"role_id": without, "last_token_role": ORG_ADMIN, "last_seen_at": now},
            False,
        ),
        "from sign-in": ({"last_token_role": MEMBER_ROLE, "last_seen_at": now}, True),
        "sign-in long ago": ({"last_token_role": MEMBER_ROLE, "last_seen_at": old}, False),
        "never seen": ({"last_token_role": MEMBER_ROLE}, False),
        "only everywhere": ({"all_departments": True}, False),
        "removed": ({"role_id": oscar, "deleted_at": now}, False),
    }
    for who, (stored, may) in people.items():
        async with app_session(world.tenant) as db:
            member = await db.get_one(m.OrgMember, world.member_id)
            for key, value in {**nobody, **stored}.items():
                setattr(member, key, value)
        impl = _Channel()
        async with app_session(world.tenant) as db:
            entered = await authorized_member(
                db, impl, tenant_id=world.tenant, channel="telegram", external_id="777"
            )
            run = await db.get_one(m.AgentRun, world.run_id)
            rows = [SimpleNamespace(author_member_id=world.member_id, text="und?")]
            verdict = await _refusal(db, run=run, session_id=world.session_id, rows=cast(Any, rows))
        assert (entered is not None) is may, who
        assert isinstance(verdict, str) is not may, (who, verdict)
        assert impl.said == ([] if may else [("777", REFUSED)]), who
