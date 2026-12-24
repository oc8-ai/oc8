"""Telling an agent's editors what it learned (`oc8.learning.notify`)."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator
from datetime import timedelta
from typing import Any, get_args

import pytest
from sqlalchemy import func, select, update

from oc8 import models as m
from oc8.authz.permissions import SEAT_VIEWER
from oc8.authz.scope import subject_uuid_for
from oc8.learning import notify as learn_notify
from oc8.notifications import delivery, service
from tests.conftest import AppSessionFactory
from tests.learning.rule_fixtures import decided_card

pytestmark = pytest.mark.asyncio

LESSON = "List net prices first because business customers compare net."


@pytest.fixture
async def delivered(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[list[dict[str, Any]]]:
    calls: list[dict[str, Any]] = []

    async def _fake(**kwargs: Any) -> None:
        calls.append(kwargs)

    monkeypatch.setattr(delivery, "deliver", _fake)
    yield calls
    while service._background_tasks:
        await asyncio.gather(*list(service._background_tasks), return_exceptions=True)


async def _member(
    db: Any, tenant: uuid.UUID, *, seat_in: uuid.UUID | None = None, manage: bool = False
) -> uuid.UUID:
    subject = f"u-{uuid.uuid4().hex}"
    member = m.OrgMember(tenant_id=tenant, subject=subject, subject_uuid=subject_uuid_for(subject))
    db.add(member)
    await db.flush()
    if seat_in is not None:
        db.add(
            m.OrgMemberDepartment(
                tenant_id=tenant,
                member_id=member.id,
                department_id=seat_in,
                seat_role=SEAT_VIEWER,
                agent_manage=manage,
            )
        )
        await db.flush()
    return member.id


async def _agent(db: Any, tenant: uuid.UUID, *, copilot: bool = False) -> m.Agent:
    dept = m.Department(tenant_id=tenant, name=f"Vertrieb {uuid.uuid4().hex[:4]}")
    db.add(dept)
    await db.flush()
    agent = m.Agent(
        tenant_id=tenant,
        department_id=dept.id,
        name="Nora",
        status="idle",
        definition={},
        presentation={},
        is_tenant_assistant=copilot,
    )
    db.add(agent)
    await db.flush()
    return agent


def _record(agent: m.Agent, text: str = LESSON) -> m.MemoryRecord:
    return m.MemoryRecord(id=uuid.uuid4(), tenant_id=agent.tenant_id, content=text)


async def _rows(app_session: AppSessionFactory, tenant: uuid.UUID) -> list[m.MemberNotification]:
    async with app_session(tenant) as db:
        return list(
            (await db.execute(select(m.MemberNotification).order_by(m.MemberNotification.kind)))
            .scalars()
            .all()
        )


async def test_the_kinds_are_registered_and_configurable() -> None:
    kinds = get_args(service.NotificationKind)
    assert "agent_learned" in kinds and "agent_lesson_proposed" in kinds
    assert "agent_rule_suggested" in kinds


async def test_only_members_who_may_edit_the_agent_are_told(
    app_session: AppSessionFactory, delivered: list[dict[str, Any]]
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent = await _agent(db, tenant)
        other = await _agent(db, tenant)
        editor = await _member(db, tenant, seat_in=agent.department_id, manage=True)
        await _member(db, tenant, seat_in=agent.department_id)  # a viewer
        await _member(db, tenant, seat_in=other.department_id, manage=True)  # elsewhere
        await learn_notify.announce_learned(db, agent=agent, record=_record(agent), member_id=None)
        agent_id = agent.id
    [row] = await _rows(app_session, tenant)
    assert row.member_id == editor
    assert (row.kind, row.subject_id) == ("agent_learned", agent_id)
    assert row.title == {"en": "Nora learned something", "de": "Nora hat etwas gelernt"}
    assert LESSON not in str(row.body)
    assert row.body["de"] == "Öffne das Gedächtnis von Nora, um sie anzusehen."
    assert delivered[0]["classification"] == "confidential"
    assert LESSON not in str(delivered[0]["body"])
    assert row.link == f"/agents/{agent_id}?tab=memory"
    assert [c["kind"] for c in delivered] == ["agent_learned"]


async def test_a_personal_agent_tells_its_owner_alone(
    app_session: AppSessionFactory, delivered: list[dict[str, Any]]
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        owner = await _member(db, tenant)
        colleague = await _member(db, tenant)
        dept = m.Department(
            tenant_id=tenant,
            name="Meine",
            kind="personal",
            owner_member_id=owner,
            frame={"closed": "true"},
        )
        db.add(dept)
        await db.flush()
        for mid in (owner, colleague):
            db.add(
                m.OrgMemberDepartment(
                    tenant_id=tenant,
                    member_id=mid,
                    department_id=dept.id,
                    seat_role=SEAT_VIEWER,
                    agent_manage=True,
                )
            )
        agent = m.Agent(
            tenant_id=tenant, department_id=dept.id, name="Mine", definition={}, presentation={}
        )
        db.add(agent)
        await db.flush()
        recipients = await learn_notify.lesson_recipients(db, agent=agent, member_id=None)
    assert recipients == [owner]


async def test_the_copilot_tells_only_its_person(
    app_session: AppSessionFactory, delivered: list[dict[str, Any]]
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        copilot = await _agent(db, tenant, copilot=True)
        person = await _member(db, tenant, seat_in=copilot.department_id, manage=True)
        await _member(db, tenant, seat_in=copilot.department_id, manage=True)
        await learn_notify.announce_learned(
            db, agent=copilot, record=_record(copilot), member_id=person
        )
    [row] = await _rows(app_session, tenant)
    assert row.member_id == person
    # Its lessons are the person's own notes: the link opens those, never the
    # agent's memory tab (member notes hidden there, closed to non-editors).
    assert row.link == "/oscar?work=notes"
    assert "memory" not in row.link and str(copilot.id) not in row.link


async def test_a_proposal_is_its_own_kind(
    app_session: AppSessionFactory, delivered: list[dict[str, Any]]
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent = await _agent(db, tenant)
        editor = await _member(db, tenant, seat_in=agent.department_id, manage=True)
        await learn_notify.announce_proposed(db, agent=agent, record=_record(agent), member_id=None)
    [row] = await _rows(app_session, tenant)
    assert (row.member_id, row.kind) == (editor, "agent_lesson_proposed")
    assert row.title == {
        "en": "Nora wants to learn something",
        "de": "Nora möchte etwas dazulernen",
    }
    assert LESSON not in str(row.body)
    assert [c["kind"] for c in delivered] == ["agent_lesson_proposed"]


async def test_two_lessons_within_ten_minutes_are_one_notification(
    app_session: AppSessionFactory, delivered: list[dict[str, Any]]
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent = await _agent(db, tenant)
        await _member(db, tenant, seat_in=agent.department_id, manage=True)
        await learn_notify.announce_learned(db, agent=agent, record=_record(agent), member_id=None)
    async with app_session(tenant) as db:
        await learn_notify.announce_learned(
            db, agent=agent, record=_record(agent, "Second."), member_id=None
        )
    assert len(await _rows(app_session, tenant)) == 1
    assert len(delivered) == 1


async def test_after_the_window_the_unread_row_is_refreshed_and_told_again(
    app_session: AppSessionFactory, delivered: list[dict[str, Any]]
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent = await _agent(db, tenant)
        await _member(db, tenant, seat_in=agent.department_id, manage=True)
        await learn_notify.announce_learned(db, agent=agent, record=_record(agent), member_id=None)
    async with app_session(tenant) as db:
        await db.execute(
            update(m.MemberNotification).values(
                created_at=func.now() - timedelta(seconds=learn_notify.LEARNED_NOTIFY_WINDOW + 5)
            )
        )
    async with app_session(tenant) as db:
        await learn_notify.announce_learned(
            db, agent=agent, record=_record(agent, "Second."), member_id=None
        )
    [row] = await _rows(app_session, tenant)
    assert row.body["en"] == "Open Nora's memory to see it."  # the one unread row, refreshed
    assert len(delivered) == 2


async def test_a_member_who_switched_the_kind_off_gets_no_push(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        on = await _member(db, tenant)
        off = await _member(db, tenant)
        db.add(
            m.MemberNotificationSetting(
                tenant_id=tenant, member_id=off, kind="agent_learned", push_enabled=False
            )
        )
    sent: list[list[uuid.UUID]] = []

    async def _push(_db: Any, *, member_ids: Any, **_: Any) -> None:
        sent.append(list(member_ids))

    monkeypatch.setattr(delivery, "send_push_to_members", _push)
    monkeypatch.setattr(delivery, "get_event_bus", lambda: _Bus())
    await delivery.deliver(
        tenant_id=tenant,
        member_ids=[on, off],
        kind="agent_learned",
        title=("a", "b"),
        body=("c", "d"),
        link="/x",
        classification="internal",
        messenger=False,
    )
    assert sent == [[on]]


class _Bus:
    async def publish_member_event(self, *_: Any, **__: Any) -> None:
        return None


async def test_a_failing_notification_never_breaks_the_lesson(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant = uuid.uuid4()

    async def _boom(*_: Any, **__: Any) -> None:
        raise RuntimeError("no")

    monkeypatch.setattr(learn_notify, "notify", _boom)
    async with app_session(tenant) as db:
        agent = await _agent(db, tenant)
        await _member(db, tenant, seat_in=agent.department_id, manage=True)
        await learn_notify.announce_learned(db, agent=agent, record=_record(agent), member_id=None)
        await learn_notify.announce_proposed(db, agent=agent, record=_record(agent), member_id=None)
    assert await _rows(app_session, tenant) == []


async def test_a_read_row_within_the_window_does_not_silence_a_new_one(
    app_session: AppSessionFactory, delivered: list[dict[str, Any]]
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent = await _agent(db, tenant)
        await _member(db, tenant, seat_in=agent.department_id, manage=True)
        await learn_notify.announce_proposed(db, agent=agent, record=_record(agent), member_id=None)
    async with app_session(tenant) as db:
        await db.execute(update(m.MemberNotification).values(read_at=func.now()))
    async with app_session(tenant) as db:
        await learn_notify.announce_proposed(
            db, agent=agent, record=_record(agent, "Other."), member_id=None
        )
    rows = await _rows(app_session, tenant)
    assert sorted(r.read_at is None for r in rows) == [False, True]
    assert len(delivered) == 2


def _suggestion(agent: m.Agent, card: str) -> m.RuleSuggestion:
    return m.RuleSuggestion(
        id=uuid.uuid4(),
        tenant_id=agent.tenant_id,
        agent_id=agent.id,
        connection="email",
        tool="mail_draft",
        own_action="",
        tier="write",
        pattern="up_to",
        bound=1900,
        proposal={},
        evidence={"highest_approved": "1940", "approvals": [card]},
        marker="m",
    )


async def test_a_rule_suggestion_tells_the_editors_without_its_values(
    app_session: AppSessionFactory, delivered: list[dict[str, Any]]
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent = await _agent(db, tenant)
        editor = await _member(db, tenant, seat_in=agent.department_id, manage=True)
        await _member(db, tenant, seat_in=agent.department_id)  # a viewer
        made = _suggestion(agent, await decided_card(db, agent))
        await learn_notify.announce_rule_suggestion(db, agent=agent, suggestion=made)
        await learn_notify.announce_rule_suggestion(db, agent=agent, suggestion=made)
        agent_id = agent.id
    [row] = await _rows(app_session, tenant)
    assert (row.member_id, row.kind, row.subject_id) == (editor, "agent_rule_suggested", agent_id)
    assert row.title == {
        "en": "Nora could do something on its own",
        "de": "Nora könnte etwas selbstständig erledigen",
    }
    assert row.body == {
        "en": "Open Nora's Tools & Access to see the suggestion.",
        "de": "Öffne „Tools & Zugriff“ von Nora, um den Vorschlag zu sehen.",
    }
    assert row.link == f"/agents/{agent_id}?tab=guardrails"
    assert "1900" not in str(row.body) and "1940" not in str(row.body)
    assert [c["kind"] for c in delivered] == ["agent_rule_suggested"]
    assert delivered[0]["classification"] == "confidential"
    assert delivered[0]["messenger"] is False


async def test_the_copilot_gets_no_rule_suggestion_notice(
    app_session: AppSessionFactory, delivered: list[dict[str, Any]]
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        copilot = await _agent(db, tenant, copilot=True)
        await _member(db, tenant, seat_in=copilot.department_id, manage=True)
        await learn_notify.announce_rule_suggestion(
            db, agent=copilot, suggestion=_suggestion(copilot, await decided_card(db, copilot))
        )
    assert await _rows(app_session, tenant) == []
