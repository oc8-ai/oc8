"""The owner of a personal department is not asked to confirm what they just
did themselves (`departments.owner_confirmation.owners_change_done`); a
change by anyone else, or one landing on something that already waited,
still waits for their card."""

from __future__ import annotations

import pytest

from oc8 import models as m
from oc8.auth import get_identity_provider
from tests.conftest import AppSessionFactory
from tests.departments.owned import OwnedWorld, connection_row, owned_world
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
    login = await connection_row(app_session, w.tenant, "a")

    await _put_tools(w, {"a": {**_R, "defaultConnectionId": login}}, _admin(w))

    assert await _reason(app_session, w, "a") == "agent_changed"


async def test_the_owners_change_does_not_confirm_what_already_waited(
    app_session: AppSessionFactory,
) -> None:
    """An administrator's change waits; the owner's own change afterwards
    must not slip it through without the card."""
    w = await owned_world(app_session, tools={"a": _R}, tool_key="a")
    login, other = [await connection_row(app_session, w.tenant, "a") for _ in range(2)]
    await _put_tools(w, {"a": {**_R, "defaultConnectionId": login}}, _admin(w))
    assert await _reason(app_session, w, "a") == "agent_changed"

    await _put_tools(w, {"a": {**_R, "defaultConnectionId": other}}, await _owner(app_session, w))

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


async def test_the_owners_always_allow_rule_keeps_their_confirmation(
    app_session: AppSessionFactory,
) -> None:
    """ "Immer erlauben" on their own agent's card adds a rule and publishes it:
    a change by the owner, so their confirmation still holds."""
    from oc8.agents.versioning import publish_version
    from oc8.connections.access_write import write_tool_access
    from oc8.guardrails.card_rule import rule_from_approval, rule_published

    w = await owned_world(app_session, tools={"a": _RW}, tool_key="a")
    assert w.agent_id is not None and w.credential_id is not None
    async with app_session(w.tenant) as db:
        agent = await db.get(m.Agent, w.agent_id)
        assert agent is not None
        agent.guardrails = {"schema_version": 1, "basic": "vorsichtig", "rules": []}
        await db.flush()
        await publish_version(db, agent, origin="system")
        # Confirmed again, on the agent as it now is.
        await write_tool_access(
            db,
            agent=agent,
            tool_key="a",
            mode="fixed",
            oauth_connection_id=None,
            credential_id=w.credential_id,
            set_by_member_id=w.member_id,
            set_with_manage=False,
            actor_type="operator",
            actor_id=w.member_id,
        )
        conn = m.McpConnection(tenant_id=w.tenant, name="a", server_url="", transport="stdio")
        db.add(conn)
        await db.flush()
        card = m.ApprovalRequest(
            tenant_id=w.tenant,
            agent_id=w.agent_id,
            department_id=w.department_id,
            action_type="tool_send",
            title="Helper wants to call write",
            status="approved",
            decided_by=w.member_id,
            payload={
                "tool": "write",
                "arguments": {},
                "risk_tier": "write",
                "connection_id": str(conn.id),
                "guardrail": {"source": "basic", "connection": "a", "tool": "write"},
            },
        )
        db.add(card)
        await db.flush()
    assert await _reason(app_session, w, "a") is None

    async with app_session(w.tenant) as db:
        live = await db.get(m.ApprovalRequest, card.id)
        assert live is not None
        rule = await rule_from_approval(db, approval=live, member_id=w.member_id, may_publish=True)
        assert await rule_published(db, w.agent_id, rule)

    assert await _reason(app_session, w, "a") is None


async def test_the_owners_own_rule_publish_keeps_their_confirmation(
    app_session: AppSessionFactory,
) -> None:
    """The owner saves a rule on their agent and publishes it themselves."""
    from oc8.connections.access_write import write_tool_access

    w = await owned_world(app_session, tools={"a": _RW}, tool_key="a")
    assert w.agent_id is not None and w.credential_id is not None
    async with app_session(w.tenant) as db:
        agent = await db.get(m.Agent, w.agent_id)
        assert agent is not None
        current = await db.get(m.AgentVersion, agent.current_version_id)
        assert current is not None
        current_no = current.version_no
    owner = await _owner(app_session, w)
    rule = {
        "id": "r1",
        "scope": {"connection": "a"},
        "state": "never",
        "accepted": True,
    }
    async with _http() as c:
        r = await c.put(
            f"/api/v1/agents/{w.agent_id}/guardrails",
            json={"schemaVersion": 1, "basic": "vorsichtig", "rules": []},
            headers=owner,
        )
        assert r.status_code == 200, r.text
        r = await c.post(
            f"/api/v1/agents/{w.agent_id}/versions",
            json={"expectedCurrentVersionNo": current_no},
            headers=owner,
        )
        assert r.status_code in (200, 201), r.text
        current_no += 1
    async with app_session(w.tenant) as db:
        agent = await db.get(m.Agent, w.agent_id)
        assert agent is not None
        await write_tool_access(
            db,
            agent=agent,
            tool_key="a",
            mode="fixed",
            oauth_connection_id=None,
            credential_id=w.credential_id,
            set_by_member_id=w.member_id,
            set_with_manage=False,
            actor_type="operator",
            actor_id=w.member_id,
        )
    assert await _reason(app_session, w, "a") is None

    async with _http() as c:
        r = await c.put(
            f"/api/v1/agents/{w.agent_id}/guardrails",
            json={"schemaVersion": 1, "basic": "ausgewogen", "rules": [rule]},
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


async def test_a_non_owners_card_rule_leaves_the_owners_confirmation_waiting(
    app_session: AppSessionFactory,
) -> None:
    """Only the owner may edit a personal agent, so another person's
    "Immer erlauben" adds no rule; and a card rule published by anyone but
    the owner is somebody else's change: the owner's confirmation waits."""
    from oc8.agents.versioning import publish_version
    from oc8.approvals.allow_rules import NotEligible
    from oc8.authz.scope import subject_uuid_for
    from oc8.connections.access_write import write_tool_access
    from oc8.guardrails.card_rule import (
        PUBLISH_NOTE,
        card_rule_id,
        publish_owners_change,
        rule_from_approval,
    )

    w = await owned_world(app_session, tools={"a": _RW}, tool_key="a")
    assert w.agent_id is not None and w.credential_id is not None
    async with app_session(w.tenant) as db:
        agent = await db.get(m.Agent, w.agent_id)
        assert agent is not None
        agent.guardrails = {"schema_version": 1, "basic": "vorsichtig", "rules": []}
        await db.flush()
        await publish_version(db, agent, origin="system")
        await write_tool_access(
            db,
            agent=agent,
            tool_key="a",
            mode="fixed",
            oauth_connection_id=None,
            credential_id=w.credential_id,
            set_by_member_id=w.member_id,
            set_with_manage=False,
            actor_type="operator",
            actor_id=w.member_id,
        )
        other = m.OrgMember(tenant_id=w.tenant, subject="eve", subject_uuid=subject_uuid_for("eve"))
        conn = m.McpConnection(tenant_id=w.tenant, name="a", server_url="", transport="stdio")
        db.add_all([other, conn])
        await db.flush()
        card = m.ApprovalRequest(
            tenant_id=w.tenant,
            agent_id=w.agent_id,
            department_id=w.department_id,
            action_type="tool_send",
            title="Helper wants to call write",
            status="approved",
            decided_by=other.id,
            payload={
                "tool": "write",
                "arguments": {},
                "risk_tier": "write",
                "connection_id": str(conn.id),
                "guardrail": {"source": "basic", "connection": "a", "tool": "write"},
            },
        )
        db.add(card)
        await db.flush()
        with pytest.raises(NotEligible):
            await rule_from_approval(
                db, approval=card, member_id=other.id, token_role="org_admin", may_publish=True
            )
        other_id = other.id
    assert await _reason(app_session, w, "a") is None

    # The same rule published on another person's behalf.
    async with app_session(w.tenant) as db:
        agent = await db.get(m.Agent, w.agent_id)
        assert agent is not None
        agent.guardrails = {
            "schema_version": 1,
            "basic": "vorsichtig",
            "rules": [
                {
                    "id": card_rule_id("a", "write"),
                    "scope": {"connection": "a", "tool": "write", "kind": "write"},
                    "state": "auto",
                    "accepted": True,
                    "origin": "approval_card",
                    "yields_to_conditions": True,
                }
            ],
        }
        await db.flush()
        assert await publish_owners_change(db, agent, other_id, note=PUBLISH_NOTE)

    assert await _reason(app_session, w, "a") == "agent_changed"
