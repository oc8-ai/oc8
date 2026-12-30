"""What linking a messenger does, and that it gives no right.

The webhook carries no oc8 token, so who a phone speaks for is written at LINK time, by
an authenticated request. It used to write `all_departments` as well, for whoever held
`approval:decide_any` just then, and that outlived the role. What a phone may do is asked
of the stored role when it does it (`authz.off_request`).
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any, cast

import pytest
from asgi_lifespan import LifespanManager
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from oc8 import models as m
from oc8.auth import get_identity_provider
from oc8.authz.permissions import ORG_ADMIN, SEAT_APPROVER
from oc8.authz.scope import subject_uuid_for
from oc8.channels.dispatch import decision_from
from oc8.main import create_app
from tests.channels.linking import mark_of
from tests.conftest import AppSessionFactory

pytestmark = pytest.mark.asyncio

CHANNEL = "fake"


class _FakeChannel:
    channel_id = CHANNEL

    def is_direct(self, external_id: str) -> bool:
        return True

    def capabilities(self) -> Any:
        from oc8.channels import ChannelCapabilities

        return ChannelCapabilities(max_classification="internal")

    async def verify_inbound(self, *, headers: dict[str, str], body: bytes) -> bool:
        return True

    def parse_inbound(self, update: dict[str, Any]) -> Any:
        return None

    async def deliver(self, notice: Any, *, external_id: str) -> str | None:
        return "handle"

    async def withdraw(self, *a: Any, **k: Any) -> None:
        return None


@asynccontextmanager
async def _http() -> AsyncIterator[AsyncClient]:
    app = create_app()
    async with LifespanManager(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
            yield c


@pytest.fixture(autouse=True)
def _channel(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _channels(_db: Any, *, tenant_id: uuid.UUID) -> dict[str, Any]:
        return {CHANNEL: _FakeChannel()}

    monkeypatch.setattr("oc8.api.v1.channels.channels_for_tenant", _channels)


async def _link(tenant: uuid.UUID, subject: str, role: str) -> int:
    token = get_identity_provider().mint(tenant_id=tenant, subject=subject, role=role)
    async with _http() as http:
        got = await http.post(
            f"/api/v1/channels/{CHANNEL}/link", headers={"Authorization": f"Bearer {token}"}
        )
    return got.status_code


async def _person(db: Any, subject: str) -> m.OrgMember:
    row = (await db.execute(select(m.OrgMember).where(m.OrgMember.subject == subject))).scalar_one()
    return cast(m.OrgMember, row)


async def test_linking_names_the_person_the_phone_speaks_for(
    app_session: AppSessionFactory,
) -> None:
    """A binding with `member_id IS NULL` decides nothing, so a link route that
    forgot to write it would produce phones that are told nothing and can answer
    nothing -- and the only symptom would be a bot that has gone quiet."""
    tenant = uuid.uuid4()
    assert await _link(tenant, "boss", "org_admin") == 200

    async with app_session(tenant) as db:
        member = await _person(db, "boss")
        binding = (await db.execute(select(m.ApprovalChannelBinding))).scalar_one()
        assert binding.member_id == member.id
        assert binding.user_id == member.subject_uuid, (
            "the uuid the binding is filed under is not the one the member is "
            "found by; every binding in the tenant would orphan itself"
        )


def _stored(member: m.OrgMember) -> dict[str, Any]:
    return {c.key: getattr(member, c.key) for c in m.OrgMember.__table__.columns}


@pytest.mark.parametrize("assigned", [False, True])
async def test_linking_writes_no_right(app_session: AppSessionFactory, assigned: bool) -> None:
    tenant = uuid.uuid4()
    token = get_identity_provider().mint(tenant_id=tenant, subject="boss", role=ORG_ADMIN)
    headers = {"Authorization": f"Bearer {token}"}
    async with _http() as http:
        assert (await http.get("/api/v1/me", headers=headers)).status_code == 200
        async with app_session(tenant) as db:
            member = await _person(db, "boss")
            if assigned:
                role = m.Role(tenant_id=tenant, name=ORG_ADMIN, builtin=True, kind="human")
                db.add(role)
                await db.flush()
                member.role_id = role.id
        async with app_session(tenant) as db:
            before = _stored(await _person(db, "boss"))
        linked = await http.post(f"/api/v1/channels/{CHANNEL}/link", headers=headers)
        assert linked.status_code == 200

    async with app_session(tenant) as db:
        assert _stored(await _person(db, "boss")) == before
        assert before["all_departments"] is False
        actions = (await db.execute(select(m.AuditEvent.action))).scalars().all()
        assert "member.all_departments_granted" not in actions


async def test_a_phone_that_decides_everywhere_still_lifts_no_budget(
    app_session: AppSessionFactory,
) -> None:
    """`all_departments`, given by an administrator, carries a phone into a department its
    owner has no seat in; without it the phone is refused with the one sentence.

    Asked of a held tool call. The tenant-wide budget incident is within the scope as
    well, but approving it applies a `budget:manage` effect, and no `ChannelActor` holds a
    tenant-wide permission (`approvals/service.py::EFFECT_PERMISSIONS`): a scope says
    WHERE, never WHAT.
    """
    tenant = uuid.uuid4()
    assert await _link(tenant, "boss", "org_admin") == 200

    async with app_session(tenant) as db:
        boss = await _person(db, "boss")
        boss.all_departments = True
        binding = (
            await db.execute(
                select(m.ApprovalChannelBinding).where(
                    m.ApprovalChannelBinding.member_id == boss.id
                )
            )
        ).scalar_one()
        binding.external_id = "chat-boss"
        binding.code = None

        # The control: a real person, a real live seat, a real bound phone --
        # and no `all_departments`.
        sales = m.Department(tenant_id=tenant, name="Vertrieb")
        db.add(sales)
        await db.flush()
        seated = m.OrgMember(
            tenant_id=tenant,
            subject="hos",
            subject_uuid=subject_uuid_for("hos"),
            display_name="Head of Sales",
        )
        db.add(seated)
        await db.flush()
        db.add(
            m.OrgMemberDepartment(
                tenant_id=tenant,
                member_id=seated.id,
                department_id=sales.id,
                seat_role=SEAT_APPROVER,
            )
        )
        db.add(
            m.ApprovalChannelBinding(
                tenant_id=tenant,
                channel=CHANNEL,
                user_id=seated.subject_uuid,
                external_id="chat-hos",
                member_id=seated.id,
            )
        )
        agent = m.Agent(tenant_id=tenant, department_id=sales.id, name="Nora")
        db.add(agent)
        await db.flush()
        incident = m.ApprovalRequest(
            tenant_id=tenant,
            agent_id=agent.id,
            department_id=None,
            action_type="budget_incident",
            status="pending",
            title="Token-Budget überschritten",
            detail="",
        )
        db.add(incident)
        # An ordinary held tool call in ENGINEERING -- a department the Head of
        # Sales holds no seat in and the boss holds no seat in either. Only the row
        # term can reach it.
        engineering = m.Department(tenant_id=tenant, name="Entwicklung")
        db.add(engineering)
        await db.flush()
        ada = m.Agent(tenant_id=tenant, department_id=engineering.id, name="Ada")
        db.add(ada)
        await db.flush()
        held = m.ApprovalRequest(
            tenant_id=tenant,
            agent_id=ada.id,
            department_id=engineering.id,
            action_type="tool_send",
            status="pending",
            title="Produktionszugang",
            detail="",
        )
        db.add(held)
        await db.flush()
        incident_id = incident.id
        held_id = held.id

    async with app_session(tenant) as db:
        with pytest.raises(PermissionError):
            await decision_from(
                db,
                tenant_id=tenant,
                channel_id=CHANNEL,
                external_id="chat-hos",
                approval_id=incident_id,
                verdict="approve",
                mark=await mark_of(db, incident_id),
            )
        # Same flat refusal for the same phone against Engineering's held call:
        # the seat is in Vertrieb and this is not Vertrieb.
        with pytest.raises(PermissionError):
            await decision_from(
                db,
                tenant_id=tenant,
                channel_id=CHANNEL,
                external_id="chat-hos",
                approval_id=held_id,
                verdict="approve",
                mark=await mark_of(db, held_id),
            )

    async with app_session(tenant) as db:
        # The grant IS what carries the boss into a department he has no seat in.
        result = await decision_from(
            db,
            tenant_id=tenant,
            channel_id=CHANNEL,
            external_id="chat-boss",
            approval_id=held_id,
            verdict="approve",
            mark=await mark_of(db, held_id),
        )
        assert result.approval.status == "approved"

    async with app_session(tenant) as db:
        # And it is NOT a management right. The scope admits him to the
        # tenant-wide row -- `may_decide(None)` is true for `all_departments` and
        # for nobody else -- and the effect gate then refuses it, because
        # approving lifts the token cap for the month and no phone carries
        # `budget:manage`. Indistinguishable from every other refusal here on
        # purpose; the bot must not become a directory of which approvals exist.
        with pytest.raises(PermissionError):
            await decision_from(
                db,
                tenant_id=tenant,
                channel_id=CHANNEL,
                external_id="chat-boss",
                approval_id=incident_id,
                verdict="approve",
                mark=await mark_of(db, incident_id),
            )
        still = (
            await db.execute(select(m.ApprovalRequest).where(m.ApprovalRequest.id == incident_id))
        ).scalar_one()
        assert still.status == "pending"
