"""An approved call whose system was renamed or removed since is not made, and
nobody is asked to approve it again."""

from __future__ import annotations

from typing import Any

import pytest
from sqlalchemy import delete, select

from oc8 import models as m
from oc8.agent import mcp_pool
from oc8.approvals.changed_system import SYSTEM_CHANGED_TEXT
from oc8.runtime.executor import execute_run
from oc8.runtime.queue import RunMessage
from tests.conftest import AppSessionFactory
from tests.connections.helpers import api, credential_row, headers
from tests.data_rights.gates import GATES, READ_INVOICES, WRITE_INVOICE, Gate
from tests.data_rights.rights import World, odoo
from tests.data_rights.test_gates import _answer_held, _finish_held

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("shipped_capas", "redis_url")]

NO_ACCESS = "You don't have access to this."
BEN = "ben@acme.test"
ANNA = "anna@acme.test"


@pytest.fixture(params=GATES)
async def gate(
    request: pytest.FixtureRequest,
    app_session: AppSessionFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> Any:
    await mcp_pool.close_all()
    yield Gate(request.param, World(app_session), monkeypatch)
    await mcp_pool.close_all()


async def _held(gate: Gate, *, on: int = 1) -> m.McpConnection:
    """Anna's change held on one of two companies' systems; that system."""
    await gate.office(frame={"approval_actions": ["modify"]})
    await credential_row(gate.world.app_session, gate.world.tenant, owner=gate.anna, name="Mine")
    await gate.writes_unread()
    second = odoo(gate.world.tenant)
    second.name = "odoo_b"
    await gate.world.release(gate.team, "odoo_b", {"accounting"})
    await gate.attach(second)
    conn = [gate.conn, second][on]
    held = await gate.call(gate.named(conn, "create_record"), WRITE_INVOICE)
    assert (held.approvals, gate.bridge.calls) == (1, [])
    return conn


async def _change(gate: Gate, conn: m.McpConnection, how: str) -> None:
    if how == "renamed":
        await gate.world.change(m.McpConnection, conn.id, name="Payroll")
        return
    async with gate.world.app_session(gate.world.tenant) as db:
        await db.delete(await db.get_one(m.McpConnection, conn.id))
    gate.also = [c for c in gate.also if c.id != conn.id]


async def _card(gate: Gate, who: str, role: str = "org_admin") -> dict[str, Any]:
    async with api() as c:
        r = await c.get(
            "/api/v1/approvals",
            params={"status": "approved"},
            headers=headers(gate.world.tenant, who, role),
        )
    assert r.status_code == 200, r.text
    [card] = r.json()
    return dict(card)


async def _run_says(gate: Gate, who: str, role: str = "org_admin") -> bool:
    async with api() as c:
        r = await c.get(
            f"/api/v1/runs/{gate.run_id}", headers=headers(gate.world.tenant, who, role)
        )
    assert r.status_code == 200, r.text
    return bool(r.json()["systemChanged"])


@pytest.mark.parametrize("before", [True, False], ids=["before-the-yes", "after-the-yes"])
@pytest.mark.parametrize("how", ["renamed", "removed"])
async def test_an_approved_call_on_a_changed_system_says_so(
    gate: Gate, how: str, before: bool
) -> None:
    conn = await _held(gate)
    tool = gate.named(conn, "create_record")
    if before:
        await _change(gate, conn, how)
    await gate.decided_by(BEN, "approve")
    if not before:
        await _change(gate, conn, how)
    result = await gate.call(tool, WRITE_INVOICE)
    assert SYSTEM_CHANGED_TEXT in result.text
    assert "Payroll" not in result.text
    # Not sent, and not asked again: neither now nor when it is tried again.
    await gate.goes_on()
    again = await gate.call(tool, WRITE_INVOICE)
    assert SYSTEM_CHANGED_TEXT in again.text
    assert (gate.bridge.calls, again.approvals) == ([], 1)
    assert (await _card(gate, BEN))["systemChanged"] is True
    assert await _run_says(gate, BEN)


@pytest.mark.parametrize("how", ["renamed", "removed"])
async def test_so_does_a_run_whose_only_system_changed(gate: Gate, how: str) -> None:
    await gate.office(frame={"approval_actions": ["modify"]})
    await credential_row(gate.world.app_session, gate.world.tenant, owner=gate.anna, name="Mine")
    await gate.writes_unread()
    if gate.kind != "gateway":
        await gate.offers()
    assert (await gate.call("create_record", WRITE_INVOICE)).approvals == 1
    await gate.decided_by(BEN, "approve")
    await _change(gate, gate.conn, how)
    gate.without_systems = how == "removed"
    result = await gate.call("create_record", WRITE_INVOICE)
    assert SYSTEM_CHANGED_TEXT in result.text
    assert (gate.bridge.calls, result.approvals) == ([], 1)
    assert (await _card(gate, BEN))["systemChanged"] is True


async def test_the_other_system_works_on(gate: Gate) -> None:
    conn = await _held(gate)
    await gate.decided_by(BEN, "approve")
    await _change(gate, conn, "renamed")
    result = await gate.call(gate.named(gate.conn, "search_records"), READ_INVOICES)
    assert "INV-1" in result.text


@pytest.mark.parametrize("on", [0, 1])
async def test_missing_rights_keep_their_text(gate: Gate, on: int) -> None:
    """Approved, and nothing renamed: the person's login is gone meanwhile."""
    conn = await _held(gate, on=on)
    await gate.decided_by(BEN, "approve")
    await gate.withdraw()
    async with gate.world.app_session(gate.world.tenant) as db:
        mine = m.Credential.owner_member_id.is_not(None)
        for login in await db.scalars(select(m.Credential).where(mine)):
            await db.delete(login)
    result = await gate.call(gate.named(conn, "create_record"), WRITE_INVOICE)
    assert NO_ACCESS in result.text
    assert SYSTEM_CHANGED_TEXT not in result.text
    assert gate.bridge.calls == []
    assert (await _card(gate, BEN))["systemChanged"] is False
    assert not await _run_says(gate, BEN)


async def test_who_may_not_see_the_card_is_told_the_ordinary_refusal(gate: Gate) -> None:
    """Anna lost her seat: the card is her former department's."""
    conn = await _held(gate)
    await gate.decided_by(BEN, "approve")
    async with gate.world.app_session(gate.world.tenant) as db:
        await db.execute(delete(m.OrgMemberDepartment))
    await _change(gate, conn, "renamed")
    result = await gate.call(gate.named(conn, "create_record"), WRITE_INVOICE)
    assert SYSTEM_CHANGED_TEXT not in result.text
    assert NO_ACCESS in result.text
    assert (gate.bridge.calls, result.approvals) == ([], 1)
    # The approver is told on the card all the same.
    assert (await _card(gate, BEN))["systemChanged"] is True


async def test_another_call_of_the_changed_system_is_not_held(gate: Gate) -> None:
    """The engine took it for the first system's, whose card could never work."""
    conn = await _held(gate)
    await gate.decided_by(BEN, "approve")
    await _change(gate, conn, "renamed")
    other = {**WRITE_INVOICE, "values": {"ref": "A-2"}}
    result = await gate.call(gate.named(conn, "create_record"), other)
    assert (result.approvals, gate.bridge.calls) == (1, [])
    assert result.text.startswith("ERROR")


async def test_a_run_that_cannot_start_again_says_so_too(gate: Gate) -> None:
    """The login it is bound to is gone, so it ends before any call."""
    if gate.kind != "engine":
        pytest.skip("every runtime is started by the same executor")
    conn = await _held(gate)
    await gate.decided_by(BEN, "approve")
    await _change(gate, conn, "removed")
    async with gate.world.app_session(gate.world.tenant) as db:
        run = await db.get_one(m.AgentRun, gate.run_id)
        run.context = {**run.context, "mcp_connection_id": str(conn.id)}
        run.state = "queued"
    await execute_run(
        RunMessage(
            run_id=str(gate.run_id),
            tenant_id=str(gate.world.tenant),
            entry_id="0-0",
            redelivered=False,
        )
    )
    async with gate.world.app_session(gate.world.tenant) as db:
        assert (await db.get_one(m.AgentRun, gate.run_id)).state == "failed"
    assert (await _card(gate, BEN))["systemChanged"] is True
    assert await _run_says(gate, BEN)


async def test_a_tool_only_the_changed_system_had_is_not_held_for_the_other(gate: Gate) -> None:
    """Its name says no system, so the engine took it for the first one's."""
    if gate.kind != "engine":
        pytest.skip("the others know a call by the routes of the run")
    conn = await _held(gate)
    async with gate.world.app_session(gate.world.tenant) as db:
        card = (await db.scalars(select(m.ApprovalRequest))).one()
        card.payload = {**card.payload, "tool": "post_entry"}
    await gate.decided_by(BEN, "approve")
    await _change(gate, conn, "renamed")
    result = await gate.call("post_entry", WRITE_INVOICE)
    assert SYSTEM_CHANGED_TEXT in result.text
    assert (result.approvals, gate.bridge.calls) == (1, [])


@pytest.mark.parametrize("how", ["renamed", "removed"])
async def test_an_answered_question_on_a_changed_system_says_so(gate: Gate, how: str) -> None:
    """The isolated runtime makes an approved call itself once it was answered."""
    if gate.kind != "internal_agent":
        pytest.skip("the others leave the call to the model, whose call is refused as above")
    conn = await _held(gate)
    await gate.decided_by(BEN, "approve")
    await _change(gate, conn, how)
    await _answer_held(gate, connection="odoo_b", tool="create_record")
    text = await _finish_held(gate)
    assert SYSTEM_CHANGED_TEXT in text
    assert (gate.bridge.calls, len(await gate.cards())) == ([], 1)
    assert (await _card(gate, BEN))["systemChanged"] is True
