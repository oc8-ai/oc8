"""What a run leaves outside its page: rows on a dashboard, what a handoff
carries, the values behind a rule suggestion."""

from __future__ import annotations

import json
import uuid
from typing import Any

import pytest
from sqlalchemy import select

from oc8 import models as m
from oc8.agent.control_tools import execute_control_tool
from oc8.authz.pdp import Decision, Effect
from oc8.collab.flow_engine import FLOW_ACTOR
from oc8.data_rights.touched import FLOW_AREAS_KEY, note_areas
from oc8.modelrouter import ToolCall
from tests.connections.helpers import api, headers
from tests.data_rights.rights import in_days
from tests.data_rights.test_touched import SECRET, Office, _embedder, office

__all__ = ["_embedder", "office"]

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("shipped_capas", "redis_url")]

SPEC: dict[str, Any] = {
    "datasets": [
        {
            "key": "sales",
            "label": "Sales",
            "grain": "day",
            "fields": [{"key": "amount", "label": "Amount", "type": "money", "currency": "EUR"}],
        }
    ],
    "blocks": [{"type": "kpi", "dataset": "sales", "field": "amount"}],
}


async def _send(office: Office, method: str, path: str, who: str, role: str, body: Any) -> Any:
    async with api() as c:
        return await c.request(
            method,
            f"/api/v1{path}",
            json=body,
            headers=headers(office.world.tenant, f"{who}@acme.test", role),
        )


# ------------------------------------------------------------------- dashboards


class Board:
    def __init__(self, office: Office) -> None:
        self.office = office

    async def open(self) -> Board:
        w = self.office.world
        async with w.app_session(w.tenant) as db:
            row = m.DataBoard(
                tenant_id=w.tenant,
                department_id=self.office.team,
                agent_id=self.office.agent.id,
                title="Open invoices",
                spec=SPEC,
            )
            db.add(row)
            await db.flush()
            self.id = row.id
        return self

    async def write(
        self, *entries: str, day: str, amounts: list[int], note: str = "", **forged: Any
    ) -> None:
        run_id = await self.office.left(*entries, by=self.office.anna)
        said = await self.office.tool(
            run_id,
            "board_write",
            board=str(self.id),
            dataset="sales",
            as_of=day,
            rows=[{"amount": amount} for amount in amounts],
            note=note,
            **forged,
        )
        assert said.startswith("Recorded"), said

    async def query(self, who: str, **fields: Any) -> dict[str, Any]:
        body = {
            "dataset": "sales",
            "fields": ["amount"],
            "period": {"from": "2026-03-01", "to": "2026-04-01"},
            **fields,
        }
        r = await _send(self.office, "POST", f"/boards/{self.id}/query", who, "org_admin", body)
        assert r.status_code == 200, r.text
        return dict(r.json())

    async def total(self, who: str, **fields: Any) -> float | None:
        value = (await self.query(who, **fields))["totals"][0]["values"]["amount"]
        return None if value is None else float(value)

    async def summary(self, who: str) -> dict[str, Any]:
        r = await self.office.get(f"/boards/{self.id}", f"{who}@acme.test")
        [listed] = (await self.office.get("/boards", f"{who}@acme.test")).json()
        assert listed["recordCount"] == r.json()["recordCount"]
        return dict(r.json())


@pytest.mark.parametrize("entry", ["area", "member"])
async def test_rows_reach_only_whoever_may_see_what_they_are_from(
    office: Office, entry: str
) -> None:
    """D4: they are all administrators."""
    board = await Board(office).open()
    await board.write(day="2026-03-02", amounts=[7], note="as usual")
    before = (
        await board.summary("ben"),
        await board.query("ben"),
        await board.query("ben", mode="rows"),
    )
    held = office.accounting if entry == "area" else office.own(office.anna)
    # A run cannot say itself that it read nothing.
    await board.write(held, day="2026-03-05", amounts=[100, 20], note=SECRET, data_rights=None)
    for who, sees in {"anna": True, "cleo": entry == "area", "ben": False}.items():
        assert await board.total(who) == (127 if sees else 7), who
        result = await board.query(who, mode="rows", page={"offset": 0, "limit": 50})
        assert result["totalRows"] == (3 if sees else 1), who
        assert (SECRET in json.dumps(result)) is sees, who
        assert (await board.summary(who))["recordCount"] == (3 if sees else 1), who
    # To Ben nothing has happened at all.
    after = (
        await board.summary("ben"),
        await board.query("ben"),
        await board.query("ben", mode="rows"),
    )
    assert after == before


async def test_a_hidden_report_does_not_blank_the_one_before(office: Office) -> None:
    board = await Board(office).open()
    await board.write(day="2026-03-02", amounts=[7])
    await board.write(office.accounting, day="2026-03-02", amounts=[9000])
    assert await board.total("anna") == 9000
    assert await board.total("ben") == 7
    for reported in ("first", "latest"):
        compared = await board.query(
            "ben",
            reported=reported,
            period={"from": "2026-04-01", "to": "2026-05-01"},
            compare="previous_period",
        )
        assert "9000" not in json.dumps(compared)


async def test_a_board_is_deleted_by_what_its_reader_sees(office: Office) -> None:
    board = await Board(office).open()
    await board.write(day="2026-03-02", amounts=[7])
    await board.write(office.accounting, day="2026-03-05", amounts=[100, 20])
    for records, status in ((3, 409), (1, 204)):
        path = f"/boards/{board.id}?records={records}"
        r = await _send(office, "DELETE", path, "ben", "org_admin", None)
        assert r.status_code == status, r.text
    async with office.world.app_session(office.world.tenant) as db:
        logged = await db.scalar(
            select(m.AuditEvent.resource).where(m.AuditEvent.action == "board.deleted")
        )
    assert logged is not None and logged["record_count"] == 1


@pytest.mark.parametrize("days", [3, -1], ids=["in-review", "over"])
async def test_in_review_only_a_personal_login_hides_rows(office: Office, days: int) -> None:
    await office.world.change(m.Agent, office.agent.id, data_rights_review_until=in_days(days))
    board = await Board(office).open()
    await board.write(office.accounting, day="2026-03-02", amounts=[7])
    await board.write(office.own(office.anna), day="2026-03-05", amounts=[100])
    assert await board.total("ben") == (7 if days > 0 else None)


async def test_rows_hold_what_their_run_read_just_before(office: Office) -> None:
    """The engine's leg has not committed it yet, and the rows are written on a
    connection of their own."""
    board = await Board(office).open()
    async with office.world.app_session(office.world.tenant) as db:
        run = await db.get_one(m.AgentRun, office.run_id)
        await note_areas(
            db,
            run,
            tool_key=office.system,
            areas=frozenset({"accounting"}),
            own_account=False,
        )
        outcome = await execute_control_tool(
            db,
            tenant_id=office.world.tenant,
            agent=await db.get_one(m.Agent, office.agent.id),
            task=await db.get_one(m.Task, run.task_id),
            tc=ToolCall(
                id="c",
                name="board_write",
                arguments={
                    "board": str(board.id),
                    "dataset": "sales",
                    "as_of": "2026-03-02",
                    "values": {"amount": 9000},
                },
            ),
            decision=Decision(Effect.ALLOW),
            assigned_skills=[],
            active_skills=[],
            mcp_conn=None,
            originating_operator=None,
            run_id=run.id,
        )
        assert outcome is not None and outcome.output.startswith("Recorded")
    assert (await board.total("anna"), await board.total("ben")) == (9000, None)


# --------------------------------------------------------------------- handoffs


async def _handoff(office: Office, *, status: str, **source: Any) -> uuid.UUID:
    w = office.world
    async with w.app_session(w.tenant) as db:
        kind = m.HandoffType(
            tenant_id=w.tenant, name=f"dunning-{uuid.uuid4()}", payload_schema={"type": "object"}
        )
        db.add(kind)
        await db.flush()
        row = m.Handoff(
            tenant_id=w.tenant,
            handoff_type_id=kind.id,
            source_department_id=office.team,
            target_department_id=office.finance,
            payload={"why": SECRET},
            status=status,
            created_by=source.pop("created_by", office.agent.id),
            **source,
        )
        db.add(row)
        await db.flush()
        return row.id


async def _shown(office: Office, handoff_id: uuid.UUID, who: str, role: str) -> dict[str, Any]:
    r = await _send(office, "GET", "/handoffs", who, role, None)
    assert r.status_code == 200, r.text
    [found] = [h for h in r.json() if h["id"] == str(handoff_id)]
    assert (SECRET in json.dumps(found)) is not found["contentHidden"]
    return dict(found)


@pytest.mark.parametrize("entry", ["area", "member"])
async def test_a_handoff_shows_what_it_carries_like_its_run(office: Office, entry: str) -> None:
    held = office.accounting if entry == "area" else office.own(office.anna)
    run_id = await office.left(held, by=office.anna)
    async with office.world.app_session(office.world.tenant) as db:
        task_id = (await db.get_one(m.AgentRun, run_id)).task_id
    for status, is_open in {
        "pending": True,
        "accepted": True,
        "in_progress": True,
        "completed": False,
        "rejected": False,
        "expired": False,
    }.items():
        handoff_id = await _handoff(office, status=status, source_task_id=task_id)
        for who, sees in {"anna": True, "cleo": entry == "area", "ben": False}.items():
            # Whoever only looks on, and whoever decides and takes it.
            looks_on = await _shown(office, handoff_id, who, "auditor")
            assert looks_on["contentHidden"] is not sees, (who, status)
            assert (looks_on["status"], bool(looks_on["createdAt"])) == (status, True)
            decides = await _shown(office, handoff_id, who, "org_admin")
            assert decides["contentHidden"] is not (sees or is_open), (who, status)


async def test_a_decided_handoff_answers_like_the_list(office: Office) -> None:
    run_id = await office.left(office.accounting)
    async with office.world.app_session(office.world.tenant) as db:
        task_id = (await db.get_one(m.AgentRun, run_id)).task_id
    handoff_id = await _handoff(office, status="pending", source_task_id=task_id)
    r = await _send(office, "POST", f"/handoffs/{handoff_id}/reject", "ben", "org_admin", None)
    assert r.status_code == 200, r.text
    assert SECRET not in r.text and r.json()["contentHidden"] is True


async def test_a_handoff_of_a_flow_shows_what_the_flow_shows(office: Office) -> None:
    w = office.world
    async with w.app_session(w.tenant) as db:
        flow_run = m.FlowRun(
            tenant_id=w.tenant,
            flow_version_id=uuid.uuid4(),
            status="running",
            context={FLOW_AREAS_KEY: {"data_areas": [office.accounting], "agents": []}},
        )
        db.add(flow_run)
        await db.flush()
        flow_run_id = flow_run.id
    handoff_id = await _handoff(
        office, status="completed", flow_run_id=flow_run_id, created_by=FLOW_ACTOR
    )
    for who, sees in {"anna": True, "cleo": True, "ben": False}.items():
        assert (await _shown(office, handoff_id, who, "auditor"))["contentHidden"] is not sees


async def test_whoever_works_on_a_flows_handoff_holds_what_the_flow_holds(office: Office) -> None:
    """Its task quotes the payload, and no task is behind it to say so."""
    w = office.world
    async with w.app_session(w.tenant) as db:
        flow_run = m.FlowRun(
            tenant_id=w.tenant,
            flow_version_id=uuid.uuid4(),
            status="running",
            context={FLOW_AREAS_KEY: {"data_areas": [office.accounting], "agents": []}},
        )
        db.add(flow_run)
        dept = await db.get_one(m.Department, office.finance)
        dept.team_lead_agent_id = office.agent.id
        await db.flush()
        flow_run_id = flow_run.id
    handoff_id = await _handoff(
        office, status="pending", flow_run_id=flow_run_id, created_by=FLOW_ACTOR
    )
    r = await _send(office, "POST", f"/handoffs/{handoff_id}/accept", "anna", "org_admin", {})
    assert r.status_code == 200, r.text
    async with w.app_session(w.tenant) as db:
        run_id = await db.scalar(select(m.AgentRun.id).where(m.AgentRun.source == "handoff"))
    assert run_id is not None
    assert await office.areas(run_id) == [office.accounting]
    assert (await office.get(f"/runs/{run_id}", "ben@acme.test")).json()["contentHidden"] is True


async def test_a_handoff_without_a_source_shows_as_before(office: Office) -> None:
    run_id = await office.left()
    async with office.world.app_session(office.world.tenant) as db:
        task_id = (await db.get_one(m.AgentRun, run_id)).task_id
    for source in ({}, {"source_task_id": task_id}):
        handoff_id = await _handoff(office, status="completed", **source)
        assert (await _shown(office, handoff_id, "ben", "auditor"))["contentHidden"] is False


# -------------------------------------------------------------- rule suggestions


@pytest.mark.parametrize("entry", ["area", "member"])
@pytest.mark.parametrize("names_its_run", [True, False])
async def test_a_suggestion_keeps_the_values_of_hidden_runs(
    office: Office, entry: str, names_its_run: bool
) -> None:
    held = office.accounting if entry == "area" else office.own(office.anna)
    run_id = await office.left(held, by=office.anna)
    w = office.world
    action = {"connection": "odoo", "tool": "create_record", "own_action": "", "tier": "write"}
    async with w.app_session(w.tenant) as db:
        run = await db.get_one(m.AgentRun, run_id)
        card = m.ApprovalRequest(
            tenant_id=w.tenant,
            department_id=office.team,
            agent_id=office.agent.id,
            task_id=run.task_id,
            action_type="tool_send",
            title="Create",
            # A card from before raisers named their run has its task's.
            payload={"run_id": str(run_id)} if names_its_run else {},
            status="approved",
        )
        db.add(card)
        await db.flush()
        db.add(
            m.RuleSignal(
                tenant_id=w.tenant,
                agent_id=office.agent.id,
                approval_id=card.id,
                decision="approved",
                hold="plain",
                value=8999,
                decided_by=office.anna,
                marker="now",
                decided_at=in_days(-1),
                **action,
            )
        )
        db.add(
            m.RuleSuggestion(
                tenant_id=w.tenant,
                agent_id=office.agent.id,
                pattern="up_to",
                bound=8000,
                proposal={"field": {"source": "capa", "key": "value_eur"}},
                evidence={
                    "approved": 5,
                    "rejected": 1,
                    "highest_approved": "8999",
                    "lowest_rejected": "9001",
                    "approvers": {},
                },
                marker="now",
                **action,
            )
        )
    for who, sees in {"anna": True, "cleo": entry == "area", "ben": False}.items():
        r = await office.get(f"/agents/{office.agent.id}/rule-suggestions", f"{who}@acme.test")
        assert r.status_code == 200, r.text
        [shown] = r.json()
        assert (shown["highestApproved"], shown["lowestRejected"]) == (
            (8999, 9001) if sees else (None, None)
        ), who
        # The suggestion itself stays.
        assert (shown["bound"], shown["approved"], shown["rejected"]) == (8000, 5, 1)
        assert "9001" in r.text or not sees
