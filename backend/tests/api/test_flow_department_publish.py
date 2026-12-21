"""Publishing a flow is department-scoped (review focus 1 and 5).

A flow's owning department `D` is its spec's `trigger.from_department_id`.
Publish refuses a `D` that is missing, archived, personal or another
tenant's; it admits a tenant-wide `flow:manage` holder anywhere and a seat
with the `flow_manage` toggle in `D` only; a republish that moves `D` needs
the right in the old `D` too. A flow without a usable `D` is tenant-wide only.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from typing import Any

import pytest
from asgi_lifespan import LifespanManager
from httpx import ASGITransport, AsyncClient

from oc8 import models as m
from oc8.auth import get_identity_provider
from oc8.authz.permissions import SEAT_VIEWER
from oc8.authz.scope import subject_uuid_for
from oc8.collab.handoff import create_handoff_type
from oc8.main import create_app
from tests.conftest import AppSessionFactory

pytestmark = pytest.mark.asyncio


def _headers(tenant: uuid.UUID, subject: str, role: str) -> dict[str, str]:
    token = get_identity_provider().mint(tenant_id=tenant, subject=subject, role=role)
    return {"Authorization": f"Bearer {token}"}


def _admin(tenant: uuid.UUID) -> dict[str, str]:
    return _headers(tenant, "die-admin", "org_admin")


def _anna(tenant: uuid.UUID) -> dict[str, str]:
    return _headers(tenant, "anna", "member")


@pytest.fixture
async def client() -> AsyncIterator[AsyncClient]:
    app = create_app()
    async with LifespanManager(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
            yield c


class World:
    def __init__(self, tenant: uuid.UUID, handoff: str, departments: dict[str, uuid.UUID]):
        self.tenant = tenant
        self.handoff = handoff
        self.dept = departments

    def spec(self, owner: uuid.UUID | str, *, name: str = "angebote", version: str = "1.0.0"):
        return {
            "id": name,
            "version": version,
            "trigger": {"event": "x.happened", "from_department_id": str(owner)},
            "stages": [
                {
                    "id": "kickoff",
                    "handoff": {"type": self.handoff, "to_department_id": str(uuid.uuid4())},
                }
            ],
        }


async def _world(
    app_session: AppSessionFactory, seats: dict[str, dict[str, Any]] | None = None
) -> World:
    """Vertrieb and Einkauf, an archived and a personal department, and Anna
    (a plain `member` token) seated as `seats` says."""
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        handoff = f"ht.{uuid.uuid4().hex[:8]}"
        await create_handoff_type(
            db, tenant_id=tenant, name=handoff, payload_schema={"type": "object"}
        )
        anna = m.OrgMember(tenant_id=tenant, subject="anna", subject_uuid=subject_uuid_for("anna"))
        db.add(anna)
        await db.flush()
        departments: dict[str, uuid.UUID] = {}
        for name in ("Vertrieb", "Einkauf", "Alt"):
            row = m.Department(tenant_id=tenant, name=name)
            db.add(row)
            await db.flush()
            departments[name] = row.id
        archived = await db.get(m.Department, departments["Alt"])
        assert archived is not None
        archived.deleted_at = archived.created_at
        personal = m.Department(
            tenant_id=tenant,
            name="Annas Bereich",
            kind="personal",
            owner_member_id=anna.id,
            frame={"closed": True},
        )
        db.add(personal)
        await db.flush()
        departments["Personal"] = personal.id
        for name, seat in (seats or {}).items():
            db.add(
                m.OrgMemberDepartment(
                    tenant_id=tenant,
                    member_id=anna.id,
                    department_id=departments[name],
                    seat_role=SEAT_VIEWER,
                    flow_manage=seat.get("flow_manage", False),
                )
            )
        await db.flush()
    return World(tenant, handoff, departments)


async def _flow(
    app_session: AppSessionFactory, world: World, owner: uuid.UUID | None, *, name: str
) -> uuid.UUID:
    """A flow whose current version is owned by `owner` (None: no usable
    owner, like a plugin flow)."""
    async with app_session(world.tenant) as db:
        flow = m.Flow(tenant_id=world.tenant, name=name)
        db.add(flow)
        await db.flush()
        version = m.FlowVersion(
            tenant_id=world.tenant,
            flow_id=flow.id,
            semver="1.0.0",
            spec=world.spec(owner or uuid.uuid4(), name=name),
            artifact_hash=uuid.uuid4().bytes,
            department_id=owner,
        )
        db.add(version)
        await db.flush()
        flow.current_version_id = version.id
        return flow.id


async def _owner_of_current(app_session: AppSessionFactory, world: World, flow_id: str) -> Any:
    async with app_session(world.tenant) as db:
        flow = await db.get(m.Flow, uuid.UUID(flow_id))
        assert flow is not None
        version = await db.get(m.FlowVersion, flow.current_version_id)
        assert version is not None
        return version.department_id


# ------------------------------------------------------------------ validating D


@pytest.mark.parametrize("which", ["missing", "Alt", "Personal", "foreign"])
async def test_publish_refuses_an_unusable_owning_department(
    app_session: AppSessionFactory, client: AsyncClient, which: str
) -> None:
    world = await _world(app_session)
    if which == "missing":
        owner: uuid.UUID = uuid.uuid4()
    elif which == "foreign":
        other = await _world(app_session)
        owner = other.dept["Vertrieb"]
    else:
        owner = world.dept[which]
    r = await client.post(
        "/api/v1/flows", json={"spec": world.spec(owner)}, headers=_admin(world.tenant)
    )
    assert r.status_code == 400, r.text
    assert r.json()["detail"]["error"] == "flow_department_unusable"


async def test_publish_records_the_owning_department_on_the_version(
    app_session: AppSessionFactory, client: AsyncClient
) -> None:
    world = await _world(app_session)
    r = await client.post(
        "/api/v1/flows",
        json={"spec": world.spec(world.dept["Vertrieb"])},
        headers=_admin(world.tenant),
    )
    assert r.status_code == 201, r.text
    assert (
        await _owner_of_current(app_session, world, r.json()["flowId"]) == (world.dept["Vertrieb"])
    )


# ------------------------------------------------------------- who may publish


async def test_a_seat_without_the_toggle_is_refused_at_the_door(
    app_session: AppSessionFactory, client: AsyncClient
) -> None:
    world = await _world(app_session, {"Vertrieb": {}})
    r = await client.post(
        "/api/v1/flows",
        json={"spec": world.spec(world.dept["Vertrieb"])},
        headers=_anna(world.tenant),
    )
    assert r.status_code == 403, r.text


async def test_a_flow_manager_creates_and_republishes_in_her_department(
    app_session: AppSessionFactory, client: AsyncClient
) -> None:
    world = await _world(app_session, {"Vertrieb": {"flow_manage": True}})
    sales = world.dept["Vertrieb"]
    r = await client.post(
        "/api/v1/flows", json={"spec": world.spec(sales)}, headers=_anna(world.tenant)
    )
    assert r.status_code == 201, r.text
    flow_id = r.json()["flowId"]
    assert await _owner_of_current(app_session, world, flow_id) == sales

    again = await client.post(
        "/api/v1/flows",
        json={"spec": world.spec(sales, version="1.0.1"), "flowId": flow_id},
        headers=_anna(world.tenant),
    )
    assert again.status_code == 201, again.text
    # Republished by its name alone, too.
    by_name = await client.post(
        "/api/v1/flows",
        json={"spec": world.spec(sales, version="1.0.2")},
        headers=_anna(world.tenant),
    )
    assert by_name.status_code == 201, by_name.text
    assert by_name.json()["flowId"] == flow_id


async def test_a_flow_manager_cannot_create_in_another_department(
    app_session: AppSessionFactory, client: AsyncClient
) -> None:
    world = await _world(app_session, {"Vertrieb": {"flow_manage": True}, "Einkauf": {}})
    r = await client.post(
        "/api/v1/flows",
        json={"spec": world.spec(world.dept["Einkauf"])},
        headers=_anna(world.tenant),
    )
    assert r.status_code == 403, r.text


async def test_another_departments_flow_is_not_found_or_refused(
    app_session: AppSessionFactory, client: AsyncClient
) -> None:
    """By id: not found where Anna cannot see Einkauf, refused where she can.
    By name: refused -- the name is taken either way."""
    world = await _world(app_session, {"Vertrieb": {"flow_manage": True}})
    sales, purchasing = world.dept["Vertrieb"], world.dept["Einkauf"]
    theirs = await _flow(app_session, world, purchasing, name="bestellung")

    r = await client.post(
        "/api/v1/flows",
        json={"spec": world.spec(sales, name="bestellung", version="2.0.0"), "flowId": str(theirs)},
        headers=_anna(world.tenant),
    )
    assert r.status_code == 404, r.text
    assert r.json()["detail"] == "flow not found"

    r = await client.post(
        "/api/v1/flows",
        json={"spec": world.spec(sales, name="bestellung", version="2.0.0")},
        headers=_anna(world.tenant),
    )
    assert r.status_code == 403, r.text
    assert await _owner_of_current(app_session, world, str(theirs)) == purchasing

    async with app_session(world.tenant) as db:
        anna = (
            await db.execute(
                m.OrgMember.__table__.select().where(
                    m.OrgMember.tenant_id == world.tenant, m.OrgMember.subject == "anna"
                )
            )
        ).first()
        assert anna is not None
        db.add(
            m.OrgMemberDepartment(
                tenant_id=world.tenant,
                member_id=anna.id,
                department_id=purchasing,
                seat_role=SEAT_VIEWER,
            )
        )
    r = await client.post(
        "/api/v1/flows",
        json={"spec": world.spec(sales, name="bestellung", version="2.0.0"), "flowId": str(theirs)},
        headers=_anna(world.tenant),
    )
    assert r.status_code == 403, r.text


async def test_moving_a_flow_needs_the_right_in_both_departments(
    app_session: AppSessionFactory, client: AsyncClient
) -> None:
    world = await _world(app_session, {"Vertrieb": {"flow_manage": True}, "Einkauf": {}})
    sales, purchasing = world.dept["Vertrieb"], world.dept["Einkauf"]
    ours = await _flow(app_session, world, sales, name="angebote")
    theirs = await _flow(app_session, world, purchasing, name="bestellung")

    # Vertrieb's flow to Einkauf: no right in the new department.
    r = await client.post(
        "/api/v1/flows",
        json={"spec": world.spec(purchasing, version="2.0.0"), "flowId": str(ours)},
        headers=_anna(world.tenant),
    )
    assert r.status_code == 403, r.text
    assert await _owner_of_current(app_session, world, str(ours)) == sales

    # Einkauf's flow to Vertrieb: no right in the old department.
    r = await client.post(
        "/api/v1/flows",
        json={"spec": world.spec(sales, name="bestellung", version="2.0.0"), "flowId": str(theirs)},
        headers=_anna(world.tenant),
    )
    assert r.status_code == 403, r.text
    assert await _owner_of_current(app_session, world, str(theirs)) == purchasing


async def test_a_manager_of_both_departments_may_move_a_flow(
    app_session: AppSessionFactory, client: AsyncClient
) -> None:
    world = await _world(
        app_session, {"Vertrieb": {"flow_manage": True}, "Einkauf": {"flow_manage": True}}
    )
    sales, purchasing = world.dept["Vertrieb"], world.dept["Einkauf"]
    ours = await _flow(app_session, world, sales, name="angebote")
    r = await client.post(
        "/api/v1/flows",
        json={"spec": world.spec(purchasing, version="2.0.0"), "flowId": str(ours)},
        headers=_anna(world.tenant),
    )
    assert r.status_code == 201, r.text
    assert await _owner_of_current(app_session, world, str(ours)) == purchasing


async def test_a_flow_without_an_owner_is_the_admins_alone(
    app_session: AppSessionFactory, client: AsyncClient
) -> None:
    """Review focus 5: a plugin flow (no usable owner) is not found for a seat
    and republished by an admin, who gives it an owner by doing so."""
    world = await _world(app_session, {"Vertrieb": {"flow_manage": True}})
    sales = world.dept["Vertrieb"]
    plugin = await _flow(app_session, world, None, name="plugin-flow")
    r = await client.post(
        "/api/v1/flows",
        json={
            "spec": world.spec(sales, name="plugin-flow", version="2.0.0"),
            "flowId": str(plugin),
        },
        headers=_anna(world.tenant),
    )
    assert r.status_code == 404, r.text
    r = await client.post(
        "/api/v1/flows",
        json={
            "spec": world.spec(sales, name="plugin-flow", version="2.0.0"),
            "flowId": str(plugin),
        },
        headers=_admin(world.tenant),
    )
    assert r.status_code == 201, r.text
    assert await _owner_of_current(app_session, world, str(plugin)) == sales
