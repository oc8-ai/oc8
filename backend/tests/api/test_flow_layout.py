"""A flow's canvas layout lives beside its versions, never in them."""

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


def _headers(role: str = "org_admin", tenant: uuid.UUID = TENANT) -> dict[str, str]:
    token = get_identity_provider().mint(tenant_id=tenant, subject=f"u-{role}", role=role)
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
    flow_id: str, first: str, second: str, version: str = "1.0.0", owner: uuid.UUID = FLOW_OWNER
) -> dict[str, object]:
    to_dept = str(uuid.uuid4())
    return {
        "id": flow_id,
        "version": version,
        "trigger": {"event": "x.happened", "from_department_id": str(owner)},
        "stages": [
            {"id": "kickoff", "handoff": {"type": first, "to_department_id": to_dept}},
            {
                "id": "build",
                "after": "kickoff.completed",
                "handoff": {"type": second, "to_department_id": to_dept},
            },
        ],
    }


async def _publish(
    app_session: AppSessionFactory, client: AsyncClient, layout: object = None
) -> tuple[str, str, dict[str, object]]:
    first, second = f"ht.{_suffix()}", f"ht.{_suffix()}"
    async with app_session(TENANT) as db:
        for name in (first, second):
            await create_handoff_type(
                db, tenant_id=TENANT, name=name, payload_schema={"type": "object"}
            )
    spec = _spec(f"flow-{_suffix()}", first, second)
    body: dict[str, object] = {"spec": spec}
    if layout is not None:
        body["layout"] = layout
    pub = await client.post("/api/v1/flows", json=body, headers=_headers())
    assert pub.status_code == 201, pub.text
    return str(pub.json()["flowId"]), str(pub.json()["id"]), spec


async def _listed(client: AsyncClient, flow_id: str) -> dict[str, object]:
    rows = (await client.get("/api/v1/flows", headers=_headers())).json()
    return next(f for f in rows if f["id"] == flow_id)


async def test_put_then_list_round_trips_the_layout(
    app_session: AppSessionFactory, client: AsyncClient
) -> None:
    flow_id, _, _ = await _publish(app_session, client)
    assert (await _listed(client, flow_id))["layout"] is None

    layout = {"kickoff": {"x": 10, "y": 20.5}, "build": {"x": -300, "y": 0}}
    r = await client.put(
        f"/api/v1/flows/{flow_id}/layout", json={"layout": layout}, headers=_headers()
    )
    assert r.status_code == 200, r.text
    assert r.json()["layout"] == layout
    assert (await _listed(client, flow_id))["layout"] == layout


async def test_putting_a_layout_needs_flow_manage(
    app_session: AppSessionFactory, client: AsyncClient
) -> None:
    flow_id, _, _ = await _publish(app_session, client)
    r = await client.put(
        f"/api/v1/flows/{flow_id}/layout",
        json={"layout": {"kickoff": {"x": 1, "y": 1}}},
        headers=_headers("auditor"),
    )
    assert r.status_code == 403


@pytest.mark.parametrize(
    "layout",
    [
        {f"s{i}": {"x": 0, "y": 0} for i in range(201)},
        {"kickoff": {"x": 100_001, "y": 0}},
        {"kickoff": {"x": 0, "y": -100_001}},
        {"kickoff": {"x": "NaN", "y": 0}},
        {"kickoff": {"x": "left", "y": 0}},
        {"kickoff": {"x": 1}},
        {"bad id!": {"x": 1, "y": 1}},
    ],
)
async def test_a_bad_layout_is_refused(
    app_session: AppSessionFactory, client: AsyncClient, layout: object
) -> None:
    flow_id, _, _ = await _publish(app_session, client)
    r = await client.put(
        f"/api/v1/flows/{flow_id}/layout", json={"layout": layout}, headers=_headers()
    )
    assert r.status_code == 422


async def test_unknown_stage_ids_are_dropped(
    app_session: AppSessionFactory, client: AsyncClient
) -> None:
    flow_id, _, _ = await _publish(app_session, client)
    r = await client.put(
        f"/api/v1/flows/{flow_id}/layout",
        json={"layout": {"kickoff": {"x": 1, "y": 2}, "ghost": {"x": 3, "y": 4}}},
        headers=_headers(),
    )
    assert r.status_code == 200
    assert r.json()["layout"] == {"kickoff": {"x": 1, "y": 2}}


async def test_publish_stores_the_layout_filtered_to_its_stages(
    app_session: AppSessionFactory, client: AsyncClient
) -> None:
    flow_id, _, _ = await _publish(
        app_session,
        client,
        layout={"build": {"x": 5, "y": 6}, "ghost": {"x": 1, "y": 1}},
    )
    assert (await _listed(client, flow_id))["layout"] == {"build": {"x": 5, "y": 6}}


async def test_a_layout_change_creates_no_version_and_keeps_the_hash(
    app_session: AppSessionFactory, client: AsyncClient
) -> None:
    flow_id, _, _ = await _publish(app_session, client)

    async def versions() -> list[tuple[uuid.UUID, bytes]]:
        async with app_session(TENANT) as db:
            rows = await db.execute(
                select(m.FlowVersion.id, m.FlowVersion.artifact_hash).where(
                    m.FlowVersion.flow_id == uuid.UUID(flow_id)
                )
            )
            return [(r[0], r[1]) for r in rows]

    before = await versions()
    for x in (1, 2):
        r = await client.put(
            f"/api/v1/flows/{flow_id}/layout",
            json={"layout": {"kickoff": {"x": x, "y": 0}}},
            headers=_headers(),
        )
        assert r.status_code == 200
    assert await versions() == before
    assert len(before) == 1


async def test_publishing_a_new_version_keeps_the_layout_unless_given(
    app_session: AppSessionFactory, client: AsyncClient
) -> None:
    flow_id, _, spec = await _publish(app_session, client, layout={"kickoff": {"x": 7, "y": 8}})
    again = {**spec, "version": "1.0.1"}
    r = await client.post("/api/v1/flows", json={"spec": again}, headers=_headers())
    assert r.status_code == 201
    assert (await _listed(client, flow_id))["layout"] == {"kickoff": {"x": 7, "y": 8}}
    async with app_session(TENANT) as db:
        count = (
            await db.execute(
                select(func.count())
                .select_from(m.FlowVersion)
                .where(m.FlowVersion.flow_id == uuid.UUID(flow_id))
            )
        ).scalar_one()
    assert count == 2


async def test_the_list_counts_the_flows_versions(
    app_session: AppSessionFactory, client: AsyncClient
) -> None:
    # The editor bumps a non-semver version to 1.0.<versions + 1>.
    flow_id, _, spec = await _publish(app_session, client)
    assert (await _listed(client, flow_id))["versionCount"] == 1
    r = await client.post(
        "/api/v1/flows", json={"spec": {**spec, "version": "1.0.1"}}, headers=_headers()
    )
    assert r.status_code == 201, r.text
    listed = await _listed(client, flow_id)
    assert (listed["semver"], listed["versionCount"]) == ("1.0.1", 2)


async def test_a_duplicate_version_is_refused_with_its_message(
    app_session: AppSessionFactory, client: AsyncClient
) -> None:
    # The editor tells a publish that lost a race by this 400 and its detail.
    _, _, spec = await _publish(app_session, client)
    r = await client.post("/api/v1/flows", json={"spec": spec}, headers=_headers())
    assert r.status_code == 400
    assert r.json()["detail"] == "flow version 1.0.0 already exists"


async def test_the_run_carries_the_flows_layout(
    app_session: AppSessionFactory, client: AsyncClient
) -> None:
    flow_id, version_id, _ = await _publish(app_session, client)
    layout = {"kickoff": {"x": 11, "y": 12}}
    await client.put(f"/api/v1/flows/{flow_id}/layout", json={"layout": layout}, headers=_headers())
    run = await client.post(
        f"/api/v1/flow-versions/{version_id}/start", json={}, headers=_headers()
    )
    assert run.status_code == 201, run.text
    assert run.json()["layout"] == layout
    got = await client.get(f"/api/v1/flow-runs/{run.json()['id']}", headers=_headers())
    assert got.json()["layout"] == layout


async def test_another_tenants_flow_is_not_found(
    app_session: AppSessionFactory, client: AsyncClient
) -> None:
    flow_id, _, _ = await _publish(app_session, client)
    r = await client.put(
        f"/api/v1/flows/{flow_id}/layout",
        json={"layout": {"kickoff": {"x": 1, "y": 1}}},
        headers=_headers(tenant=GLOBEX_TENANT_ID),
    )
    assert r.status_code == 404


async def test_an_archived_flow_has_no_layout_to_change(
    app_session: AppSessionFactory, client: AsyncClient
) -> None:
    flow_id, _, _ = await _publish(app_session, client)
    await client.post(f"/api/v1/flows/{flow_id}/archive", headers=_headers())
    r = await client.put(
        f"/api/v1/flows/{flow_id}/layout",
        json={"layout": {"kickoff": {"x": 1, "y": 1}}},
        headers=_headers(),
    )
    assert r.status_code == 404


@pytest.mark.parametrize("body", [{"layout": None}, {}])
async def test_a_put_without_a_layout_is_refused(
    app_session: AppSessionFactory, client: AsyncClient, body: dict[str, object]
) -> None:
    flow_id, _, _ = await _publish(app_session, client)
    r = await client.put(f"/api/v1/flows/{flow_id}/layout", json=body, headers=_headers())
    assert r.status_code == 422


async def test_publishing_with_a_bad_layout_creates_no_version(
    app_session: AppSessionFactory, client: AsyncClient
) -> None:
    first, second = f"ht.{_suffix()}", f"ht.{_suffix()}"
    async with app_session(TENANT) as db:
        for name in (first, second):
            await create_handoff_type(
                db, tenant_id=TENANT, name=name, payload_schema={"type": "object"}
            )
    spec = _spec(f"flow-{_suffix()}", first, second)
    r = await client.post(
        "/api/v1/flows",
        json={"spec": spec, "layout": {"kickoff": {"x": 1e9, "y": 0}}},
        headers=_headers(),
    )
    assert r.status_code == 422
    async with app_session(TENANT) as db:
        assert (
            await db.execute(select(m.Flow).where(m.Flow.name == spec["id"]))
        ).scalar_one_or_none() is None


async def test_the_run_list_carries_layouts(
    app_session: AppSessionFactory, client: AsyncClient
) -> None:
    flow_id, version_id, _ = await _publish(app_session, client)
    layout = {"build": {"x": 3, "y": 4}}
    await client.put(f"/api/v1/flows/{flow_id}/layout", json={"layout": layout}, headers=_headers())
    run = await client.post(
        f"/api/v1/flow-versions/{version_id}/start", json={}, headers=_headers()
    )
    runs = (await client.get("/api/v1/flow-runs", headers=_headers())).json()
    assert next(r for r in runs if r["id"] == run.json()["id"])["layout"] == layout
