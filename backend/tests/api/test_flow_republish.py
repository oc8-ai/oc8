"""The editor republishes a flow by its id: a flow is not always named after
its spec id (seeded and plugin flows carry a display name)."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator

import pytest
from asgi_lifespan import LifespanManager
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select

from oc8 import models as m
from oc8.auth import get_identity_provider
from oc8.collab.handoff import create_handoff_type
from oc8.constants import ACME_TENANT_ID, GLOBEX_TENANT_ID
from oc8.main import create_app
from tests.conftest import AppSessionFactory
from tests.factories import flow_owner_department

pytestmark = pytest.mark.asyncio

TENANT = uuid.UUID(str(ACME_TENANT_ID))
#: The department every spec here names as its owner; publishing refuses one
#: that does not exist (`flow_department_unusable`).
FLOW_OWNER = uuid.uuid5(TENANT, "tests/flow-owner")


@pytest.fixture(autouse=True)
async def _flow_owner(app_session: AppSessionFactory) -> None:
    await flow_owner_department(app_session, TENANT)


def _headers(tenant: uuid.UUID = TENANT) -> dict[str, str]:
    token = get_identity_provider().mint(tenant_id=tenant, subject="u-admin", role="org_admin")
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture
async def client() -> AsyncIterator[AsyncClient]:
    app = create_app()
    async with LifespanManager(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
            yield c


def _suffix() -> str:
    return uuid.uuid4().hex[:8]


def _spec(
    flow_id: str, handoff_type: str, version: str = "1.0.0", owner: uuid.UUID = FLOW_OWNER
) -> dict[str, object]:
    return {
        "id": flow_id,
        "version": version,
        "trigger": {"event": "x.happened", "from_department_id": str(owner)},
        "stages": [
            {
                "id": "kickoff",
                "handoff": {"type": handoff_type, "to_department_id": str(uuid.uuid4())},
            }
        ],
    }


async def _type(app_session: AppSessionFactory) -> str:
    name = f"ht.{_suffix()}"
    async with app_session(TENANT) as db:
        await create_handoff_type(
            db, tenant_id=TENANT, name=name, payload_schema={"type": "object"}
        )
    return name


async def _seeded(app_session: AppSessionFactory) -> tuple[uuid.UUID, dict[str, object]]:
    """A flow named for people, like the showcase's "Quote-to-Cash" whose spec
    id is `quote-to-cash`."""
    spec = _spec(f"seeded-{_suffix()}", await _type(app_session))
    async with app_session(TENANT) as db:
        flow = m.Flow(tenant_id=TENANT, name=f"Seeded Flow {_suffix()}")
        db.add(flow)
        await db.flush()
        version = m.FlowVersion(
            tenant_id=TENANT,
            flow_id=flow.id,
            semver="1.0.0",
            spec=spec,
            artifact_hash=uuid.uuid4().bytes,
        )
        db.add(version)
        await db.flush()
        flow.current_version_id = version.id
        return flow.id, spec


async def _flow_count(app_session: AppSessionFactory) -> int:
    async with app_session(TENANT) as db:
        return (await db.execute(select(func.count()).select_from(m.Flow))).scalar_one()


async def test_a_seeded_flow_gets_the_new_version_by_its_id(
    app_session: AppSessionFactory, client: AsyncClient
) -> None:
    flow_id, spec = await _seeded(app_session)
    before = await _flow_count(app_session)
    r = await client.post(
        "/api/v1/flows",
        json={"spec": {**spec, "version": "1.0.1"}, "flowId": str(flow_id)},
        headers=_headers(),
    )
    assert r.status_code == 201, r.text
    assert r.json()["flowId"] == str(flow_id)
    assert await _flow_count(app_session) == before
    async with app_session(TENANT) as db:
        flow = await db.get(m.Flow, flow_id)
        assert flow is not None
        current = await db.get(m.FlowVersion, flow.current_version_id)
        assert current is not None and current.semver == "1.0.1"
        assert flow.name.startswith("Seeded Flow ")
    # The duplicate-version check still holds on that flow.
    again = await client.post(
        "/api/v1/flows",
        json={"spec": {**spec, "version": "1.0.1"}, "flowId": str(flow_id)},
        headers=_headers(),
    )
    assert again.status_code == 400
    assert again.json()["detail"] == "flow version 1.0.1 already exists"


async def test_another_tenants_flow_is_not_found(
    app_session: AppSessionFactory, client: AsyncClient
) -> None:
    flow_id, spec = await _seeded(app_session)
    # A type Globex has, so only the flow can be what is refused.
    async with app_session(GLOBEX_TENANT_ID) as db:
        name = f"ht.{_suffix()}"
        await create_handoff_type(
            db, tenant_id=GLOBEX_TENANT_ID, name=name, payload_schema={"type": "object"}
        )
    globex_owner = await flow_owner_department(app_session, GLOBEX_TENANT_ID)
    globex_spec = _spec(str(spec["id"]), name, "1.0.1", owner=globex_owner)
    r = await client.post(
        "/api/v1/flows",
        json={"spec": globex_spec, "flowId": str(flow_id)},
        headers=_headers(GLOBEX_TENANT_ID),
    )
    assert r.status_code == 404, r.text


async def test_an_unknown_flow_id_is_not_found(
    app_session: AppSessionFactory, client: AsyncClient
) -> None:
    spec = _spec(f"flow-{_suffix()}", await _type(app_session))
    r = await client.post(
        "/api/v1/flows", json={"spec": spec, "flowId": str(uuid.uuid4())}, headers=_headers()
    )
    assert r.status_code == 404


async def test_an_archived_flow_is_not_found(
    app_session: AppSessionFactory, client: AsyncClient
) -> None:
    flow_id, spec = await _seeded(app_session)
    await client.post(f"/api/v1/flows/{flow_id}/archive", headers=_headers())
    r = await client.post(
        "/api/v1/flows",
        json={"spec": {**spec, "version": "1.0.1"}, "flowId": str(flow_id)},
        headers=_headers(),
    )
    assert r.status_code == 404


async def test_a_flow_id_whose_spec_id_names_another_flow_is_refused(
    app_session: AppSessionFactory, client: AsyncClient
) -> None:
    flow_id, spec = await _seeded(app_session)
    other = await client.post(
        "/api/v1/flows",
        json={"spec": _spec(f"other-{_suffix()}", await _type(app_session))},
        headers=_headers(),
    )
    assert other.status_code == 201, other.text
    before = await _flow_count(app_session)
    clash = {**spec, "id": other.json()["name"], "version": "1.0.1"}
    r = await client.post(
        "/api/v1/flows", json={"spec": clash, "flowId": str(flow_id)}, headers=_headers()
    )
    assert r.status_code == 400
    assert "already named" in r.json()["detail"]
    assert await _flow_count(app_session) == before


async def test_an_archived_flow_named_after_the_spec_id_does_not_block(
    app_session: AppSessionFactory, client: AsyncClient
) -> None:
    # The live duplicate: a flow named after the seeded flow's spec id,
    # archived so the seeded flow can be republished by its id.
    flow_id, spec = await _seeded(app_session)
    dup = await client.post(
        "/api/v1/flows", json={"spec": {**spec, "version": "1.0.1"}}, headers=_headers()
    )
    assert dup.status_code == 201, dup.text
    archived = await client.post(
        f"/api/v1/flows/{dup.json()['flowId']}/archive", headers=_headers()
    )
    assert archived.status_code == 200, archived.text
    r = await client.post(
        "/api/v1/flows",
        json={"spec": {**spec, "version": "1.0.1"}, "flowId": str(flow_id)},
        headers=_headers(),
    )
    assert r.status_code == 201, r.text
    assert r.json()["flowId"] == str(flow_id)
    async with app_session(TENANT) as db:
        dup_flow = await db.get(m.Flow, uuid.UUID(dup.json()["flowId"]))
        assert dup_flow is not None and dup_flow.archived_at is not None


async def test_without_a_flow_id_the_spec_id_names_the_flow(
    app_session: AppSessionFactory, client: AsyncClient
) -> None:
    _, spec = await _seeded(app_session)
    before = await _flow_count(app_session)
    r = await client.post(
        "/api/v1/flows", json={"spec": {**spec, "version": "1.0.1"}}, headers=_headers()
    )
    assert r.status_code == 201, r.text
    assert r.json()["name"] == spec["id"]
    assert await _flow_count(app_session) == before + 1
    again = await client.post(
        "/api/v1/flows", json={"spec": {**spec, "version": "1.0.2"}}, headers=_headers()
    )
    assert again.json()["flowId"] == r.json()["flowId"]
    assert await _flow_count(app_session) == before + 1


async def test_an_unregistered_handoff_type_is_refused(
    app_session: AppSessionFactory, client: AsyncClient
) -> None:
    # The engine fails the run at that stage; publish says so first.
    before = await _flow_count(app_session)
    spec = _spec(f"flow-{_suffix()}", f"ht.missing.{_suffix()}")
    r = await client.post("/api/v1/flows", json={"spec": spec}, headers=_headers())
    assert r.status_code == 400
    detail = r.json()["detail"]
    assert detail["error"] == "unknown_handoff_type"
    assert [s["stageId"] for s in detail["stages"]] == ["kickoff"]
    assert await _flow_count(app_session) == before


async def test_another_tenants_handoff_type_is_unknown(
    app_session: AppSessionFactory, client: AsyncClient
) -> None:
    globex_owner = await flow_owner_department(app_session, GLOBEX_TENANT_ID)
    spec = _spec(f"flow-{_suffix()}", await _type(app_session), owner=globex_owner)
    r = await client.post("/api/v1/flows", json={"spec": spec}, headers=_headers(GLOBEX_TENANT_ID))
    assert r.status_code == 400
    assert r.json()["detail"]["error"] == "unknown_handoff_type"
