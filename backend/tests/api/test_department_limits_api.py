"""`GET`/`PUT /departments/{id}/limits`: how many records one run may change
(`frame.limits.records_per_run`, read by `agent.blast_radius`). Behind the
same tenant-wide `department:manage` as the department's tools."""

from __future__ import annotations

import asyncio
import uuid
from typing import Any

import pytest
from httpx import Response
from sqlalchemy import select

from oc8 import models as m
from oc8.agent.blast_radius import DEFAULT_RECORDS_PER_RUN, records_per_run
from tests.api.test_department_tools_endpoint import _headers, _http, _seed_department
from tests.conftest import AppSessionFactory
from tests.departments.owned import OwnedWorld, owned_world
from tests.departments.test_owners_own_change import _owner
from tests.departments.test_personal_frame_hold import _R, _reason

pytestmark = pytest.mark.asyncio

_FRAME: dict[str, Any] = {
    "tools": {"odoo": {"enabled": True, "read": True, "modify": True}},
    "kbs": [],
    "memory": {"department": ["read"]},
    "limits": {"other": 7},
}


async def _put(
    tenant: uuid.UUID,
    dept_id: uuid.UUID,
    body: Any,
    *,
    role: str = "org_admin",
    headers: dict[str, str] | None = None,
) -> Response:
    async with _http() as c:
        return await c.put(
            f"/api/v1/departments/{dept_id}/limits",
            json=body,
            headers=headers or _headers(tenant, role),
        )


async def _get(tenant: uuid.UUID, dept_id: uuid.UUID) -> dict[str, Any]:
    async with _http() as c:
        r = await c.get(
            f"/api/v1/departments/{dept_id}/limits", headers=_headers(tenant, "org_admin")
        )
        assert r.status_code == 200, r.text
        body: dict[str, Any] = r.json()
        return body


async def _frame(
    app_session: AppSessionFactory, tenant: uuid.UUID, dept_id: uuid.UUID
) -> dict[str, Any]:
    async with app_session(tenant) as db:
        dept = await db.get(m.Department, dept_id)
        assert dept is not None
        return dict(dept.frame)


async def test_the_limit_is_set_lifted_and_put_back_beside_everything_else(
    app_session: AppSessionFactory,
) -> None:
    tenant, dept_id = await _seed_department(app_session, frame=_FRAME)
    unset = {"recordsPerRun": None, "defaultRecordsPerRun": DEFAULT_RECORDS_PER_RUN}
    assert await _get(tenant, dept_id) == unset
    for value in (20, 1, 0):  # 0: no limit
        r = await _put(tenant, dept_id, {"recordsPerRun": value})
        assert r.status_code == 200, r.text
        assert r.json() == {**unset, "recordsPerRun": value}
        assert await _get(tenant, dept_id) == r.json()
        frame = await _frame(app_session, tenant, dept_id)
        assert frame == {**_FRAME, "limits": {"other": 7, "records_per_run": value}}
        assert records_per_run(frame) == value
    r = await _put(tenant, dept_id, {"recordsPerRun": None})
    assert r.json() == unset
    assert await _frame(app_session, tenant, dept_id) == _FRAME


async def test_a_department_without_limits_gets_none_from_the_default(
    app_session: AppSessionFactory,
) -> None:
    tenant, dept_id = await _seed_department(app_session, frame={"tools": {}})
    assert (await _put(tenant, dept_id, {"recordsPerRun": 9})).status_code == 200
    assert (await _put(tenant, dept_id, {"recordsPerRun": None})).status_code == 200
    assert await _frame(app_session, tenant, dept_id) == {"tools": {}}


@pytest.mark.parametrize(
    "limits",
    [
        *({"records_per_run": v} for v in (-1, False, True, 0.5, "0", "7", None, [0])),
        "none",
        [0],
        None,
    ],
)
async def test_a_damaged_stored_limit_reads_as_the_default(
    app_session: AppSessionFactory, limits: Any
) -> None:
    frame = {**_FRAME, "limits": limits}
    assert records_per_run(frame) == DEFAULT_RECORDS_PER_RUN
    tenant, dept_id = await _seed_department(app_session, frame=frame)
    assert (await _get(tenant, dept_id))["recordsPerRun"] is None


@pytest.mark.parametrize(
    "body",
    [
        {},  # an empty form is not "no limit"
        {"recordsPerRun": ""},
        {"recordsPerRun": "20"},
        {"recordsPerRun": True},
        {"recordsPerRun": False},
        {"recordsPerRun": 5.0},
        {"recordsPerRun": 2.5},
        {"recordsPerRun": -1},
        {"recordsPerRun": [5]},
        {"recordsPerRun": 5, "closed": False},
    ],
)
async def test_anything_but_a_whole_number_is_refused(
    app_session: AppSessionFactory, body: dict[str, Any]
) -> None:
    tenant, dept_id = await _seed_department(app_session, frame=_FRAME)
    assert (await _put(tenant, dept_id, body)).status_code == 422
    assert await _frame(app_session, tenant, dept_id) == _FRAME


async def test_only_who_manages_departments_may_change_it(app_session: AppSessionFactory) -> None:
    tenant, dept_id = await _seed_department(app_session, frame=_FRAME)
    assert (await _put(tenant, dept_id, {"recordsPerRun": 0}, role="member")).status_code == 403
    assert (await _put(tenant, uuid.uuid4(), {"recordsPerRun": 0})).status_code == 404
    # Nor in another organisation.
    assert (await _put(uuid.uuid4(), dept_id, {"recordsPerRun": 0})).status_code == 404
    assert await _frame(app_session, tenant, dept_id) == _FRAME


async def test_a_change_is_audited_with_both_values(app_session: AppSessionFactory) -> None:
    tenant, dept_id = await _seed_department(app_session, frame=_FRAME)
    for value in (20, 20, 0, None):  # the second changes nothing
        assert (await _put(tenant, dept_id, {"recordsPerRun": value})).status_code == 200
    async with app_session(tenant) as db:
        events = (
            (
                await db.execute(
                    select(m.AuditEvent)
                    .where(m.AuditEvent.action == "department.limits.changed")
                    .order_by(m.AuditEvent.seq)
                )
            )
            .scalars()
            .all()
        )
    assert [(e.resource["before"], e.resource["after"]) for e in events] == [
        (None, 20),
        (20, 0),
        (0, None),
    ]
    assert all(e.resource["department_id"] == str(dept_id) for e in events)
    assert all(e.category == "authz" and e.resource["by"] == "u" for e in events)


#: Every route a person saves a shared department's frame through.
_SAVES: dict[str, tuple[str, str, dict[str, Any] | None]] = {
    "limits": ("PUT", "limits", {"recordsPerRun": 30}),
    "tools": ("PUT", "tools", {"tools": {"odoo": {"enabled": False}}}),
    "reset": ("POST", "tools/odoo/reset", None),
    "contracts": ("PUT", "contracts", {"emits": ["order.created"], "intakes": []}),
}


@pytest.mark.parametrize("save", _SAVES)
async def test_a_save_keeps_what_another_person_saves_meanwhile(
    app_session: AppSessionFactory, save: str
) -> None:
    tenant, dept_id = await _seed_department(app_session, frame=_FRAME)
    method, path, body = _SAVES[save]
    async with _http() as c:
        async with app_session(tenant) as db:
            dept = await db.get(m.Department, dept_id)
            assert dept is not None
            dept.frame = {**_FRAME, "limits": {"other": 8, "records_per_run": 12}, "kbs": ["kb"]}
            await db.flush()
            request = asyncio.create_task(
                c.request(
                    method,
                    f"/api/v1/departments/{dept_id}/{path}",
                    json=body,
                    headers=_headers(tenant, "org_admin"),
                )
            )
            await asyncio.sleep(0.5)  # still uncommitted while the save runs into it
            assert not request.done()
        r = await asyncio.wait_for(request, timeout=30)
    assert r.status_code == 200, r.text
    frame = await _frame(app_session, tenant, dept_id)
    assert frame["kbs"] == ["kb"]
    assert frame["limits"] == {"other": 8, "records_per_run": 30 if save == "limits" else 12}


# --- a personal department: its owner confirmed the frame ---------------------


async def _owned(app_session: AppSessionFactory) -> OwnedWorld:
    w = await owned_world(app_session, tools={"a": _R}, tool_key="a")
    assert await _reason(app_session, w, "a") is None
    return w


@pytest.mark.parametrize(("value", "asks"), [(3, False), (5, False), (6, True), (0, True)])
async def test_the_owner_is_asked_about_a_looser_limit_only(
    app_session: AppSessionFactory, value: int, asks: bool
) -> None:
    w = await _owned(app_session)
    r = await _put(w.tenant, w.department_id, {"recordsPerRun": value})
    assert r.status_code == 200, r.text
    assert await _reason(app_session, w, "a") == ("agent_changed" if asks else None)
    owner = await _owner(app_session, w)
    async with _http() as c:
        card = await c.get("/api/v1/personal-department/confirmation", headers=owner)
        assert card.status_code == 200, card.text
        assert card.json()["needed"] is asks
        if not asks:
            return
        assert card.json()["department"]["frame"]["limits"] == {"records_per_run": value}
        r = await c.post(
            "/api/v1/personal-department/confirm",
            json={"token": card.json()["token"]},
            headers=owner,
        )
        assert r.status_code == 200, r.text
    assert await _reason(app_session, w, "a") is None


async def test_the_owner_is_not_asked_about_their_own_change(
    app_session: AppSessionFactory,
) -> None:
    w = await _owned(app_session)
    r = await _put(
        w.tenant, w.department_id, {"recordsPerRun": 0}, headers=await _owner(app_session, w)
    )
    assert r.status_code == 200, r.text
    assert await _reason(app_session, w, "a") is None


async def test_a_new_default_frame_keeps_the_limit(app_session: AppSessionFactory) -> None:
    w = await owned_world(app_session, tools={"a": _R})
    assert (await _put(w.tenant, w.department_id, {"recordsPerRun": 8})).status_code == 200
    async with _http() as c:
        r = await c.put(
            "/api/v1/personal-departments/default-frame",
            json={"tools": {"a": {**_R, "enabled": False}}},
            headers=_headers(w.tenant, "org_admin"),
        )
        assert r.status_code == 200, r.text
    frame = await _frame(app_session, w.tenant, w.department_id)
    assert frame["tools"]["a"]["enabled"] is False  # it did follow the default
    assert frame["limits"] == {"records_per_run": 8}
