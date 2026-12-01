"""The owner of a personal department is not asked to confirm what they just
did themselves (`departments.owner_confirmation.owners_change_done`); a
change by anyone else, or one landing on something that already waited,
still waits for their card."""

from __future__ import annotations

import uuid

import pytest

from oc8 import models as m
from oc8.auth import get_identity_provider
from tests.conftest import AppSessionFactory
from tests.departments.owned import OwnedWorld, owned_world
from tests.departments.test_personal_frame_hold import _R, _RW, _http, _reason

pytestmark = pytest.mark.asyncio


async def _owner(app_session: AppSessionFactory, w: OwnedWorld) -> dict[str, str]:
    async with app_session(w.tenant) as db:
        owner = await db.get(m.OrgMember, w.member_id)
        assert owner is not None
        subject = owner.subject
    token = get_identity_provider().mint(tenant_id=w.tenant, subject=subject, role="org_admin")
    return {"Authorization": f"Bearer {token}"}


def _admin(w: OwnedWorld) -> dict[str, str]:
    token = get_identity_provider().mint(tenant_id=w.tenant, subject="admin", role="org_admin")
    return {"Authorization": f"Bearer {token}"}


async def _put_tools(w: OwnedWorld, tools: dict, headers: dict[str, str]) -> None:
    async with _http() as c:
        r = await c.put(
            f"/api/v1/departments/{w.department_id}/tools", json={"tools": tools}, headers=headers
        )
        assert r.status_code == 200, r.text


async def test_the_owners_own_tool_change_keeps_their_confirmation(
    app_session: AppSessionFactory,
) -> None:
    w = await owned_world(app_session, tools={"a": _R}, tool_key="a")
    assert await _reason(app_session, w, "a") is None

    await _put_tools(w, {"a": _RW}, await _owner(app_session, w))

    assert await _reason(app_session, w, "a") is None


async def test_another_persons_change_still_waits_for_the_owner(
    app_session: AppSessionFactory,
) -> None:
    w = await owned_world(app_session, tools={"a": _R}, tool_key="a")
    login = str(uuid.uuid4())

    await _put_tools(w, {"a": {**_R, "defaultConnectionId": login}}, _admin(w))

    assert await _reason(app_session, w, "a") == "agent_changed"


async def test_the_owners_change_does_not_confirm_what_already_waited(
    app_session: AppSessionFactory,
) -> None:
    """An administrator's change waits; the owner's own change afterwards
    must not slip it through without the card."""
    w = await owned_world(app_session, tools={"a": _R}, tool_key="a")
    await _put_tools(w, {"a": {**_R, "defaultConnectionId": str(uuid.uuid4())}}, _admin(w))
    assert await _reason(app_session, w, "a") == "agent_changed"

    await _put_tools(
        w, {"a": {**_R, "defaultConnectionId": str(uuid.uuid4())}}, await _owner(app_session, w)
    )

    assert await _reason(app_session, w, "a") == "agent_changed"


async def test_the_owners_own_publish_keeps_their_confirmation(
    app_session: AppSessionFactory,
) -> None:
    w = await owned_world(app_session, tools={"a": _R}, tool_key="a")
    async with app_session(w.tenant) as db:
        agent = await db.get(m.Agent, w.agent_id)
        assert agent is not None
        current = (
            await db.get(m.AgentVersion, agent.current_version_id)
            if agent.current_version_id
            else None
        )
        current_no = current.version_no if current else None
    owner = await _owner(app_session, w)
    async with _http() as c:
        r = await c.patch(
            f"/api/v1/agents/{w.agent_id}/instructions",
            json={"instructions": "Answer every mail politely."},
            headers=owner,
        )
        assert r.status_code == 200, r.text
        r = await c.post(
            f"/api/v1/agents/{w.agent_id}/versions",
            json={"expectedCurrentVersionNo": current_no},
            headers=owner,
        )
        assert r.status_code in (200, 201), r.text

    assert await _reason(app_session, w, "a") is None


async def test_a_change_beside_the_owners_is_not_confirmed_with_it(
    app_session: AppSessionFactory,
) -> None:
    """Something outside what the owner's change may move (here the
    department's goal, part of `core`, beside a frame tools change) moved
    meanwhile: it is somebody else's, so the confirmation stays waiting."""
    from oc8.departments.owner_confirmation import (
        TOOLS,
        owners_change_begins,
        owners_change_done,
    )

    w = await owned_world(app_session, tools={"a": _R}, tool_key="a")
    async with app_session(w.tenant) as db:
        change = await owners_change_begins(
            db, w.department_id, w.member_id, touches=frozenset({TOOLS})
        )
        assert change is not None and not change.waiting
        dept = await db.get(m.Department, w.department_id)
        assert dept is not None
        dept.goal = "Something an administrator wrote meanwhile"
        await owners_change_done(db, change)
        await db.commit()

    assert await _reason(app_session, w, "a") == "agent_changed"
