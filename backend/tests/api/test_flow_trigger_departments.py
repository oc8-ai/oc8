"""A flow's triggers by the flow's owning department (review focus 1, 3, 4).

Adding, changing, rotating and removing a flow's triggers needs tenant-wide
`flow:manage` + `trigger:manage`, or a seat in the flow's department `D`
whose `flow_manage` toggle is on: 404 where the caller does not even see `D`,
403 where they see it but may not manage it. Reading them needs sight of the
flow (`may_view_flow`). A fire re-checks that the trigger's creator still
manages the flow's triggers in `D`; one who lost it pauses the trigger with
`creator_flow_rights_lost`, and the pause notice -- to the creator, the
tenant-wide managers and the toggle holders in `D` -- goes out once.
"""

from __future__ import annotations

import base64
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Any

import pytest
from asgi_lifespan import LifespanManager
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from oc8 import models as m
from oc8.auth import get_identity_provider
from oc8.authz.permissions import SEAT_VIEWER, role_kind
from oc8.authz.scope import subject_uuid_for
from oc8.main import create_app
from tests.conftest import AppSessionFactory
from tests.events.polled import organisation

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("redis_url")]

#: Each person's token role, and the role assigned to them.
_ROLES = {
    "admin": "org_admin",
    # Sees every flow (operator: `flow:view` tenant-wide), manages Vertrieb's.
    "mia": "operator",
    # A plain member: manages Vertrieb's flows, sees no other department.
    "veit": "member",
    # A plain member with a viewer seat in Vertrieb, no toggle.
    "anna": "member",
    # A plain member with the toggle in Einkauf only.
    "eik": "member",
}


@pytest.fixture(autouse=True)
def _kek(monkeypatch: pytest.MonkeyPatch) -> None:
    from oc8 import config

    monkeypatch.setattr(
        config.get_settings(),
        "secret_kek",
        base64.b64encode(bytes(range(32))).decode(),
        raising=False,
    )


@pytest.fixture
async def client() -> AsyncIterator[AsyncClient]:
    app = create_app()
    async with LifespanManager(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
            yield c


@dataclass
class World:
    tenant: uuid.UUID
    vertrieb: uuid.UUID
    einkauf: uuid.UUID
    vera: uuid.UUID
    ede: uuid.UUID
    members: dict[str, uuid.UUID]
    #: "vertrieb", "vertrieb2", "einkauf", "none" (no usable owner).
    flows: dict[str, uuid.UUID]

    def h(self, subject: str) -> dict[str, str]:
        token = get_identity_provider().mint(
            tenant_id=self.tenant, subject=subject, role=_ROLES[subject]
        )
        return {"Authorization": f"Bearer {token}"}


def _spec(name: str, owner: uuid.UUID, agent: uuid.UUID) -> dict[str, Any]:
    return {
        "id": name,
        "version": "1.0.0",
        "trigger": {"event": "deal.opened", "from_department_id": str(owner)},
        "stages": [
            {
                "id": "rate",
                "kind": "agent",
                "agent": {
                    "agent_id": str(agent),
                    "instruction": "Rate it",
                    "result_fields": [{"name": "amount", "type": "number"}],
                },
            }
        ],
    }


async def _world(app_session: AppSessionFactory) -> World:
    from oc8.agents.versioning import publish_version

    tenant = uuid.uuid4()
    await organisation(app_session, tenant)
    async with app_session(tenant) as db:
        departments: dict[str, uuid.UUID] = {}
        for name in ("Vertrieb", "Einkauf"):
            row = m.Department(tenant_id=tenant, name=name)
            db.add(row)
            await db.flush()
            departments[name] = row.id
        vera = m.Agent(
            tenant_id=tenant, department_id=departments["Vertrieb"], name="Vera", status="idle"
        )
        ede = m.Agent(
            tenant_id=tenant, department_id=departments["Einkauf"], name="Ede", status="idle"
        )
        db.add_all([vera, ede])
        await db.flush()
        await publish_version(db, vera, origin="system")
        await publish_version(db, ede, origin="system")
        roles: dict[str, uuid.UUID] = {}
        for role in set(_ROLES.values()):
            row = m.Role(tenant_id=tenant, name=role, builtin=True, kind=role_kind(role))
            db.add(row)
            await db.flush()
            roles[role] = row.id
        members: dict[str, uuid.UUID] = {}
        for subject, role in _ROLES.items():
            member = m.OrgMember(
                tenant_id=tenant,
                subject=subject,
                subject_uuid=subject_uuid_for(subject),
                display_name=subject.title(),
                role_id=roles[role],
            )
            db.add(member)
            await db.flush()
            members[subject] = member.id
        for subject, department, toggle in (
            ("mia", "Vertrieb", True),
            ("mia", "Einkauf", False),
            ("veit", "Vertrieb", True),
            ("anna", "Vertrieb", False),
            ("eik", "Einkauf", True),
        ):
            db.add(
                m.OrgMemberDepartment(
                    tenant_id=tenant,
                    member_id=members[subject],
                    department_id=departments[department],
                    seat_role=SEAT_VIEWER,
                    flow_manage=toggle,
                )
            )
        await db.flush()
        flows: dict[str, uuid.UUID] = {}
        for key, owner, agent in (
            ("vertrieb", departments["Vertrieb"], vera.id),
            ("vertrieb2", departments["Vertrieb"], vera.id),
            ("einkauf", departments["Einkauf"], ede.id),
            ("none", None, vera.id),
        ):
            flow = m.Flow(tenant_id=tenant, name=f"Flow {key}")
            db.add(flow)
            await db.flush()
            version = m.FlowVersion(
                tenant_id=tenant,
                flow_id=flow.id,
                semver="1.0.0",
                spec=_spec(f"flow-{key}", owner or uuid.uuid4(), agent),
                artifact_hash=b"\x00" * 32,
                department_id=owner,
            )
            db.add(version)
            await db.flush()
            flow.current_version_id = version.id
            flows[key] = flow.id
    return World(
        tenant=tenant,
        vertrieb=departments["Vertrieb"],
        einkauf=departments["Einkauf"],
        vera=vera.id,
        ede=ede.id,
        members=members,
        flows=flows,
    )


async def _add(client: AsyncClient, world: World, flow: str, subject: str, **body: Any) -> Any:
    return await client.post(
        f"/api/v1/flows/{world.flows[flow]}/triggers",
        json={"kind": "cron", "cronExpression": "0 7 * * 1-5", **body},
        headers=world.h(subject),
    )


async def _triggers(app_session: AppSessionFactory, world: World) -> list[m.Trigger]:
    async with app_session(world.tenant) as db:
        return list(
            (await db.execute(select(m.Trigger).where(m.Trigger.tenant_id == world.tenant)))
            .scalars()
            .all()
        )


# ------------------------------------------------------------------ CRUD by department


async def test_a_toggle_holder_manages_the_triggers_of_their_departments_flow(
    app_session: AppSessionFactory, client: AsyncClient
) -> None:
    world = await _world(app_session)
    veit = world.h("veit")
    made = await _add(client, world, "vertrieb", "veit")
    assert made.status_code == 201, made.text
    trigger_id = made.json()["id"]
    hook = await _add(client, world, "vertrieb", "veit", kind="webhook", cronExpression=None)
    assert hook.status_code == 201, hook.text
    flow_id = world.flows["vertrieb"]

    listed = await client.get(f"/api/v1/flows/{flow_id}/triggers", headers=veit)
    renamed = await client.patch(
        f"/api/v1/flow-triggers/{trigger_id}", json={"name": "Morgens"}, headers=veit
    )
    rotated = await client.post(
        f"/api/v1/flow-triggers/{hook.json()['id']}/webhook-token", headers=veit
    )
    listeners = await client.get(
        f"/api/v1/flows/{flow_id}/trigger-listeners",
        params={"eventSource": "x", "eventType": "y"},
        headers=veit,
    )
    sources = await client.get("/api/v1/flow-trigger-sources/agents", headers=veit)
    removed = await client.delete(f"/api/v1/flow-triggers/{trigger_id}", headers=veit)

    assert listed.status_code == 200, listed.text
    assert {t["id"] for t in listed.json()} == {trigger_id, hook.json()["id"]}
    assert renamed.status_code == 200 and renamed.json()["name"] == "Morgens"
    assert rotated.status_code == 200 and rotated.json()["webhookUrl"]
    assert listeners.status_code == 200 and listeners.json() == []
    assert sources.status_code == 200, sources.text
    assert removed.status_code == 204, removed.text
    assert [t.id for t in await _triggers(app_session, world)] == [uuid.UUID(hook.json()["id"])]


async def test_the_toggle_holder_is_refused_in_another_department(
    app_session: AppSessionFactory, client: AsyncClient
) -> None:
    """Mia sees Einkauf's flow (tenant-wide `flow:view`): 403. Veit does not:
    404, as if it did not exist. Nothing changes either way."""
    world = await _world(app_session)
    foreign = await _add(client, world, "einkauf", "admin", kind="webhook", cronExpression=None)
    assert foreign.status_code == 201, foreign.text
    tid = foreign.json()["id"]
    flow_id = world.flows["einkauf"]

    for subject, code in (("mia", 403), ("veit", 404)):
        headers = world.h(subject)
        answers = [
            await _add(client, world, "einkauf", subject),
            await client.patch(
                f"/api/v1/flow-triggers/{tid}", json={"enabled": False}, headers=headers
            ),
            await client.post(f"/api/v1/flow-triggers/{tid}/webhook-token", headers=headers),
            await client.delete(f"/api/v1/flow-triggers/{tid}", headers=headers),
            await client.get(
                f"/api/v1/flows/{flow_id}/trigger-listeners",
                params={"eventSource": "x", "eventType": "y"},
                headers=headers,
            ),
        ]
        for answer in answers:
            assert answer.status_code == code, (subject, answer.text)
        if code == 403:
            assert answers[0].json()["detail"]["error"] == "flow_department_forbidden"

    mia_reads = await client.get(f"/api/v1/flows/{flow_id}/triggers", headers=world.h("mia"))
    veit_reads = await client.get(f"/api/v1/flows/{flow_id}/triggers", headers=world.h("veit"))
    assert mia_reads.status_code == 200, mia_reads.text
    assert veit_reads.status_code == 404, veit_reads.text
    [row] = await _triggers(app_session, world)
    assert row.enabled is True and str(row.id) == tid
    assert row.created_by_member_id == world.members["admin"]


async def test_a_seat_without_the_toggle_reads_its_departments_triggers_only(
    app_session: AppSessionFactory, client: AsyncClient
) -> None:
    world = await _world(app_session)
    made = await _add(client, world, "vertrieb", "admin")
    assert made.status_code == 201, made.text
    anna = world.h("anna")
    read = await client.get(f"/api/v1/flows/{world.flows['vertrieb']}/triggers", headers=anna)
    other = await client.get(f"/api/v1/flows/{world.flows['einkauf']}/triggers", headers=anna)
    add = await _add(client, world, "vertrieb", "anna")
    patch = await client.patch(
        f"/api/v1/flow-triggers/{made.json()['id']}", json={"name": "x"}, headers=anna
    )
    sources = await client.get("/api/v1/flow-trigger-sources/agents", headers=anna)
    assert read.status_code == 200 and len(read.json()) == 1
    assert other.status_code == 404, other.text
    for refused in (add, patch, sources):
        assert refused.status_code == 403, refused.text


async def test_a_flow_without_an_owner_is_for_tenant_wide_managers_only(
    app_session: AppSessionFactory, client: AsyncClient
) -> None:
    world = await _world(app_session)
    mia = await _add(client, world, "none", "mia")
    veit = await _add(client, world, "none", "veit")
    admin = await _add(client, world, "none", "admin")
    assert mia.status_code == 403, mia.text
    assert veit.status_code == 404, veit.text
    assert admin.status_code == 201, admin.text


async def test_an_admin_manages_every_flows_triggers_as_before(
    app_session: AppSessionFactory, client: AsyncClient
) -> None:
    world = await _world(app_session)
    admin = world.h("admin")
    for key in ("vertrieb", "einkauf", "none"):
        made = await _add(client, world, key, "admin")
        assert made.status_code == 201, made.text
        listed = await client.get(f"/api/v1/flows/{world.flows[key]}/triggers", headers=admin)
        assert listed.status_code == 200 and len(listed.json()) == 1
        patched = await client.patch(
            f"/api/v1/flow-triggers/{made.json()['id']}", json={"enabled": False}, headers=admin
        )
        assert patched.status_code == 200 and patched.json()["status"] == "off"
        removed = await client.delete(f"/api/v1/flow-triggers/{made.json()['id']}", headers=admin)
        assert removed.status_code == 204, removed.text


# ------------------------------------------------------------------ the fire re-checks (focus 3)


async def _fire(app_session: AppSessionFactory, world: World, trigger_id: str, key: str) -> Any:
    from oc8.collab.flow_triggers import start_flow_from_trigger

    async with app_session(world.tenant) as db:
        row = await db.get(m.Trigger, uuid.UUID(trigger_id))
        assert row is not None
        return await start_flow_from_trigger(db, row, {}, key)


async def _set_toggle(
    app_session: AppSessionFactory, world: World, subject: str, department: uuid.UUID, on: bool
) -> None:
    async with app_session(world.tenant) as db:
        seat = await db.scalar(
            select(m.OrgMemberDepartment).where(
                m.OrgMemberDepartment.member_id == world.members[subject],
                m.OrgMemberDepartment.department_id == department,
            )
        )
        assert seat is not None
        seat.flow_manage = on


async def _told(app_session: AppSessionFactory, world: World, trigger_id: str) -> list[uuid.UUID]:
    async with app_session(world.tenant) as db:
        return list(
            (
                await db.execute(
                    select(m.MemberNotification.member_id).where(
                        m.MemberNotification.kind == "trigger.paused",
                        m.MemberNotification.subject_id == uuid.UUID(trigger_id),
                    )
                )
            ).scalars()
        )


async def test_a_creator_who_loses_the_toggle_pauses_the_trigger_and_is_told_once(
    app_session: AppSessionFactory, client: AsyncClient
) -> None:
    from oc8.collab.flow_triggers import (
        CREATOR_FLOW_RIGHTS_LOST,
        TRIGGER_DISABLED,
        Skip,
        pause_why,
        start_refusal,
    )
    from oc8.triggers.service import flow_trigger_on_refusal

    world = await _world(app_session)
    made = await _add(client, world, "vertrieb", "mia")
    assert made.status_code == 201, made.text
    tid = made.json()["id"]

    started = await _fire(app_session, world, tid, "k1")
    assert isinstance(started, m.FlowRun), started

    await _set_toggle(app_session, world, "mia", world.vertrieb, False)
    paused = await _fire(app_session, world, tid, "k2")
    again = await _fire(app_session, world, tid, "k3")

    assert paused == Skip(CREATOR_FLOW_RIGHTS_LOST)
    assert again == Skip(TRIGGER_DISABLED)
    [row] = await _triggers(app_session, world)
    assert row.enabled is False and row.last_skip_reason == CREATOR_FLOW_RIGHTS_LOST
    told = await _told(app_session, world, tid)
    # Once each: the creator, the tenant-wide manager and the other toggle
    # holder in Vertrieb -- not the viewer, not Einkauf's toggle holder.
    assert sorted(told) == sorted(
        [world.members["mia"], world.members["admin"], world.members["veit"]]
    )

    # Switching it back on judges it as a fire would.
    async with app_session(world.tenant) as db:
        trigger = await db.get(m.Trigger, uuid.UUID(tid))
        assert trigger is not None
        assert await start_refusal(db, trigger) == CREATOR_FLOW_RIGHTS_LOST
        assert await flow_trigger_on_refusal(db, trigger) == pause_why(CREATOR_FLOW_RIGHTS_LOST)
    listed = await client.get(
        f"/api/v1/flows/{world.flows['vertrieb']}/triggers", headers=world.h("admin")
    )
    [shown] = listed.json()
    assert shown["status"] == "paused" and shown["lastSkipReason"] == CREATOR_FLOW_RIGHTS_LOST


async def test_a_creator_whose_flow_moved_out_of_their_department_pauses_it(
    app_session: AppSessionFactory, client: AsyncClient
) -> None:
    """The fire judges the flow's department NOW: published into Einkauf,
    Veit's trigger no longer starts it as him."""
    from oc8.collab.flow_triggers import CREATOR_FLOW_RIGHTS_LOST, Skip

    world = await _world(app_session)
    made = await _add(client, world, "vertrieb", "veit")
    assert made.status_code == 201, made.text
    async with app_session(world.tenant) as db:
        flow = await db.get(m.Flow, world.flows["vertrieb"])
        assert flow is not None
        version = m.FlowVersion(
            tenant_id=world.tenant,
            flow_id=flow.id,
            semver="1.0.1",
            spec=_spec("flow-vertrieb", world.einkauf, world.ede),
            artifact_hash=b"\x01" * 32,
            department_id=world.einkauf,
        )
        db.add(version)
        await db.flush()
        flow.current_version_id = version.id
    assert await _fire(app_session, world, made.json()["id"], "k1") == Skip(
        CREATOR_FLOW_RIGHTS_LOST
    )


async def test_the_pause_notice_goes_to_the_toggle_holders_of_the_flows_department(
    app_session: AppSessionFactory,
) -> None:
    """Tenant-wide managers and live `flow_manage` seats in `D`; not a
    revoked seat, a removed member, a viewer, or a toggle elsewhere."""
    import datetime as dt

    from oc8.collab.flow_triggers import flow_managers

    world = await _world(app_session)
    async with app_session(world.tenant) as db:
        gone = m.OrgMember(
            tenant_id=world.tenant,
            subject="gone",
            subject_uuid=subject_uuid_for("gone"),
            deleted_at=dt.datetime.now(dt.UTC),
        )
        revoked = m.OrgMember(
            tenant_id=world.tenant, subject="rev", subject_uuid=subject_uuid_for("rev")
        )
        db.add_all([gone, revoked])
        await db.flush()
        for member, revoked_at in ((gone, None), (revoked, dt.datetime.now(dt.UTC))):
            db.add(
                m.OrgMemberDepartment(
                    tenant_id=world.tenant,
                    member_id=member.id,
                    department_id=world.vertrieb,
                    seat_role=SEAT_VIEWER,
                    flow_manage=True,
                    revoked_at=revoked_at,
                )
            )
        await db.flush()
        vertrieb = await flow_managers(db, world.tenant, world.vertrieb)
        einkauf = await flow_managers(db, world.tenant, world.einkauf)
        nobody = await flow_managers(db, world.tenant, None)
    admin, mia, veit, eik = (world.members[s] for s in ("admin", "mia", "veit", "eik"))
    assert sorted(vertrieb) == sorted([admin, mia, veit])
    assert sorted(einkauf) == sorted([admin, eik])
    assert nobody == [admin]


# ------------------------------------------------------------------ switching on, taking over


async def test_switching_on_or_taking_over_judges_the_new_creators_rights(
    app_session: AppSessionFactory, client: AsyncClient
) -> None:
    """For a creator who does not manage `D`'s flows, switching a trigger on
    (or saving one as theirs, as a take-over does) is refused -- with the
    fire's reason; with the toggle back, it switches on again."""
    from oc8.collab.flow_triggers import CREATOR_FLOW_RIGHTS_LOST, pause_why
    from oc8.triggers.service import (
        InvalidTriggerConfig,
        create_flow_trigger,
        update_flow_trigger,
    )

    world = await _world(app_session)
    made = await _add(client, world, "vertrieb", "mia")
    assert made.status_code == 201, made.text
    tid = made.json()["id"]
    await _set_toggle(app_session, world, "mia", world.vertrieb, False)
    assert (await _fire(app_session, world, tid, "k1")).reason == CREATOR_FLOW_RIGHTS_LOST

    # Mia herself no longer reaches it at the door.
    mine = await client.patch(
        f"/api/v1/flow-triggers/{tid}", json={"enabled": True}, headers=world.h("mia")
    )
    assert mine.status_code == 403, mine.text

    # Switched on as it stands: the creator is judged as a fire would.
    async with app_session(world.tenant) as db:
        row = await db.get(m.Trigger, uuid.UUID(tid))
        assert row is not None
        with pytest.raises(InvalidTriggerConfig) as refused:
            await update_flow_trigger(db, row, enabled=True)
        assert str(refused.value) == pause_why(CREATOR_FLOW_RIGHTS_LOST)
        await db.rollback()

    # Saved as somebody who does not manage the flow's department: refused.
    async with app_session(world.tenant) as db:
        with pytest.raises(InvalidTriggerConfig):
            await create_flow_trigger(
                db,
                tenant_id=world.tenant,
                flow_id=world.flows["einkauf"],
                kind="cron",
                created_by_member_id=world.members["veit"],
                cron_expression="0 7 * * 1-5",
            )
        await db.rollback()

    # With the toggle back, Mia switches it on again.
    await _set_toggle(app_session, world, "mia", world.vertrieb, True)
    back = await client.patch(
        f"/api/v1/flow-triggers/{tid}", json={"enabled": True}, headers=world.h("mia")
    )
    assert back.status_code == 200, back.text
    assert back.json()["status"] == "active"


# ------------------------------------------------------------------ paused at once


async def _enabled(app_session: AppSessionFactory, world: World) -> dict[uuid.UUID, m.Trigger]:
    return {t.id: t for t in await _triggers(app_session, world) if t.enabled}


async def test_switching_the_toggle_off_pauses_the_members_triggers_at_once(
    app_session: AppSessionFactory, client: AsyncClient
) -> None:
    """Through the members route: Mia's trigger on Vertrieb's flow pauses in
    the same request, told once; Veit's stays on."""
    from oc8.collab.flow_triggers import CREATOR_FLOW_RIGHTS_LOST

    world = await _world(app_session)
    mine = (await _add(client, world, "vertrieb", "mia")).json()["id"]
    veits = (await _add(client, world, "vertrieb", "veit")).json()["id"]
    off = await client.put(
        f"/api/v1/members/{world.members['mia']}/departments/{world.vertrieb}",
        json={"seatRole": SEAT_VIEWER, "flowManage": False},
        headers=world.h("admin"),
    )
    assert off.status_code in (200, 201), off.text
    rows = {str(t.id): t for t in await _triggers(app_session, world)}
    assert rows[mine].enabled is False
    assert rows[mine].last_skip_reason == CREATOR_FLOW_RIGHTS_LOST
    assert rows[veits].enabled is True
    assert sorted(await _told(app_session, world, mine)) == sorted(
        [world.members["mia"], world.members["admin"], world.members["veit"]]
    )
    assert await _told(app_session, world, veits) == []
    # Its next fire finds it off: nobody is told again.
    from oc8.collab.flow_triggers import TRIGGER_DISABLED, Skip

    assert await _fire(app_session, world, mine, "k") == Skip(TRIGGER_DISABLED)
    assert len(await _told(app_session, world, mine)) == 3


async def test_revoking_the_seat_or_removing_the_member_pauses_at_once(
    app_session: AppSessionFactory, client: AsyncClient
) -> None:
    from oc8.collab.flow_triggers import CREATOR_FLOW_RIGHTS_LOST, CREATOR_GONE

    world = await _world(app_session)
    mine = (await _add(client, world, "vertrieb", "mia")).json()["id"]
    veits = (await _add(client, world, "vertrieb", "veit")).json()["id"]
    revoked = await client.delete(
        f"/api/v1/members/{world.members['mia']}/departments/{world.vertrieb}",
        headers=world.h("admin"),
    )
    assert revoked.status_code in (200, 204), revoked.text
    removed = await client.delete(
        f"/api/v1/members/{world.members['veit']}", headers=world.h("admin")
    )
    assert removed.status_code in (200, 204), removed.text
    rows = {str(t.id): t for t in await _triggers(app_session, world)}
    assert (rows[mine].enabled, rows[mine].last_skip_reason) == (
        False,
        CREATOR_FLOW_RIGHTS_LOST,
    )
    assert (rows[veits].enabled, rows[veits].last_skip_reason) == (False, CREATOR_GONE)
    # The one who left is not told.
    assert world.members["veit"] not in await _told(app_session, world, veits)
    assert world.members["admin"] in await _told(app_session, world, veits)


async def test_a_role_that_no_longer_manages_flows_pauses_at_once(
    app_session: AppSessionFactory, client: AsyncClient
) -> None:
    """An admin's trigger on Einkauf's flow -- where they hold no seat --
    pauses when their role becomes operator."""
    from oc8.collab.flow_triggers import CREATOR_FLOW_RIGHTS_LOST
    from oc8.roles.service import assign_role

    world = await _world(app_session)
    made = (await _add(client, world, "einkauf", "admin")).json()["id"]
    async with app_session(world.tenant) as db:
        member = await db.get(m.OrgMember, world.members["admin"])
        operator = await db.scalar(
            select(m.Role).where(m.Role.tenant_id == world.tenant, m.Role.name == "operator")
        )
        assert member is not None and operator is not None
        await assign_role(db, member=member, role=operator, caller_subject="someone-else")
    [row] = await _triggers(app_session, world)
    assert str(row.id) == made
    assert (row.enabled, row.last_skip_reason) == (False, CREATOR_FLOW_RIGHTS_LOST)


async def test_moving_a_flow_to_another_department_pauses_what_its_creators_cannot_manage(
    app_session: AppSessionFactory, client: AsyncClient
) -> None:
    """Republished into Einkauf: Veit's trigger pauses at once, the admin's
    stays on. Republished without a move, nothing pauses."""
    from oc8.collab.flow_triggers import CREATOR_FLOW_RIGHTS_LOST

    world = await _world(app_session)
    veits = (await _add(client, world, "vertrieb", "veit")).json()["id"]
    admins = (await _add(client, world, "vertrieb", "admin")).json()["id"]
    flow_id = str(world.flows["vertrieb"])
    same = await client.post(
        "/api/v1/flows",
        json={
            "flowId": flow_id,
            "spec": {**_spec("flow-vertrieb", world.vertrieb, world.vera), "version": "1.0.1"},
        },
        headers=world.h("admin"),
    )
    assert same.status_code == 201, same.text
    assert set(await _enabled(app_session, world)) == {uuid.UUID(veits), uuid.UUID(admins)}

    moved = await client.post(
        "/api/v1/flows",
        json={
            "flowId": flow_id,
            "spec": {**_spec("flow-vertrieb", world.einkauf, world.ede), "version": "1.0.2"},
        },
        headers=world.h("admin"),
    )
    assert moved.status_code == 201, moved.text
    rows = {str(t.id): t for t in await _triggers(app_session, world)}
    assert (rows[veits].enabled, rows[veits].last_skip_reason) == (
        False,
        CREATOR_FLOW_RIGHTS_LOST,
    )
    assert rows[admins].enabled is True
    assert world.members["veit"] in await _told(app_session, world, veits)


# ------------------------------------------------------------------ names and sources


def _finished_on(world: World, source: str) -> dict[str, Any]:
    return {
        "kind": "event",
        "cronExpression": None,
        "eventSource": "core",
        "eventType": "flow_run.finished",
        "eventConfig": {"source_flow_id": str(world.flows[source])},
    }


async def test_a_seat_listens_to_the_flows_of_its_own_department_only(
    app_session: AppSessionFactory, client: AsyncClient
) -> None:
    """The creator must see the source flow's runs (`may_view_flow`): Veit
    sees Vertrieb's, not Einkauf's."""
    world = await _world(app_session)
    own = await _add(client, world, "vertrieb", "veit", **_finished_on(world, "vertrieb2"))
    foreign = await _add(client, world, "vertrieb", "veit", **_finished_on(world, "einkauf"))
    assert own.status_code == 201, own.text
    assert own.json()["source"]["name"] == "Flow vertrieb2"
    assert foreign.status_code == 422, foreign.text


async def test_source_and_listener_names_follow_the_readers_sight(
    app_session: AppSessionFactory, client: AsyncClient
) -> None:
    world = await _world(app_session)
    for source in ("vertrieb2", "einkauf"):
        made = await _add(client, world, "vertrieb", "admin", **_finished_on(world, source))
        assert made.status_code == 201, made.text
    async with app_session(world.tenant) as db:
        for agent in (world.vera, world.ede):
            db.add(
                m.Trigger(
                    tenant_id=world.tenant,
                    flow_id=world.flows["vertrieb"],
                    kind="event",
                    created_by_member_id=world.members["admin"],
                    enabled=False,
                    agent_id=agent,
                    event_source="acme",
                    event_type=f"deal.{agent}",
                    event_config={},
                )
            )

    async def names(subject: str) -> dict[str, str | None]:
        listed = await client.get(
            f"/api/v1/flows/{world.flows['vertrieb']}/triggers", headers=world.h(subject)
        )
        assert listed.status_code == 200, listed.text
        out: dict[str, str | None] = {}
        for t in listed.json():
            if t["source"] is not None:
                out[t["source"]["id"]] = t["source"]["name"]
            else:
                out[t["listeningAgentId"]] = t["listeningAgentName"]
        return out

    veit = await names("veit")
    assert veit[str(world.flows["vertrieb2"])] == "Flow vertrieb2"
    assert veit[str(world.flows["einkauf"])] is None
    assert veit[str(world.vera)] == "Vera"
    assert veit[str(world.ede)] is None
    admin = await names("admin")
    assert admin[str(world.flows["einkauf"])] == "Flow einkauf"
    assert admin[str(world.ede)] == "Ede"


async def test_a_runs_finished_event_shows_only_to_who_sees_its_source(
    app_session: AppSessionFactory, client: AsyncClient
) -> None:
    """A Vertrieb run started when Ede (Einkauf) finished carries Ede's answer
    as its event. Anna sees the run (a seat in Vertrieb) but not Ede's runs:
    she reads the event's type and source kind only, and none of the fields
    mapped from it. The admin, who sees Ede's runs, reads it whole."""
    world = await _world(app_session)
    async with app_session(world.tenant) as db:
        trigger = m.Trigger(
            tenant_id=world.tenant,
            flow_id=world.flows["vertrieb"],
            kind="event",
            created_by_member_id=world.members["admin"],
            event_source="core",
            event_type="agent_run.finished",
            event_config={"source_agent_id": str(world.ede)},
        )
        db.add(trigger)
        await db.flush()
        flow = await db.get(m.Flow, world.flows["vertrieb"])
        assert flow is not None
        run = m.FlowRun(
            tenant_id=world.tenant,
            flow_version_id=flow.current_version_id,
            status="completed",
            started_by_trigger_id=trigger.id,
            context={
                "event": {"agent_id": str(world.ede), "state": "completed", "text": "Preis 4711"},
                "angebot": "Preis 4711",
                "kunde": "Acme",
                "__event_fields": ["angebot"],
            },
        )
        db.add(run)
        await db.flush()
        run_id = run.id

    async def read(subject: str) -> dict[str, Any]:
        got = await client.get(f"/api/v1/flow-runs/{run_id}", headers=world.h(subject))
        assert got.status_code == 200, got.text
        listed = await client.get("/api/v1/flow-runs", headers=world.h(subject))
        assert listed.status_code == 200, listed.text
        assert "4711" not in listed.text or subject == "admin", listed.text
        context: dict[str, Any] = got.json()["context"]
        return context

    anna = await read("anna")
    assert "4711" not in str(anna), anna
    assert anna["event"] == {"type": "agent_run.finished", "source": "agent"}, anna
    assert "angebot" not in anna
    assert anna["kunde"] == "Acme"
    admin = await read("admin")
    assert admin["event"]["text"] == "Preis 4711"
    assert admin["angebot"] == "Preis 4711"


# ------------------------------------------------------------------ the Starts form's catalogue


async def _capa_listener(app_session: AppSessionFactory, world: World) -> Any:
    """A polled capa with a setting whose choices come from the connection,
    and Vera fixed to its login: the Vertrieb flow listens through her."""
    from tests.events.polled import polled_setup

    polled = await polled_setup(
        app_session,
        tenant=world.tenant,
        config=[{"key": "folder", "label": "Folder", "kind": "select", "options_from": "f"}],
    )
    async with app_session(world.tenant) as db:
        db.add(
            m.AgentToolAccess(
                tenant_id=world.tenant,
                agent_id=world.vera,
                tool_key=polled.tool_key,
                mode="fixed",
                credential_id=polled.credential_id,
            )
        )
    return polled


async def test_the_starts_form_reads_events_and_choices_for_a_toggle_holder(
    app_session: AppSessionFactory, client: AsyncClient
) -> None:
    """Veit holds no `trigger:view` or `trigger:manage`: `/trigger-events`
    and the agent's options route still refuse him, the flow's own routes
    answer him for Vertrieb's flow -- and refuse him for Einkauf's."""
    from oc8.triggers import options
    from tests.events.polled import EVENT_TYPE

    world = await _world(app_session)
    polled = await _capa_listener(app_session, world)
    options.clear_cache()

    async def folders(_login: dict[str, str]) -> list[dict[str, str]]:
        return [{"value": "INBOX", "label": "Inbox"}]

    options.register_option_source(polled.source, "f", folders)
    veit = world.h("veit")
    vertrieb, einkauf = world.flows["vertrieb"], world.flows["einkauf"]
    tail = f"{polled.source}/{EVENT_TYPE}/options/folder"

    events = await client.get(f"/api/v1/flows/{vertrieb}/trigger-events", headers=veit)
    choices = await client.get(
        f"/api/v1/flows/{vertrieb}/trigger-listeners/{world.vera}/trigger-events/{tail}",
        headers=veit,
    )
    assert events.status_code == 200, events.text
    assert {(e["source"], e["type"]) for e in events.json()} >= {(polled.source, EVENT_TYPE)}
    assert choices.status_code == 200, choices.text
    assert choices.json()["options"] == [{"value": "INBOX", "label": "Inbox"}]

    # Unchanged for an agent's triggers.
    assert (await client.get("/api/v1/trigger-events", headers=veit)).status_code == 403
    agent_route = await client.get(
        f"/api/v1/agents/{world.vera}/trigger-events/{tail}", headers=veit
    )
    assert agent_route.status_code == 403, agent_route.text

    # Not through an agent the flow does not run, nor for another department.
    not_in_flow = await client.get(
        f"/api/v1/flows/{vertrieb}/trigger-listeners/{world.ede}/trigger-events/{tail}",
        headers=veit,
    )
    assert not_in_flow.status_code == 404, not_in_flow.text
    for path in (
        f"/api/v1/flows/{einkauf}/trigger-events",
        f"/api/v1/flows/{einkauf}/trigger-listeners/{world.ede}/trigger-events/{tail}",
    ):
        assert (await client.get(path, headers=veit)).status_code == 404, path
        assert (await client.get(path, headers=world.h("mia"))).status_code == 403, path
    # A seat without the toggle: the door.
    anna = await client.get(f"/api/v1/flows/{vertrieb}/trigger-events", headers=world.h("anna"))
    assert anna.status_code == 403, anna.text
    # The admin, as before.
    admin = await client.get(f"/api/v1/flows/{einkauf}/trigger-events", headers=world.h("admin"))
    assert admin.status_code == 200, admin.text


# ------------------------------------------------------------------ a finished run's own department


async def test_a_moved_flows_older_run_never_reaches_a_creator_who_cannot_see_it(
    app_session: AppSessionFactory, client: AsyncClient
) -> None:
    """Einkauf's flow moves to Vertrieb. Veit (Vertrieb only) listens to it
    now; a run of its Einkauf version that finishes is skipped for him --
    `source_not_visible`, the trigger stays on -- while a run of its Vertrieb
    version starts his flow."""
    from oc8.authz.permissions import RUN_START
    from oc8.collab.flow_finished import fire_finished, flow_run_finished
    from oc8.collab.flow_triggers import SOURCE_NOT_VISIBLE, Skip

    world = await _world(app_session)
    source = world.flows["einkauf"]
    async with app_session(world.tenant) as db:
        # Veit may start Vertrieb's agents, so a fire he sees runs.
        role = m.Role(tenant_id=world.tenant, name="starter", kind="human")
        db.add(role)
        await db.flush()
        db.add(m.RolePermission(tenant_id=world.tenant, role_id=role.id, permission=RUN_START))
        veit = await db.get(m.OrgMember, world.members["veit"])
        assert veit is not None
        veit.role_id = role.id
        flow = await db.get(m.Flow, source)
        assert flow is not None
        old_version = flow.current_version_id
        assert old_version is not None
        moved = m.FlowVersion(
            tenant_id=world.tenant,
            flow_id=source,
            semver="1.0.1",
            spec=_spec("flow-einkauf", world.vertrieb, world.vera),
            artifact_hash=b"\x01" * 32,
            department_id=world.vertrieb,
        )
        db.add(moved)
        await db.flush()
        flow.current_version_id = moved.id
        runs = {}
        for key, version_id in (("old", old_version), ("new", moved.id)):
            run = m.FlowRun(
                tenant_id=world.tenant,
                flow_version_id=version_id,
                status="completed",
                context={"preis": f"secret-{key}"},
            )
            db.add(run)
            await db.flush()
            runs[key] = run.id

    made = await _add(client, world, "vertrieb2", "veit", **_finished_on(world, "einkauf"))
    assert made.status_code == 201, made.text
    tid = uuid.UUID(made.json()["id"])

    async def fire(key: str) -> Any:
        async with app_session(world.tenant) as db:
            run = await db.get(m.FlowRun, runs[key])
            assert run is not None
            finished = await flow_run_finished(db, run)
            assert finished is not None
            return await fire_finished(db, tid, finished)

    assert await fire("old") == Skip(SOURCE_NOT_VISIBLE)
    [row] = [t for t in await _triggers(app_session, world) if t.id == tid]
    assert row.enabled is True
    started = await fire("new")
    assert isinstance(started, m.FlowRun), started
    assert started.context["event"]["context"] == {"preis": "secret-new"}
    async with app_session(world.tenant) as db:
        leaked = await db.scalar(
            select(m.FlowRun.id).where(
                m.FlowRun.started_by_trigger_id == tid,
                m.FlowRun.context["event"]["context"]["preis"].astext == "secret-old",
            )
        )
    assert leaked is None


# ------------------------------------------------------------------ another department's login


async def test_a_seat_never_listens_through_another_departments_agent(
    app_session: AppSessionFactory, client: AsyncClient
) -> None:
    """A Vertrieb flow whose second stage runs Ede (Einkauf), fixed to the
    capa's login. Veit (Vertrieb toggle) is offered neither as a listener,
    reads no choices through Ede, and saves no trigger on him; the admin
    does all three."""
    from oc8.triggers import options
    from tests.events.polled import EVENT_TYPE, FakePoller, polled_setup, register

    world = await _world(app_session)
    polled = await polled_setup(
        app_session,
        tenant=world.tenant,
        config=[{"key": "folder", "label": "Folder", "kind": "select", "options_from": "f"}],
    )
    async with app_session(world.tenant) as db:
        db.add(
            m.AgentToolAccess(
                tenant_id=world.tenant,
                agent_id=world.ede,
                tool_key=polled.tool_key,
                mode="fixed",
                credential_id=polled.credential_id,
            )
        )
        flow = await db.get(m.Flow, world.flows["vertrieb"])
        assert flow is not None
        spec = _spec("flow-vertrieb", world.vertrieb, world.vera)
        spec["version"] = "1.0.1"
        spec["stages"].append({**spec["stages"][0], "id": "buy"})
        spec["stages"][1]["agent"] = {**spec["stages"][0]["agent"], "agent_id": str(world.ede)}
        version = m.FlowVersion(
            tenant_id=world.tenant,
            flow_id=flow.id,
            semver="1.0.1",
            spec=spec,
            artifact_hash=b"\x01" * 32,
            department_id=world.vertrieb,
        )
        db.add(version)
        await db.flush()
        flow.current_version_id = version.id
    options.clear_cache()

    async def folders(_login: dict[str, str]) -> list[dict[str, str]]:
        return [{"value": "INBOX"}]

    options.register_option_source(polled.source, "f", folders)
    register(polled, FakePoller(lambda *_a: (_ for _ in ()).throw(AssertionError("no poll"))))
    flow_id = world.flows["vertrieb"]
    params = {"eventSource": polled.source, "eventType": EVENT_TYPE}
    choices = (
        f"/api/v1/flows/{flow_id}/trigger-listeners/{world.ede}/trigger-events/"
        f"{polled.source}/{EVENT_TYPE}/options/folder"
    )
    body = {
        "kind": "event",
        "cronExpression": None,
        "eventSource": polled.source,
        "eventType": EVENT_TYPE,
        "agentId": str(world.ede),
    }

    for subject, listed, read, saved in (("veit", [], 404, 422), ("admin", ["Ede"], 200, 201)):
        headers = world.h(subject)
        listeners = await client.get(
            f"/api/v1/flows/{flow_id}/trigger-listeners", params=params, headers=headers
        )
        assert listeners.status_code == 200, listeners.text
        assert [a["name"] for a in listeners.json()] == listed, subject
        assert (await client.get(choices, headers=headers)).status_code == read, subject
        made = await _add(client, world, "vertrieb", subject, **body)
        assert made.status_code == saved, (subject, made.text)
        if saved == 422:
            assert "cannot see" in made.json()["detail"]

    # The admin's trigger: Veit may switch it off, never on again as his.
    tid = made.json()["id"]
    veit = world.h("veit")
    off = await client.patch(f"/api/v1/flow-triggers/{tid}", json={"enabled": False}, headers=veit)
    assert off.status_code == 200, off.text
    on = await client.patch(f"/api/v1/flow-triggers/{tid}", json={"enabled": True}, headers=veit)
    assert on.status_code == 422, on.text


async def test_a_failing_pause_never_fails_the_seat_change(
    app_session: AppSessionFactory, client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The proactive pause breaks: switching Mia's toggle off still succeeds,
    her trigger is left on, and its next fire pauses it (the backstop)."""
    from oc8.collab import flow_triggers
    from oc8.collab.flow_triggers import CREATOR_FLOW_RIGHTS_LOST, Skip

    world = await _world(app_session)
    mine = (await _add(client, world, "vertrieb", "mia")).json()["id"]

    async def broken(*_a: Any, **_k: Any) -> list[uuid.UUID]:
        raise RuntimeError("the pause broke")

    monkeypatch.setattr(flow_triggers, "_pause_unmanaged", broken)
    off = await client.put(
        f"/api/v1/members/{world.members['mia']}/departments/{world.vertrieb}",
        json={"seatRole": SEAT_VIEWER, "flowManage": False},
        headers=world.h("admin"),
    )
    assert off.status_code in (200, 201), off.text
    async with app_session(world.tenant) as db:
        seat = await db.scalar(
            select(m.OrgMemberDepartment).where(
                m.OrgMemberDepartment.member_id == world.members["mia"],
                m.OrgMemberDepartment.department_id == world.vertrieb,
                m.OrgMemberDepartment.revoked_at.is_(None),
            )
        )
        assert seat is not None and seat.flow_manage is False
    [row] = await _triggers(app_session, world)
    assert row.enabled is True
    assert await _fire(app_session, world, mine, "k") == Skip(CREATOR_FLOW_RIGHTS_LOST)


async def test_flow_managers_agrees_with_each_members_authority(
    app_session: AppSessionFactory,
) -> None:
    """The tenant-wide part, resolved in SQL, names exactly the members whose
    `authority_for_member` (on their last token role) holds `flow:manage`."""
    import datetime as dt

    from oc8.authz.authority import authority_for_member
    from oc8.collab.flow_triggers import flow_managers

    world = await _world(app_session)
    async with app_session(world.tenant) as db:
        roles = {
            r.name: r
            for r in (
                await db.execute(select(m.Role).where(m.Role.tenant_id == world.tenant))
            ).scalars()
        }
        custom = m.Role(tenant_id=world.tenant, name="Eigene", kind="human")
        gone = m.Role(
            tenant_id=world.tenant,
            name="dept_manager",
            builtin=True,
            kind="human",
            deleted_at=dt.datetime.now(dt.UTC),
        )
        db.add_all([custom, gone])
        await db.flush()
        db.add(
            m.RolePermission(tenant_id=world.tenant, role_id=custom.id, permission="flow:manage")
        )
        for subject, role_id, token in (
            ("t-admin", None, "org_admin"),
            ("t-manager", None, "dept_manager"),
            ("t-operator", None, "operator"),
            ("custom", custom.id, "org_admin"),
            ("deleted-role", gone.id, None),
            ("assigned-operator", roles["operator"].id, "org_admin"),
        ):
            db.add(
                m.OrgMember(
                    tenant_id=world.tenant,
                    subject=subject,
                    subject_uuid=subject_uuid_for(subject),
                    role_id=role_id,
                    last_token_role=token,
                )
            )
        await db.flush()
        found = await flow_managers(db, world.tenant, None)
        members = (
            await db.execute(
                select(m.OrgMember).where(
                    m.OrgMember.tenant_id == world.tenant, m.OrgMember.deleted_at.is_(None)
                )
            )
        ).scalars()
        expected = []
        for member in list(members):
            authority = await authority_for_member(db, member, token_role=member.last_token_role)
            if "flow:manage" in authority.tenant_wide:
                expected.append(member.id)
        by_id = {
            row.id: row.subject
            for row in (
                await db.execute(select(m.OrgMember).where(m.OrgMember.id.in_(found)))
            ).scalars()
        }
    assert sorted(found) == sorted(expected)
    assert sorted(by_id.values()) == ["admin", "t-admin", "t-manager"]
